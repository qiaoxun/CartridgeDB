from __future__ import annotations

import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path

from server.daemon import Server
from server.doris import DorisMiddleware
from server.doris.memory_block import MemoryBlockError, MemoryBlockStore
from server.doris.session import DorisError, DorisSession
from tests.mysql.helper import MyClient


def request(port: int, method: str, path: str, body=None, token: str | None = "secret") -> tuple[int, bytes]:
    payload = b"" if body is None else json.dumps(body).encode()
    auth_header = b"" if token is None else f"Auth-Token: {token}\r\n".encode()
    wire = (
        f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n".encode()
        + auth_header
        + f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
        + payload
    )
    with socket.create_connection(("127.0.0.1", port), timeout=3) as client:
        client.sendall(wire)
        response = b""
        while chunk := client.recv(65536):
            response += chunk
    head, _, response_body = response.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), response_body


class MemoryBlockStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = MemoryBlockStore(str(Path(self.temp.name) / "doris.db"))

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_validates_and_persists_an_atomic_block(self) -> None:
        self.store.put("run-1", "hop_1", ["entity_id", "score"], ["BIGINT", "DOUBLE"], [[7, 1.5]])
        block = self.store.get("run-1", "hop_1")
        self.assertEqual(block.rows, [(7, 1.5)])
        with self.assertRaises(MemoryBlockError):
            self.store.put("run-1", "hop_1", ["id"], ["BIGINT"], [[1], ["bad"]])
        self.assertEqual(self.store.get("run-1", "hop_1").rows, [(7, 1.5)])

    def test_rejects_identifiers_and_schema_injection(self) -> None:
        for session, name in (("../x", "okay"), ("run", "../x"), ("run", "x;drop")):
            with self.subTest(session=session, name=name), self.assertRaises(MemoryBlockError):
                self.store.put(session, name, ["id"], ["BIGINT"], [[1]])
        with self.assertRaises(MemoryBlockError):
            self.store.put("run", "safe", ['x"; DROP TABLE x; --'], ["BIGINT"], [[1]])

    def test_rejects_identifiers_over_128_utf8_bytes(self) -> None:
        with self.assertRaisesRegex(MemoryBlockError, "session_id"):
            self.store.put("s" * 129, "block", ["id"], ["BIGINT"], [[1]])
        with self.assertRaisesRegex(MemoryBlockError, "block"):
            self.store.put("session", "b" * 129, ["id"], ["BIGINT"], [[1]])

    def test_quota_accounts_for_identifiers_and_record_overhead(self) -> None:
        import server.doris.memory_block as blocks
        old = blocks.MAX_SESSION_BYTES
        try:
            block = self.store.put("session", "block", ["id"], ["BIGINT"], [[1]])
            del block
            with self.store._connect() as conn:
                stored = conn.execute("SELECT bytes FROM _doris_memory_blocks").fetchone()[0]
            expected = (len(b"session") + len(b"block")
                        + blocks.RECORD_OVERHEAD_BYTES
                        + len(b'["id"]') + len(b'["BIGINT"]') + len(b'[[1]]'))
            self.assertEqual(stored, expected)
            blocks.MAX_SESSION_BYTES = stored
            with self.assertRaisesRegex(MemoryBlockError, "capacity"):
                self.store.put("session", "other", ["id"], ["BIGINT"], [[2]])
        finally:
            blocks.MAX_SESSION_BYTES = old

    def test_bounds_reject_without_replacing_prior_block(self) -> None:
        import server.doris.memory_block as blocks
        self.store.put("run", "kept", ["id"], ["BIGINT"], [[1]])
        old = (blocks.MAX_ROWS_PER_BLOCK, blocks.MAX_SESSION_BYTES,
               blocks.MAX_GLOBAL_BYTES)
        try:
            blocks.MAX_ROWS_PER_BLOCK = 1
            with self.assertRaises(MemoryBlockError):
                self.store.put("run", "kept", ["id"], ["BIGINT"], [[2], [3]])
            blocks.MAX_ROWS_PER_BLOCK = 100_000
            blocks.MAX_SESSION_BYTES = blocks.MAX_GLOBAL_BYTES = 8
            with self.assertRaises(MemoryBlockError):
                self.store.put("run", "large", ["id"], ["STRING"], [["too-large"]])
        finally:
            (blocks.MAX_ROWS_PER_BLOCK, blocks.MAX_SESSION_BYTES,
             blocks.MAX_GLOBAL_BYTES) = old
        self.assertEqual(self.store.get("run", "kept").rows, [(1,)])

    def test_delete_session_isolated_and_concurrent_writes_remain_valid(self) -> None:
        errors = []
        def writer(index: int) -> None:
            try:
                self.store.put("same", f"b_{index}", ["id"], ["BIGINT"], [[index]])
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
        threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.store.delete_session("same"), 8)


class MemoryBlockHttpAndSqlTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.middleware = DorisMiddleware({"data_dir": self.temp.name, "port": 0,
                                           "bind": "127.0.0.1", "memory_block_port": 0,
                                           "memory_block_auth_token": "secret"})
        self.server = Server(self.middleware, port=0)
        self.server.start()
        self.http_port = self.middleware.memory_block_port

    def tearDown(self) -> None:
        self.server.shutdown()
        self.temp.cleanup()

    def test_raw_http_auth_validation_and_session_delete(self) -> None:
        body = {"columns": ["entity_id", "score", "weight", "extra"],
                "types": ["BIGINT", "DOUBLE", "DOUBLE", "STRING"],
                "data": [[42, 0.0, 1.0, "{}"]]}
        self.assertEqual(request(self.http_port, "PUT", "/api/memory_block/s1/score_candidates", body, None)[0], 401)
        self.assertEqual(request(self.http_port, "PUT", "/api/memory_block/s1/score_candidates", body, "wrong")[0], 401)
        self.assertEqual(request(self.http_port, "PUT", "/api/memory_block/s1/../escape", body)[0], 404)
        self.assertEqual(request(self.http_port, "PUT", "/api/memory_block/s1/score_candidates", body)[0], 200)
        self.assertEqual(request(self.http_port, "DELETE", "/api/memory_block/s1", None)[0], 200)
        self.assertEqual(request(self.http_port, "DELETE", "/api/memory_block/s1", None)[0], 200)

    def test_listener_is_disabled_without_a_token_and_rejects_enabled_empty_token(self) -> None:
        disabled = DorisMiddleware({"data_dir": self.temp.name, "port": 0,
                                    "bind": "127.0.0.1"})
        self.assertIsNone(disabled.memory_block_port)
        self.assertIsNone(disabled._memory_server)
        with self.assertRaisesRegex(ValueError, "memory_block_auth_token"):
            DorisMiddleware({"data_dir": self.temp.name, "port": 0,
                             "memory_block_port": 0, "memory_block_auth_token": ""})

    def test_memory_listener_always_binds_loopback(self) -> None:
        middleware = DorisMiddleware({"data_dir": self.temp.name, "port": 0,
                                      "bind": "0.0.0.0", "auth": "root:secret",
                                      "memory_block_port": 0,
                                      "memory_block_auth_token": "secret"})
        self.assertEqual(middleware.memory_block_bind, "127.0.0.1")

    def test_tfv_select_and_write_rejection(self) -> None:
        status, _ = request(self.http_port, "PUT", "/api/memory_block/s1/candidates", {
            "columns": ["entity_id", "score", "weight", "extra"],
            "types": ["BIGINT", "DOUBLE", "DOUBLE", "STRING"],
            "data": [[7, 0.0, 1.0, "{}"], [9, 0.0, 1.0, "{}"]],
        })
        self.assertEqual(status, 200)
        session = DorisSession(__import__("sqlite3").connect(self.middleware.path, isolation_level=None))
        try:
            result = session.execute('SELECT BITMAP_AGG(entity_id) AS bm FROM memory_block("session_id" = "s1", "name" = "candidates")')
            self.assertEqual(result.columns, ["bm"])
            self.assertEqual(session.execute(
                "SELECT 'FROM memory_block(\\\"session_id\\\" = \\\"s1\\\", \\\"name\\\" = \\\"missing\\\")'").rows,
                [('FROM memory_block("session_id" = "s1", "name" = "missing")',)])
            with self.assertRaises(DorisError):
                session.execute('DELETE FROM memory_block("session_id" = "s1", "name" = "candidates")')
        finally:
            session.close()
    def test_restart_clears_blocks_and_releases_be_listener(self) -> None:
        self.assertEqual(request(self.http_port, "PUT", "/api/memory_block/s1/restart", {
            "columns": ["entity_id"], "types": ["BIGINT"], "data": [[1]],
        })[0], 200)
        port = self.http_port
        self.server.shutdown()
        restarted = DorisMiddleware({"data_dir": self.temp.name, "port": 0,
                                     "bind": "127.0.0.1", "memory_block_port": port,
                                     "memory_block_auth_token": "secret"})
        server = Server(restarted, port=0)
        try:
            server.start()
            with self.assertRaises(DorisError):
                DorisSession(__import__("sqlite3").connect(restarted.path, isolation_level=None)).execute(
                    'SELECT * FROM memory_block("session_id" = "s1", "name" = "restart")')
            self.assertEqual(request(port, "DELETE", "/api/memory_block/s1/restart")[0], 200)
        finally:
            server.shutdown()
        self.server = server

    def test_prepared_select_materializes_the_fixed_relation(self) -> None:
        self.assertEqual(request(self.http_port, "PUT", "/api/memory_block/s1/prepared", {
            "columns": ["entity_id"], "types": ["BIGINT"], "data": [[12]],
        })[0], 200)
        client = MyClient("127.0.0.1", self.server.port)
        try:
            client.handshake()
            statement_id, parameter_count = client.prepare(
                'SELECT entity_id FROM memory_block("session_id" = "s1", "name" = "prepared")')
            self.assertEqual(parameter_count, 0)
            self.assertEqual(client.execute(statement_id, []).rows, [[12]])
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
