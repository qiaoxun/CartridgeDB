from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import shutil
import socket
import sqlite3
import struct
import tempfile
import threading
import unittest

from server.config import _coerce_option
from server.daemon import Server
from server.doris import DorisMiddleware
from server.doris.external import SnapshotCatalogImporter
from server.doris.pg_client import PgClient, PgClientError

from .helper import DorisServer, QueryError


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise ConnectionError("EOF")
        buf.extend(chunk)
    return bytes(buf)


def _send_msg(sock: socket.socket, tag: bytes, payload: bytes) -> None:
    sock.sendall(tag + struct.pack("!I", len(payload) + 4) + payload)


def _read_msg(sock: socket.socket) -> tuple[bytes, bytes]:
    head = _recv_exact(sock, 5)
    length = struct.unpack("!I", head[1:])[0]
    return head[:1], _recv_exact(sock, length - 4)


def _build_row_description(columns: list[tuple[str, int]]) -> bytes:
    out = bytearray(struct.pack("!H", len(columns)))
    for name, oid in columns:
        out.extend(name.encode("utf-8") + b"\x00")
        out.extend(struct.pack("!IhIhih", 0, 0, oid, -1, -1, 0))
    return bytes(out)


def _build_data_row(values: list[str | None]) -> bytes:
    out = bytearray(struct.pack("!H", len(values)))
    for value in values:
        if value is None:
            out.extend(struct.pack("!i", -1))
        else:
            raw = value.encode("utf-8")
            out.extend(struct.pack("!i", len(raw)) + raw)
    return bytes(out)


class FakePgServer:
    """In-process PostgreSQL v3 server supporting trust/cleartext/MD5/SCRAM-SHA-256."""

    def __init__(
        self,
        *,
        auth_mode: str = "trust",
        user: str = "pguser",
        password: str = "s3cr3t-pg-pass",
        columns: list[tuple[str, int]] | None = None,
        rows: list[list[str | None]] | None = None,
        error_text: str | None = None,
    ) -> None:
        self.auth_mode = auth_mode
        self.user = user
        self.password = password
        self.columns = columns if columns is not None else [
            ("id", 20), ("name", 25), ("score", 701), ("active", 16), ("note", 25),
        ]
        self.rows = rows if rows is not None else [
            ["1", "Alpha", "12.5", "t", "first"],
            ["2", "Beta", None, "f", None],
        ]
        self.error_text = error_text
        self.queries: list[str] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _check_auth(self, conn: socket.socket) -> bool:
        if self.auth_mode == "trust":
            _send_msg(conn, b"R", struct.pack("!I", 0))
            return True
        if self.auth_mode == "cleartext":
            _send_msg(conn, b"R", struct.pack("!I", 3))
            tag, payload = _read_msg(conn)
            if tag != b"p" or payload.rstrip(b"\x00").decode("utf-8") != self.password:
                _send_msg(conn, b"E", b"SERROR\x00C28P01\x00Mbad password\x00\x00")
                return False
            _send_msg(conn, b"R", struct.pack("!I", 0))
            return True
        if self.auth_mode == "md5":
            salt = b"1234"
            _send_msg(conn, b"R", struct.pack("!I", 5) + salt)
            tag, payload = _read_msg(conn)
            inner = hashlib.md5(
                self.password.encode("utf-8") + self.user.encode("utf-8")
            ).hexdigest().encode("ascii")
            expected = "md5" + hashlib.md5(inner + salt).hexdigest()
            if tag != b"p" or payload.rstrip(b"\x00").decode("ascii") != expected:
                _send_msg(conn, b"E", b"SERROR\x00C28P01\x00Mmd5 failed\x00\x00")
                return False
            _send_msg(conn, b"R", struct.pack("!I", 0))
            return True
        if self.auth_mode == "scram":
            _send_msg(conn, b"R", struct.pack("!I", 10) + b"SCRAM-SHA-256\x00\x00")
            tag, payload = _read_msg(conn)
            if tag != b"p":
                return False
            nul = payload.find(b"\x00")
            client_first = payload[nul + 5:].decode("utf-8")
            client_first_bare = client_first.split(",,", 1)[1]
            c_nonce = dict(p.split("=", 1) for p in client_first_bare.split(","))["r"]
            s_nonce = c_nonce + "SERVERNONCE"
            salt = b"0123456789abcdef"
            iterations = 4096
            server_first = (
                f"r={s_nonce},s={base64.b64encode(salt).decode('ascii')},i={iterations}"
            )
            _send_msg(conn, b"R", struct.pack("!I", 11) + server_first.encode("utf-8"))
            tag, payload = _read_msg(conn)
            if tag != b"p":
                return False
            client_final = payload.decode("utf-8")
            no_proof, proof_part = client_final.rsplit(",p=", 1)
            salted = hashlib.pbkdf2_hmac("sha256", self.password.encode("utf-8"), salt, iterations)
            client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
            stored_key = hashlib.sha256(client_key).digest()
            auth_msg = f"{client_first_bare},{server_first},{no_proof}".encode("utf-8")
            client_sig = hmac.new(stored_key, auth_msg, hashlib.sha256).digest()
            expected_proof = bytes(a ^ b for a, b in zip(client_key, client_sig))
            if base64.b64decode(proof_part) != expected_proof:
                _send_msg(conn, b"E", b"SERROR\x00C28P01\x00Mscram failed\x00\x00")
                return False
            server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
            server_sig = hmac.new(server_key, auth_msg, hashlib.sha256).digest()
            server_final = f"v={base64.b64encode(server_sig).decode('ascii')}"
            _send_msg(conn, b"R", struct.pack("!I", 12) + server_final.encode("utf-8"))
            _send_msg(conn, b"R", struct.pack("!I", 0))
            return True
        raise ValueError(f"unknown auth_mode: {self.auth_mode}")

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            raw_len = _recv_exact(conn, 4)
            length = struct.unpack("!I", raw_len)[0]
            _recv_exact(conn, length - 4)
            if not self._check_auth(conn):
                return
            _send_msg(conn, b"Z", b"I")
            while True:
                try:
                    tag, payload = _read_msg(conn)
                except (ConnectionError, OSError):
                    break
                if tag == b"X":
                    break
                if tag == b"Q":
                    sql = payload.rstrip(b"\x00").decode("utf-8", errors="replace")
                    self.queries.append(sql)
                    if self.error_text is not None:
                        _send_msg(
                            conn, b"E",
                            b"SERROR\x00C42000\x00M" + self.error_text.encode("utf-8") + b"\x00\x00",
                        )
                        _send_msg(conn, b"Z", b"I")
                    else:
                        _send_msg(conn, b"T", _build_row_description(self.columns))
                        for row in self.rows:
                            _send_msg(conn, b"D", _build_data_row(row))
                        _send_msg(conn, b"C", f"SELECT {len(self.rows)}\x00".encode("ascii"))
                        _send_msg(conn, b"Z", b"I")
        finally:
            conn.close()

    def close(self) -> None:
        self._stop.set()
        self._sock.close()
        self._thread.join(timeout=2.0)

    def __enter__(self) -> FakePgServer:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class PgClientAuthAndBoundsTest(unittest.TestCase):
    def test_auth_methods_trust_cleartext_md5_and_scram(self) -> None:
        for mode in ("trust", "cleartext", "md5", "scram"):
            with self.subTest(mode=mode), FakePgServer(auth_mode=mode) as pg:
                with PgClient("127.0.0.1", pg.port, "src", "pguser", "s3cr3t-pg-pass") as client:
                    cols, rows = client.fetch_table("public", "items")
                self.assertEqual([c["name"] for c in cols], ["id", "name", "score", "active", "note"])
                self.assertEqual(rows, [(1, "Alpha", 12.5, 1, "first"), (2, "Beta", None, 0, None)])

    def test_row_and_byte_limits_and_error_redaction(self) -> None:
        secret = "ultra-secret-password-42"
        with FakePgServer(password=secret) as pg:
            with self.assertRaisesRegex(PgClientError, "row limit"):
                with PgClient("127.0.0.1", pg.port, "src", "pguser", secret, max_rows=1) as client:
                    client.fetch_table("public", "items")
            with self.assertRaisesRegex(PgClientError, "byte limit"):
                with PgClient("127.0.0.1", pg.port, "src", "pguser", secret, max_bytes=4) as client:
                    client.fetch_table("public", "items")
        with FakePgServer(password=secret, error_text=f"auth failed for {secret}") as pg:
            with self.assertRaises(PgClientError) as raised:
                with PgClient("127.0.0.1", pg.port, "src", "pguser", secret) as client:
                    client.ping()
            self.assertNotIn(secret, str(raised.exception))
            self.assertIn("***", str(raised.exception))


class DorisCatalogAdminTest(unittest.TestCase):
    def _create_pg_catalog(
        self, client, name: str, port: int, *, password: str = "s3cr3t-pg-pass",
        driver_url: str = "http://127.0.0.1:1/never-fetched.jar?token=should-strip",
    ) -> None:
        client.query(f"""
            CREATE CATALOG IF NOT EXISTS {name} PROPERTIES (
                'type' = 'jdbc',
                'user' = 'pguser',
                'password' = '{password}',
                'jdbc_url' = 'jdbc:postgresql://127.0.0.1:{port}/salesforce_new',
                'driver_url' = '{driver_url}',
                'driver_class' = 'org.postgresql.Driver'
            )
        """)

    def test_create_show_query_refresh_drop_and_secret_redaction(self) -> None:
        secret = "super-secret-pg-password"
        # Listening trap socket: CREATE CATALOG must NEVER fetch driver_url.
        trap = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        trap.bind(("127.0.0.1", 0))
        trap.listen(4)
        trap.settimeout(0.1)
        trap_hits: list[bytes] = []
        stop_trap = threading.Event()

        def watch_trap() -> None:
            while not stop_trap.is_set():
                try:
                    conn, _ = trap.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                trap_hits.append(conn.recv(1024))
                conn.close()

        trap_thread = threading.Thread(target=watch_trap, daemon=True)
        trap_thread.start()
        try:
            trap_port = trap.getsockname()[1]
            with FakePgServer(auth_mode="scram", password=secret) as pg, DorisServer() as server:
                client = server.connect()
                try:
                    self._create_pg_catalog(
                        client, "pg_live", pg.port, password=secret,
                        driver_url=f"http://127.0.0.1:{trap_port}/pg.jar?token=topsecret",
                    )
                    self.assertEqual(trap_hits, [])
                    # Lazy connectivity: CREATE CATALOG didn't open a PG query yet.
                    self.assertEqual(pg.queries, [])

                    catalogs = client.query("SHOW CATALOGS").rows
                    names = [row[1] for row in catalogs]
                    self.assertIn("internal", names)
                    self.assertIn("pg_live", names)
                    self.assertEqual([r[1] for r in client.query("SHOW CATALOGS LIKE 'pg\\_%'").rows], ["pg_live"])

                    ddl = client.query("SHOW CREATE CATALOG pg_live").rows[0][1]
                    self.assertNotIn(secret, ddl)
                    self.assertNotIn("topsecret", ddl)
                    self.assertIn("'password' = '***'", ddl)

                    # Raw SQLite file must contain zero copies of the secret.
                    conn = sqlite3.connect(os.path.join(server.tmp, "doris.db"))
                    try:
                        dumped = "\n".join(conn.iterdump())
                    finally:
                        conn.close()
                    self.assertNotIn(secret, dumped)
                    self.assertNotIn("topsecret", dumped)

                    # 3-part and 4-part reads + prepared binding + local CTAS.
                    client.query("CREATE DATABASE demo")
                    client.query("USE demo")
                    rows = client.query(
                        "SELECT pg_live.public.items.id, name, score, active "
                        "FROM pg_live.public.items WHERE id >= 1 ORDER BY id"
                    ).rows
                    self.assertEqual(rows, [["1", "Alpha", "12.5", "1"], ["2", "Beta", None, "0"]])
                    client.query(
                        "CREATE TABLE local_copy AS SELECT id, name FROM pg_live.public.items"
                    )
                    self.assertEqual(
                        client.query("SELECT id, name FROM local_copy ORDER BY id").rows,
                        [["1", "Alpha"], ["2", "Beta"]],
                    )

                    # Writes/DDL against live PG tables are rejected without hitting PG.
                    query_count_before = len(pg.queries)
                    for stmt in (
                        "INSERT INTO pg_live.public.items VALUES (3, 'X', 1.0, 1, 'n')",
                        "UPDATE pg_live.public.items SET name = 'Z' WHERE id = 1",
                        "DELETE FROM pg_live.public.items WHERE id = 1",
                        "DROP TABLE pg_live.public.items",
                    ):
                        with self.subTest(stmt=stmt), self.assertRaises(QueryError) as raised:
                            client.query(stmt)
                        self.assertEqual(raised.exception.code, 1044)
                    self.assertEqual(len(pg.queries), query_count_before)

                    # Refresh clears cache so updated PG rows are visible.
                    pg.rows = [["1", "Alpha-Updated", "99.0", "t", "fresh"]]
                    client.query("REFRESH CATALOG pg_live")
                    self.assertEqual(
                        client.query("SELECT name FROM pg_live.public.items").rows,
                        [["Alpha-Updated"]],
                    )

                    # DROP CATALOG removes catalog and refuses unknown without IF EXISTS.
                    client.query("DROP CATALOG pg_live")
                    self.assertEqual(
                        [r[1] for r in client.query("SHOW CATALOGS LIKE 'pg_live'").rows], []
                    )
                    client.query("DROP CATALOG IF EXISTS pg_live")
                    with self.assertRaises(QueryError) as raised:
                        client.query("DROP CATALOG pg_live")
                    self.assertEqual(raised.exception.code, 1105)
                finally:
                    client.close()
        finally:
            stop_trap.set()
            trap.close()
            trap_thread.join(timeout=2.0)

    def test_restart_keeps_redacted_metadata_and_requires_credentials_reload(self) -> None:
        tmp = tempfile.mkdtemp(prefix="sqliteany_doris_cat_restart_")
        try:
            with FakePgServer(auth_mode="md5", password="pw-restart-secret") as pg:
                mw1 = DorisMiddleware({
                    "data_dir": tmp, "port": 0, "bind": "127.0.0.1",
                    "persist_catalog_secrets": False,
                })
                srv1 = Server(mw1, bind="127.0.0.1", port=0)
                port1 = srv1.start()
                try:
                    from tests.mysql.helper import MyClient
                    client1 = MyClient("127.0.0.1", port1)
                    client1.handshake()
                    try:
                        self._create_pg_catalog(
                            client1, "pg_restart", pg.port, password="pw-restart-secret"
                        )
                        self.assertEqual(
                            len(client1.query("SELECT id FROM pg_restart.public.items").rows), 2
                        )
                    finally:
                        client1.close()
                finally:
                    srv1.shutdown()

                # Restart with persistence disabled: metadata survives (redacted), secret does not.
                mw2 = DorisMiddleware({
                    "data_dir": tmp, "port": 0, "bind": "127.0.0.1",
                    "persist_catalog_secrets": False,
                })
                srv2 = Server(mw2, bind="127.0.0.1", port=0)
                port2 = srv2.start()
                try:
                    from tests.mysql.helper import MyClient
                    client2 = MyClient("127.0.0.1", port2)
                    client2.handshake()
                    try:
                        ddl = client2.query("SHOW CREATE CATALOG pg_restart").rows[0][1]
                        self.assertNotIn("pw-restart-secret", ddl)
                        self.assertIn("'password' = '***'", ddl)
                        with self.assertRaises(QueryError) as raised:
                            client2.query("SELECT id FROM pg_restart.public.items")
                        self.assertEqual(raised.exception.code, 1045)
                        # Re-running CREATE CATALOG IF NOT EXISTS reloads secret in memory.
                        self._create_pg_catalog(
                            client2, "pg_restart", pg.port, password="pw-restart-secret"
                        )
                        self.assertEqual(
                            len(client2.query("SELECT id FROM pg_restart.public.items").rows), 2
                        )
                    finally:
                        client2.close()
                finally:
                    srv2.shutdown()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_restart_persists_catalog_secret_in_sidecar_file(self) -> None:
        tmp = tempfile.mkdtemp(prefix="sqliteany_doris_cat_persist_")
        secret = "pw-persist-secret"
        try:
            with FakePgServer(auth_mode="md5", password=secret) as pg:
                mw1 = DorisMiddleware({"data_dir": tmp, "port": 0, "bind": "127.0.0.1"})
                srv1 = Server(mw1, bind="127.0.0.1", port=0)
                port1 = srv1.start()
                try:
                    from tests.mysql.helper import MyClient
                    client1 = MyClient("127.0.0.1", port1)
                    client1.handshake()
                    try:
                        self._create_pg_catalog(
                            client1, "pg_persist", pg.port, password=secret
                        )
                        self.assertEqual(
                            len(client1.query("SELECT id FROM pg_persist.public.items").rows), 2
                        )
                    finally:
                        client1.close()
                finally:
                    srv1.shutdown()

                secrets_file = os.path.join(tmp, ".doris_catalog_secrets.json")
                self.assertTrue(os.path.isfile(secrets_file))
                if os.name == "posix":
                    mode = os.stat(secrets_file).st_mode & 0o777
                    self.assertEqual(mode, 0o600)

                # doris.db itself must still contain zero copies of the secret.
                conn = sqlite3.connect(os.path.join(tmp, "doris.db"))
                try:
                    dumped = "\n".join(conn.iterdump())
                finally:
                    conn.close()
                self.assertNotIn(secret, dumped)

                # Restart: secret reloads automatically, queries work immediately, DDL stays redacted.
                mw2 = DorisMiddleware({"data_dir": tmp, "port": 0, "bind": "127.0.0.1"})
                srv2 = Server(mw2, bind="127.0.0.1", port=0)
                port2 = srv2.start()
                try:
                    from tests.mysql.helper import MyClient
                    client2 = MyClient("127.0.0.1", port2)
                    client2.handshake()
                    try:
                        catalogs = client2.query("SHOW CATALOGS LIKE 'pg_persist'").rows
                        self.assertEqual(len(catalogs), 1)
                        self.assertIn("credentials loaded", catalogs[0][6])
                        ddl = client2.query("SHOW CREATE CATALOG pg_persist").rows[0][1]
                        self.assertNotIn(secret, ddl)
                        self.assertIn("'password' = '***'", ddl)
                        self.assertEqual(
                            len(client2.query("SELECT id FROM pg_persist.public.items").rows), 2
                        )
                        # DROP CATALOG removes the persisted secret and cleans up the empty file.
                        client2.query("DROP CATALOG pg_persist")
                        self.assertFalse(os.path.exists(secrets_file))
                    finally:
                        client2.close()
                finally:
                    srv2.shutdown()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_host_allowlist_invalid_urls_and_unsupported_statements(self) -> None:
        self.assertEqual(_coerce_option("doris", "allowed_pg_hosts", "db.local, 10.0.0.2"), ["db.local", "10.0.0.2"])
        self.assertEqual(_coerce_option("doris", "allowed_pg_hosts", ["a.test", "b.test"]), ["a.test", "b.test"])
        self.assertIsNone(_coerce_option("doris", "allowed_pg_hosts", None))

        with DorisServer() as server:
            client = server.connect()
            try:
                # Non-loopback host rejected by default allowlist (password never echoed).
                secret = "pw-must-not-leak"
                with self.assertRaises(QueryError) as raised:
                    client.query(f"""
                        CREATE CATALOG pg_remote PROPERTIES (
                            'type' = 'jdbc', 'user' = 'u', 'password' = '{secret}',
                            'jdbc_url' = 'jdbc:postgresql://remote.example:5432/db'
                        )
                    """)
                self.assertEqual(raised.exception.code, 1235)
                self.assertNotIn(secret, str(raised.exception))

                # Embedded credentials / query params rejected.
                for bad_url in (
                    f"jdbc:postgresql://u:{secret}@127.0.0.1:5432/db",
                    f"jdbc:postgresql://127.0.0.1:5432/db?password={secret}",
                ):
                    with self.subTest(bad_url=bad_url), self.assertRaises(QueryError) as raised:
                        client.query(f"""
                            CREATE CATALOG pg_bad PROPERTIES (
                                'type' = 'jdbc', 'user' = 'u', 'password' = '{secret}',
                                'jdbc_url' = '{bad_url}'
                            )
                        """)
                    self.assertEqual(raised.exception.code, 1235)
                    self.assertNotIn(secret, str(raised.exception))

                # Unsupported statements and catalog types.
                for stmt in (
                    "SWITCH pg_live",
                    "CREATE CATALOG internal PROPERTIES ('type'='jdbc','user'='u','password'='p','jdbc_url'='jdbc:postgresql://127.0.0.1:5432/db')",
                    "DROP CATALOG internal",
                    "CREATE CATALOG c1 PROPERTIES ('type'='hive','user'='u','password'='p','jdbc_url'='jdbc:postgresql://127.0.0.1:5432/db')",
                    "CREATE CATALOG c2 PROPERTIES ('type'='jdbc','user'='u','password'='p','jdbc_url'='jdbc:postgresql://127.0.0.1:5432/db','driver_class'='com.mysql.Driver')",
                ):
                    with self.subTest(stmt=stmt), self.assertRaises(QueryError) as raised:
                        client.query(stmt)
                    self.assertEqual(raised.exception.code, 1235)
            finally:
                client.close()

    def test_snapshot_catalog_takes_precedence_over_live_catalog(self) -> None:
        tmp = tempfile.mkdtemp(prefix="sqliteany_doris_snap_prec_")
        try:
            snap_dir = os.path.join(tmp, "snap")
            os.makedirs(snap_dir)
            with open(os.path.join(snap_dir, "dept.jsonl"), "w", encoding="utf-8") as fh:
                fh.write('{"id":1,"name":"Eng"}\n')
            manifest = {
                "version": 1,
                "catalogs": [{
                    "name": "pg_salesforce",
                    "database": "snapshot",
                    "schemas": [{
                        "name": "public",
                        "tables": [{
                            "name": "dept", "format": "jsonl", "snapshot": "dept.jsonl",
                            "columns": [{"name": "id", "type": "INT"}, {"name": "name", "type": "VARCHAR"}],
                        }],
                    }],
                }],
            }
            with open(os.path.join(snap_dir, "manifest.json"), "w", encoding="utf-8") as fh:
                json.dump(manifest, fh)

            with FakePgServer() as pg, DorisServer(
                snapshot_import_root=snap_dir, snapshot_manifest="manifest.json"
            ) as server:
                client = server.connect()
                try:
                    # IF NOT EXISTS is a no-op against snapshot catalog.
                    self._create_pg_catalog(client, "pg_salesforce", pg.port)
                    self.assertEqual(
                        client.query("SELECT id, name FROM pg_salesforce.public.dept").rows,
                        [["1", "Eng"]],
                    )
                    with self.assertRaises(QueryError) as raised:
                        client.query("DROP CATALOG pg_salesforce")
                    self.assertEqual(raised.exception.code, 1235)
                    with self.assertRaises(QueryError) as raised:
                        client.query("REFRESH CATALOG pg_salesforce")
                    self.assertEqual(raised.exception.code, 1235)
                finally:
                    client.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
