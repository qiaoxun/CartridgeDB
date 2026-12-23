from __future__ import annotations

import os
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from server.doris import DorisMiddleware
from server.mysql import auth, wire
from tests.mysql.helper import MyClient

from .helper import DorisServer, QueryError


def _make_self_signed_cert(directory: str) -> tuple[str, str]:
    cert = os.path.join(directory, "cert.pem")
    key = os.path.join(directory, "key.pem")
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048",
            "-keyout", key, "-out", cert, "-days", "1", "-nodes",
            "-subj", "/CN=127.0.0.1",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return cert, key


def _parse_greeting(payload: bytes) -> dict:
    assert payload[0] == 10
    nul = payload.index(b"\x00", 1)
    pos = nul + 1 + 4  # skip connection_id
    auth1 = payload[pos:pos + 8]
    pos += 9  # 8 + filler
    cap_low = struct.unpack_from("<H", payload, pos)[0]
    pos += 5  # cap_low(2) + charset(1) + status(2)
    cap_high = struct.unpack_from("<H", payload, pos)[0]
    pos += 13  # cap_high(2) + auth_len(1) + reserved(10)
    auth2 = payload[pos:pos + 12]
    return {"capabilities": cap_low | (cap_high << 16), "scramble": auth1 + auth2}


class DorisLimitsAndAdversarialTest(unittest.TestCase):
    def test_describe_select_enforces_result_column_limit_on_prepare(self) -> None:
        with DorisServer(max_result_columns=4) as server:
            client = server.connect()
            try:
                stmt_id, _ = client.prepare("SELECT 1, 2, 3, 4")
                client.io.reset()
                client.io.write_packet(struct.pack("<BI", wire.COM_STMT_CLOSE, stmt_id))
                with self.assertRaises(QueryError) as raised:
                    client.prepare("SELECT 1, 2, 3, 4, 5")
                self.assertEqual(raised.exception.code, 1235)
                with self.assertRaises(QueryError) as raised:
                    client.query("SELECT 1, 2, 3, 4, 5")
                self.assertEqual(raised.exception.code, 1235)
            finally:
                client.close()

    def test_configurable_limits_and_invalid_values(self) -> None:
        tmp = tempfile.mkdtemp(prefix="sqliteany_doris_lim_")
        try:
            for bad in (
                {"max_protocol_rows": 0},
                {"max_response_bytes": 10},
                {"max_query_bytes": 10},
                {"query_timeout_seconds": 0},
                {"max_result_columns": 0},
                {"max_sql_tokens": 2},
                {"max_sql_nesting": 0},
                {"max_prepared_statements": 0},
                {"sqlite_busy_timeout_ms": 0},
                {"max_concurrent_writers": 0},
                {"writer_wait_timeout_seconds": 0},
            ):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    DorisMiddleware({"data_dir": tmp, "port": 0, "bind": "127.0.0.1", **bad})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

        with DorisServer(
            max_sql_tokens=20,
            max_sql_nesting=3,
            max_query_bytes=128,
            max_protocol_rows=3,
            max_prepared_statements=2,
        ) as server:
            client = server.connect()
            try:
                with self.assertRaises(QueryError) as raised:
                    client.query("SELECT " + " + ".join(["1"] * 20))
                self.assertEqual(raised.exception.code, 1235)

                with self.assertRaises(QueryError) as raised:
                    client.query("SELECT ((((1))))")
                self.assertEqual(raised.exception.code, 1235)

                with self.assertRaises(QueryError) as raised:
                    client.query("SELECT '" + ("a" * 200) + "'")
                self.assertEqual(raised.exception.code, wire.ER_DATA_TOO_LONG)

                with self.assertRaises(QueryError) as raised:
                    client.query(
                        "SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3 UNION ALL SELECT 4"
                    )
                self.assertEqual(raised.exception.code, wire.ER_DATA_TOO_LONG)

                s1, _ = client.prepare("SELECT 1")
                s2, _ = client.prepare("SELECT 2")
                with self.assertRaises(QueryError) as raised:
                    client.prepare("SELECT 3")
                self.assertEqual(raised.exception.code, 1461)
                for sid in (s1, s2):
                    client.io.reset()
                    client.io.write_packet(struct.pack("<BI", wire.COM_STMT_CLOSE, sid))
            finally:
                client.close()

    def test_cpu_and_value_exhaustion_are_bounded(self) -> None:
        with DorisServer(query_timeout_seconds=0.15) as server:
            client = server.connect()
            try:
                started = time.monotonic()
                with self.assertRaises(QueryError) as raised:
                    client.query(
                        "WITH RECURSIVE inf(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM inf) "
                        "SELECT COUNT(*) FROM inf"
                    )
                self.assertEqual(raised.exception.code, 3024)
                self.assertLess(time.monotonic() - started, 3.0)

                client.query("CREATE DATABASE adv")
                client.query("USE adv")
                client.query("CREATE TABLE blobs (id INT, body VARCHAR(16)) DUPLICATE KEY(id)")
                with self.assertRaises(QueryError) as raised:
                    client.query("INSERT INTO blobs VALUES (1, ZEROBLOB(9000000))")
                self.assertIn(raised.exception.code, (1406, 1064))
                self.assertEqual(client.query("SELECT COUNT(*) FROM blobs").rows, [["0"]])
            finally:
                client.close()


class DorisConcurrencyAndRecoveryTest(unittest.TestCase):
    def test_pooled_writers_and_readers_over_wal(self) -> None:
        with DorisServer(
            max_concurrent_writers=1,
            sqlite_busy_timeout_ms=5000,
            writer_wait_timeout_seconds=5.0,
        ) as server:
            setup = server.connect()
            try:
                setup.query("CREATE DATABASE pool")
                setup.query("USE pool")
                setup.query("CREATE TABLE events (id BIGINT, worker INT) DUPLICATE KEY(id)")
            finally:
                setup.close()

            errors: list[Exception] = []
            writer_count = 6
            per_writer = 25

            def writer(worker_id: int) -> None:
                client = server.connect()
                try:
                    client.query("USE pool")
                    for index in range(per_writer):
                        event_id = worker_id * 1000 + index
                        client.query(f"INSERT INTO events VALUES ({event_id}, {worker_id})")
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
                finally:
                    client.close()

            def reader() -> None:
                client = server.connect()
                try:
                    client.query("USE pool")
                    for _ in range(per_writer):
                        client.query("SELECT COUNT(*) FROM events")
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
                finally:
                    client.close()

            threads = [
                threading.Thread(target=writer, args=(idx,))
                for idx in range(writer_count)
            ] + [threading.Thread(target=reader) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20.0)
                self.assertFalse(thread.is_alive())

            self.assertEqual(errors, [])
            verify = server.connect()
            try:
                verify.query("USE pool")
                self.assertEqual(
                    verify.query("SELECT COUNT(*) FROM events").rows,
                    [[str(writer_count * per_writer)]],
                )
            finally:
                verify.close()

    def test_busy_writer_returns_deterministic_1205_timeout(self) -> None:
        with DorisServer(
            sqlite_busy_timeout_ms=100,
            writer_wait_timeout_seconds=0.2,
        ) as server:
            conn_a = server.connect()
            conn_b = server.connect()
            try:
                conn_a.query("CREATE DATABASE tx")
                conn_a.query("USE tx")
                conn_a.query("CREATE TABLE items (id INT) DUPLICATE KEY(id)")
                conn_a.query("SET autocommit = 0")
                conn_a.query("INSERT INTO items VALUES (1)")

                conn_b.query("USE tx")
                with self.assertRaises(QueryError) as raised:
                    conn_b.query("INSERT INTO items VALUES (2)")
                self.assertEqual(raised.exception.code, 1205)

                conn_a.query("COMMIT")
                conn_b.query("INSERT INTO items VALUES (2)")
                self.assertEqual(
                    conn_a.query("SELECT id FROM items ORDER BY id").rows,
                    [["1"], ["2"]],
                )
            finally:
                conn_a.close()
                conn_b.close()

    def test_replace_with_table_failure_recovery_preserves_both_tables(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE swapdb")
                client.query("USE swapdb")
                client.query("CREATE TABLE target_tbl (id INT) DUPLICATE KEY(id)")
                client.query("INSERT INTO target_tbl VALUES (1)")
                client.query("CREATE TABLE staging_tbl (id INT) DUPLICATE KEY(id)")
                client.query("INSERT INTO staging_tbl VALUES (2)")

                from server.doris.catalog import Catalog, CatalogError
                original = Catalog.replace_table

                def failing_replace(*args, **kwargs):
                    raise CatalogError("injected failure during swap")

                with mock.patch.object(Catalog, "replace_table", side_effect=failing_replace):
                    with self.assertRaises(QueryError):
                        client.query(
                            "ALTER TABLE target_tbl REPLACE WITH TABLE staging_tbl "
                            "PROPERTIES('swap'='False')"
                        )
                self.assertEqual(client.query("SELECT id FROM target_tbl").rows, [["1"]])
                self.assertEqual(client.query("SELECT id FROM staging_tbl").rows, [["2"]])

                # Real swap succeeds after recovery.
                with mock.patch.object(Catalog, "replace_table", original):
                    client.query(
                        "ALTER TABLE target_tbl REPLACE WITH TABLE staging_tbl "
                        "PROPERTIES('swap'='False')"
                    )
                self.assertEqual(client.query("SELECT id FROM target_tbl").rows, [["2"]])
            finally:
                client.close()


class DorisAuthAndTlsTest(unittest.TestCase):
    def test_non_loopback_requires_password_and_compression_is_never_advertised(self) -> None:
        tmp = tempfile.mkdtemp(prefix="sqliteany_doris_auth_")
        try:
            with self.assertRaises(ValueError):
                DorisMiddleware({"data_dir": tmp, "port": 0, "bind": "0.0.0.0"})
            mw = DorisMiddleware({
                "data_dir": tmp, "port": 0, "bind": "0.0.0.0", "auth": "root:priv-pass",
            })
            self.assertEqual(mw.auth, ("root", "priv-pass"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

        with DorisServer(auth="root:priv-pass") as server:
            raw = socket.create_connection(("127.0.0.1", server.port), timeout=5)
            try:
                io = wire.PacketIO(raw)
                greeting = _parse_greeting(io.read_packet(timeout=5))
                self.assertFalse(greeting["capabilities"] & wire.CLIENT_COMPRESS)
                self.assertFalse(greeting["capabilities"] & wire.CLIENT_SSL)
            finally:
                raw.close()

            client = server.connect(user="root", password="priv-pass")
            try:
                self.assertEqual(client.query("SELECT 1").rows, [["1"]])
            finally:
                client.close()

    def test_opt_in_tls_handshake_and_query(self) -> None:
        if shutil.which("openssl") is None:
            self.skipTest("openssl CLI unavailable")
        tmp = tempfile.mkdtemp(prefix="sqliteany_doris_tls_")
        try:
            cert, key = _make_self_signed_cert(tmp)
            with self.assertRaises(ValueError):
                DorisMiddleware({"data_dir": tmp, "port": 0, "tls_cert": cert})

            with DorisServer(
                auth="root:tls-secret", tls_cert=cert, tls_key=key
            ) as server:
                raw = socket.create_connection(("127.0.0.1", server.port), timeout=5)
                try:
                    io = wire.PacketIO(raw)
                    greeting = _parse_greeting(io.read_packet(timeout=5))
                    self.assertTrue(greeting["capabilities"] & wire.CLIENT_SSL)
                    caps = (
                        wire.CLIENT_PROTOCOL_41
                        | wire.CLIENT_SECURE_CONNECTION
                        | wire.CLIENT_SSL
                        | wire.CLIENT_PLUGIN_AUTH
                        | wire.CLIENT_DEPRECATE_EOF
                    )
                    ssl_request = struct.pack("<II B 23s", caps, 16 * 1024 * 1024, 255, b"")
                    io.write_packet(ssl_request)

                    ctx = ssl.create_default_context()
                    ctx.check_hostname = False
                    ctx.verify_mode = ssl.CERT_NONE
                    tls_sock = ctx.wrap_socket(raw, server_hostname="127.0.0.1")
                    io.sock = tls_sock

                    token = auth.classic_scramble("tls-secret", greeting["scramble"])
                    resp = (
                        struct.pack("<II B 23s", caps, 16 * 1024 * 1024, 255, b"")
                        + b"root\x00"
                        + bytes([len(token)]) + token
                        + b"mysql_native_password\x00"
                    )
                    io.write_packet(resp)
                    ok_pkt = io.read_packet(timeout=5)
                    self.assertEqual(ok_pkt[0], 0x00)

                    # Execute SELECT 42 over the encrypted MySQL connection.
                    io.reset()
                    io.write_packet(b"\x03SELECT 42")
                    col_count = io.read_packet(timeout=5)
                    self.assertEqual(col_count, b"\x01")
                    io.read_packet(timeout=5)  # column definition
                    row_pkt = io.read_packet(timeout=5)
                    self.assertEqual(row_pkt, b"\x0242")
                    eof_pkt = io.read_packet(timeout=5)
                    self.assertEqual(eof_pkt[0], 0xFE)
                    tls_sock.close()
                finally:
                    raw.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
