from __future__ import annotations

import json
import socket
import tempfile
import unittest

from server.daemon import Server
from server.doris import DorisMiddleware

from .helper import DorisServer, QueryError


def raw_http(port: int, request: bytes) -> tuple[int, dict, bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=3) as client:
        client.sendall(request)
        response = b""
        while chunk := client.recv(65536):
            response += chunk
    head, _, body = response.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), {
        key.lower(): value.strip()
        for key, _, value in (line.partition(b":") for line in head.split(b"\r\n")[1:])
        if key
    }, body


class DorisFeHttpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.middleware = DorisMiddleware({
            "data_dir": self.temp.name, "port": 0, "bind": "127.0.0.1",
            "fe_http_port": 0,
        })
        self.server = Server(self.middleware, port=0)
        self.server.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.temp.cleanup()

    def test_bootstrap_is_a_loopback_only_minimal_json_endpoint(self) -> None:
        port = self.middleware.fe_http_port
        self.assertIsInstance(port, int)
        status, headers, body = raw_http(
            port, b"GET /api/bootstrap HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        self.assertEqual(status, 200)
        self.assertEqual(headers[b"content-type"], b"application/json")
        self.assertEqual(json.loads(body), {"status": "OK", "msg": "Success"})

    def test_fe_http_rejects_non_bootstrap_requests_and_bad_frames(self) -> None:
        port = self.middleware.fe_http_port
        for request, expected in (
            (b"POST /api/bootstrap HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n", 405),
            (b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n", 404),
            (b"GET /api/bootstrap?x=1 HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n", 404),
            (b"bad request\r\n\r\n", 400),
        ):
            with self.subTest(request=request):
                self.assertEqual(raw_http(port, request)[0], expected)

    def test_fe_listener_releases_its_port_for_restart(self) -> None:
        port = self.middleware.fe_http_port
        self.server.shutdown()
        restarted = DorisMiddleware({
            "data_dir": self.temp.name, "port": 0, "bind": "127.0.0.1",
            "fe_http_port": port,
        })
        server = Server(restarted, port=0)
        try:
            server.start()
            self.assertEqual(raw_http(
                restarted.fe_http_port,
                b"GET /api/bootstrap HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")[0], 200)
        finally:
            server.shutdown()

    def test_fe_listener_is_opt_in_and_rejects_non_loopback_doris_bind(self) -> None:
        disabled = DorisMiddleware({"data_dir": self.temp.name, "port": 0,
                                    "bind": "127.0.0.1"})
        self.assertIsNone(disabled.fe_http_port)
        with self.assertRaisesRegex(ValueError, "loopback"):
            DorisMiddleware({"data_dir": self.temp.name, "port": 0,
                             "bind": "0.0.0.0", "auth": "root:secret",
                             "fe_http_port": 8030})


class DorisBackendAdminProtocolTest(unittest.TestCase):
    def test_show_backends_and_local_add_backend_are_compatible_and_idempotent(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                result = client.query("SHOW BACKENDS")
                self.assertIn("BackendId", result.columns)
                self.assertIn("IP", result.columns)
                self.assertIn("Alive", result.columns)
                row = result.rows[0]
                self.assertEqual(row[result.columns.index("BackendId")], "1")
                self.assertEqual(row[result.columns.index("IP")], "127.0.0.1")
                self.assertIsNone(row[result.columns.index("LastHeartbeat")])
                self.assertEqual(row[result.columns.index("Alive")], "true")
                self.assertEqual(row[result.columns.index("Status")], '{"local":true}')
                self.assertEqual(row[result.columns.index("NodeRole")], "MIX")

                # USL's bootstrap statement: it must remain a local no-op on repeats.
                client.query("ALTER SYSTEM ADD BACKEND '127.0.0.1:9050'")
                client.query("ALTER SYSTEM ADD BACKEND '127.0.0.1:9050'")
                self.assertEqual(client.query("SHOW BACKENDS").rows, [row])
            finally:
                client.close()

    def test_admin_frontend_config_allows_single_replica_and_rejects_distributed_commands(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query(
                    "ADMIN SET FRONTEND CONFIG ('force_olap_table_replication_num' = '1')"
                )
                client.query(
                    'ADMIN SET FRONTEND CONFIG ("FORCE_OLAP_TABLE_REPLICATION_NUM" = "1")'
                )
                for statement in (
                    "ADMIN SET FRONTEND CONFIG ('force_olap_table_replication_num' = '3')",
                    "ADMIN SET FRONTEND CONFIG ('other_key' = '1')",
                    "ADMIN SET REPLICA STATUS PROPERTIES ('tablet_id' = '1')",
                    "ADMIN REBALANCE DISK",
                    "ADMIN CHECK TABLET (1)",
                ):
                    with self.subTest(statement=statement), self.assertRaises(QueryError) as raised:
                        client.query(statement)
                    self.assertEqual(raised.exception.code, 1235)
            finally:
                client.close()

    def test_configured_backend_port_is_reported_and_accepted(self) -> None:
        with DorisServer(backend_port=19050) as server:
            client = server.connect()
            try:
                result = client.query("SHOW BACKENDS")
                row = result.rows[0]
                self.assertEqual(row[result.columns.index("HeartbeatPort")], "19050")
                client.query("ALTER SYSTEM ADD BACKEND 'localhost:19050'")
            finally:
                client.close()

    def test_backend_admin_rejects_remote_malformed_and_unimplemented_commands(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                for statement in (
                    "ALTER SYSTEM ADD BACKEND 'example.test:9050'",
                    "ALTER SYSTEM ADD BACKEND '127.0.0.1:9051'",
                    "ALTER SYSTEM ADD BACKEND '127.0.0.1:9050', '127.0.0.1:9050'",
                    "ALTER SYSTEM ADD BACKEND '127.0.0.1'",
                    "ALTER SYSTEM DROP BACKEND '127.0.0.1:9050'",
                    "ALTER SYSTEM DECOMMISSION BACKEND '127.0.0.1:9050'",
                ):
                    with self.subTest(statement=statement), self.assertRaises(QueryError) as raised:
                        client.query(statement)
                    self.assertEqual(raised.exception.code, 1235)
            finally:
                client.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
