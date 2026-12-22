from __future__ import annotations

import json
import os
import sqlite3
import unittest
from unittest import mock

from server.doris.session import DorisSession
from tests.console.helper import ConsoleTestServer


class DorisConsoleTests(unittest.TestCase):
    def test_overview_reports_configured_doris_port(self) -> None:
        with ConsoleTestServer() as server:
            server.middleware.supervisor = mock.Mock()
            server.middleware.supervisor.snapshot.return_value = {
                "project": {"data": server.tmp},
                "services": [{"name": "doris", "port": 19030, "running": True}],
            }
            status, overview = server.api("GET", "/api/doris/overview")
            self.assertEqual(status, 200, overview)
            self.assertEqual(overview["data"]["port"], 19030)

            server.middleware.supervisor.snapshot.return_value["services"][0]["port"] = None
            status, overview = server.api("GET", "/api/doris/overview")
            self.assertEqual(status, 200, overview)
            self.assertEqual(overview["data"]["port"], 9030)

            server.middleware.supervisor.snapshot.return_value["services"][0].pop("port")
            status, overview = server.api("GET", "/api/doris/overview")
            self.assertEqual(status, 200, overview)
            self.assertEqual(overview["data"]["port"], 9030)

    def test_demo_overview_table_preview_and_read_only_query(self) -> None:
        with ConsoleTestServer() as server:
            status, seeded = server.api("POST", "/api/doris/demo")
            self.assertEqual(status, 200, seeded)
            self.assertGreater(seeded["data"]["count"], 0)

            status, overview = server.api(
                "GET", "/api/doris/overview", query={"database": "sqliteanything_demo"})
            self.assertEqual(status, 200, overview)
            self.assertEqual(overview["data"]["database"], "sqliteanything_demo")
            self.assertIn("demo_events", [item["name"] for item in overview["data"]["tables"]])

            status, table = server.api(
                "GET", "/api/doris/table",
                query={"database": "sqliteanything_demo", "name": "demo_events"})
            self.assertEqual(status, 200, table)
            self.assertEqual(table["data"]["totalRows"], 3)
            self.assertEqual(table["data"]["rows"][0][0], 1)

            status, result = server.api(
                "POST", "/api/doris/query",
                body={"database": "sqliteanything_demo",
                      "sql": "SELECT category, COUNT(*) AS rows FROM demo_events "
                             "GROUP BY category ORDER BY category"})
            self.assertEqual(status, 200, result)
            self.assertEqual(result["data"]["columns"], ["category", "rows"])
            self.assertTrue(result["data"]["rows"])

    def test_overview_caps_large_database_and_table_lists(self) -> None:
        with ConsoleTestServer() as server:
            server.api("POST", "/api/doris/demo")
            connection = sqlite3.connect(
                os.path.join(server.tmp, "doris.db"), isolation_level=None)
            session = DorisSession(connection)
            try:
                session.execute("CREATE DATABASE extra_one")
                session.execute("CREATE DATABASE extra_two")
                session.use_database("sqliteanything_demo")
                for name in ("extra_one", "extra_two"):
                    session.execute(
                        f"CREATE TABLE {name} (id INT) DUPLICATE KEY(id)")
            finally:
                session.close()

            with mock.patch("server.console.doris.MAX_OVERVIEW_ITEMS", 2):
                status, overview = server.api("GET", "/api/doris/overview")
                self.assertEqual(status, 200, overview)
                self.assertEqual(len(overview["data"]["databases"]), 2)
                self.assertTrue(overview["data"]["databasesTruncated"])

                status, selected = server.api(
                    "GET", "/api/doris/overview",
                    query={"database": "sqliteanything_demo"})
                self.assertEqual(status, 200, selected)
                self.assertEqual(len(selected["data"]["tables"]), 2)
                self.assertTrue(selected["data"]["tablesTruncated"])

    def test_console_query_enforces_row_and_byte_limits(self) -> None:
        with ConsoleTestServer() as server:
            server.api("POST", "/api/doris/demo")
            with mock.patch("server.console.doris.MAX_QUERY_ROWS", 2):
                status, result = server.api(
                    "POST", "/api/doris/query",
                    body={"database": "sqliteanything_demo",
                          "sql": "SELECT event_id FROM demo_events ORDER BY event_id"})
            self.assertEqual(status, 200, result)
            self.assertEqual(len(result["data"]["rows"]), 2)
            self.assertTrue(result["data"]["truncated"])
            oversized_sql = "SELECT '" + "x" * 4096 + "' AS value"
            with mock.patch("server.console.doris.MAX_QUERY_BYTES", 1024):
                status, result = server.api(
                    "POST", "/api/doris/query",
                    body={"database": "sqliteanything_demo", "sql": oversized_sql})
            self.assertEqual(status, 200, result)
            self.assertEqual(result["data"]["rows"], [])
            self.assertTrue(result["data"]["truncated"])

    def test_query_byte_budget_covers_json_encoded_binary_results(self) -> None:
        with ConsoleTestServer() as server:
            status, _headers, raw = server.request(
                "POST", "/api/doris/query",
                body={"sql": "SELECT zeroblob(2200000)"})
            self.assertEqual(status, 200, raw[:200])
            self.assertLessEqual(len(raw), 4 * 1024 * 1024)
            payload = json.loads(raw.decode("utf-8"))
            self.assertEqual(payload["data"]["rows"], [])
            self.assertTrue(payload["data"]["truncated"])

    def test_console_query_rejects_writes_and_multiple_statements(self) -> None:
        with ConsoleTestServer() as server:
            server.api("POST", "/api/doris/demo")
            status, write = server.api(
                "POST", "/api/doris/query",
                body={"database": "sqliteanything_demo",
                      "sql": "DROP TABLE demo_events"})
            self.assertEqual(status, 400, write)
            status, multi = server.api(
                "POST", "/api/doris/query",
                body={"database": "sqliteanything_demo",
                      "sql": "SELECT 1; SELECT 2"})
            self.assertEqual(status, 400, multi)
            status, malformed = server.api(
                "POST", "/api/doris/query", body={"sql": "SELECT 'unterminated"})
            self.assertEqual(status, 400, malformed)

    def test_demo_refuses_to_overwrite_unowned_reserved_database(self) -> None:
        with ConsoleTestServer() as server:
            conn = sqlite3.connect(os.path.join(server.tmp, "doris.db"),
                                   isolation_level=None)
            session = DorisSession(conn)
            try:
                session.execute("CREATE DATABASE sqliteanything_demo")
                session.use_database("sqliteanything_demo")
                session.execute("CREATE TABLE user_table (id INT) DUPLICATE KEY(id)")
                session.execute("INSERT INTO user_table VALUES (42)")
            finally:
                session.close()

            status, seeded = server.api("POST", "/api/doris/demo")
            self.assertEqual(status, 409, seeded)
            status, cleared = server.api("DELETE", "/api/doris/demo")
            self.assertEqual(status, 200, cleared)
            self.assertEqual(cleared["data"]["count"], 0)
            status, result = server.api(
                "POST", "/api/doris/query",
                body={"database": "sqliteanything_demo", "sql": "SELECT * FROM user_table"})
            self.assertEqual(status, 200, result)
            self.assertEqual(result["data"]["rows"], [[42]])

    def test_demo_cleanup_preserves_ownership_after_alter(self) -> None:
        with ConsoleTestServer() as server:
            status, seeded = server.api("POST", "/api/doris/demo")
            self.assertEqual(status, 200, seeded)
            conn = sqlite3.connect(os.path.join(server.tmp, "doris.db"),
                                   isolation_level=None)
            session = DorisSession(conn)
            try:
                session.use_database("sqliteanything_demo")
                session.execute("ALTER TABLE demo_events ADD COLUMN note VARCHAR(20)")
            finally:
                session.close()

            status, cleared = server.api("DELETE", "/api/doris/demo")
            self.assertEqual(status, 200, cleared)
            status, overview = server.api("GET", "/api/doris/overview")
            self.assertEqual(status, 200, overview)
            self.assertNotIn("sqliteanything_demo", overview["data"]["databases"])

    def test_reseed_conflict_preserves_data_when_demo_database_has_user_tables(self) -> None:
        with ConsoleTestServer() as server:
            status, seeded = server.api("POST", "/api/doris/demo")
            self.assertEqual(status, 200, seeded)
            conn = sqlite3.connect(os.path.join(server.tmp, "doris.db"),
                                   isolation_level=None)
            session = DorisSession(conn)
            try:
                session.use_database("sqliteanything_demo")
                session.execute("DROP TABLE demo_events")
                session.execute(
                    "CREATE TABLE demo_events (id INT COMMENT 'SQLiteAnything Doris demo v1') "
                    "DUPLICATE KEY(id)")
                session.execute("INSERT INTO demo_events VALUES (88)")
                session.execute("CREATE TABLE user_table (id INT) DUPLICATE KEY(id)")
                session.execute("INSERT INTO user_table VALUES (99)")
            finally:
                session.close()

            status, payload = server.api("POST", "/api/doris/demo")
            self.assertEqual(status, 409, payload)
            status, result = server.api(
                "POST", "/api/doris/query",
                body={"database": "sqliteanything_demo", "sql": "SELECT * FROM demo_events"})
            self.assertEqual(status, 200, result)
            self.assertEqual(result["data"]["rows"], [[88]])

    def test_demo_cleanup_preserves_tables_added_to_demo_database(self) -> None:
        with ConsoleTestServer() as server:
            status, seeded = server.api("POST", "/api/doris/demo")
            self.assertEqual(status, 200, seeded)
            conn = sqlite3.connect(os.path.join(server.tmp, "doris.db"),
                                   isolation_level=None)
            session = DorisSession(conn)
            try:
                session.use_database("sqliteanything_demo")
                session.execute("CREATE TABLE user_table (id INT) DUPLICATE KEY(id)")
                session.execute("INSERT INTO user_table VALUES (99)")
            finally:
                session.close()

            status, cleared = server.api("DELETE", "/api/doris/demo")
            self.assertEqual(status, 200, cleared)
            status, overview = server.api(
                "GET", "/api/doris/overview", query={"database": "sqliteanything_demo"})
            self.assertEqual(status, 200, overview)
            names = [item["name"] for item in overview["data"]["tables"]]
            self.assertIn("user_table", names)
            self.assertNotIn("demo_events", names)
            status, result = server.api(
                "POST", "/api/doris/query",
                body={"database": "sqliteanything_demo", "sql": "SELECT * FROM user_table"})
            self.assertEqual(status, 200, result)
            self.assertEqual(result["data"]["rows"], [[99]])

    def test_demo_cleanup_leaves_unrelated_database_intact(self) -> None:
        with ConsoleTestServer() as server:
            conn = sqlite3.connect(os.path.join(server.tmp, "doris.db"),
                                   isolation_level=None)
            session = DorisSession(conn)
            try:
                session.execute("CREATE DATABASE user_data")
                session.use_database("user_data")
                session.execute("CREATE TABLE personal (id INT) DUPLICATE KEY(id)")
                session.execute("INSERT INTO personal VALUES (9)")
            finally:
                session.close()

            status, seeded = server.api("POST", "/api/doris/demo")
            self.assertEqual(status, 200, seeded)
            status, cleared = server.api("DELETE", "/api/doris/demo")
            self.assertEqual(status, 200, cleared)
            status, overview = server.api("GET", "/api/doris/overview")
            self.assertEqual(status, 200, overview)
            self.assertIn("user_data", overview["data"]["databases"])
            self.assertNotIn("sqliteanything_demo", overview["data"]["databases"])

            status, result = server.api(
                "POST", "/api/doris/query",
                body={"database": "user_data", "sql": "SELECT * FROM personal"})
            self.assertEqual(status, 200, result)
            self.assertEqual(result["data"]["rows"], [[9]])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
