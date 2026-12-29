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
                    "CREATE TABLE demo_events (id INT COMMENT 'CartridgeDB Doris demo v1') "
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

    def test_overview_is_read_only_and_returns_rich_metadata(self) -> None:
        with ConsoleTestServer() as server:
            db_path = os.path.join(server.tmp, "doris.db")
            self.assertFalse(os.path.exists(db_path))
            status, overview = server.api("GET", "/api/doris/overview")
            self.assertEqual(status, 200, overview)
            self.assertFalse(os.path.exists(db_path))
            self.assertEqual(overview["data"]["databases"], ["information_schema"])

            server.api("POST", "/api/doris/demo")
            status, overview = server.api(
                "GET", "/api/doris/overview", query={"database": "sqliteanything_demo"})
            self.assertEqual(status, 200, overview)
            data = overview["data"]
            self.assertIn("databaseSummaries", data)
            self.assertIn("keyModelCounts", data)
            self.assertIsNotNone(data["totalRows"])
            self.assertGreater(data["totalRows"], 0)
            self.assertEqual(data["tables"][0]["rows"], 3)
            self.assertIn("keyModel", data["tables"][0])

            status, table = server.api(
                "GET", "/api/doris/table",
                query={"database": "sqliteanything_demo", "name": "demo_events"})
            self.assertEqual(status, 200, table)
            self.assertIn("createSql", table["data"])
            self.assertTrue(table["data"]["createSql"])
            self.assertIn("keyModel", table["data"])
            self.assertIn("keyColumns", table["data"])

            status, result = server.api(
                "POST", "/api/doris/query",
                body={"database": "sqliteanything_demo", "sql": "SELECT 1 AS ok"})
            self.assertEqual(status, 200, result)
            self.assertIn("elapsedMs", result["data"])

    def test_create_database_table_and_catalog(self) -> None:
        with ConsoleTestServer() as server:
            # 1. 新建数据库与校验
            status, res = server.api(
                "POST", "/api/doris/databases", body={"name": "biz_dw"})
            self.assertEqual(status, 200, res)
            self.assertEqual(res["data"]["database"], "biz_dw")

            status, dup = server.api(
                "POST", "/api/doris/databases", body={"name": "biz_dw"})
            self.assertEqual(dup["error"]["code"], "DorisError")
            self.assertEqual(status, 409, dup)

            status, bad = server.api(
                "POST", "/api/doris/databases", body={"name": "information_schema"})
            self.assertEqual(status, 400, bad)

            # 2. 新建 UNIQUE KEY 表与校验
            status, tbl = server.api(
                "POST", "/api/doris/tables",
                body={
                    "database": "biz_dw",
                    "name": "fact_orders",
                    "keyModel": "UNIQUE",
                    "columns": [
                        {"name": "order_id", "type": "BIGINT", "isKey": True, "nullable": False},
                        {"name": "amount", "type": "DECIMAL(18, 2)", "nullable": True, "default": "0"},
                        {"name": "note", "type": "STRING", "nullable": True},
                    ],
                })
            self.assertEqual(status, 200, tbl)
            self.assertEqual(tbl["data"]["keyModel"], "UNIQUE")

            status, bad_tbl = server.api(
                "POST", "/api/doris/tables",
                body={
                    "database": "biz_dw",
                    "name": "no_key",
                    "keyModel": "DUPLICATE",
                    "columns": [{"name": "id", "type": "INT", "isKey": False}],
                })
            self.assertEqual(status, 400, bad_tbl)

            status, bad_type = server.api(
                "POST", "/api/doris/tables",
                body={
                    "database": "biz_dw",
                    "name": "inj_tbl",
                    "keyModel": "DUPLICATE",
                    "columns": [{"name": "id", "type": "INT; DROP TABLE fact_orders", "isKey": True}],
                })
            self.assertEqual(status, 400, bad_type)

            status, overview = server.api(
                "GET", "/api/doris/overview", query={"database": "biz_dw"})
            self.assertEqual(status, 200, overview)
            self.assertEqual(overview["data"]["keyModelCounts"], {"UNIQUE": 1})
            self.assertEqual(overview["data"]["tables"][0]["name"], "fact_orders")

            # 3. 外部目录创建/列表/脱敏/删除
            status, cat = server.api(
                "POST", "/api/doris/catalogs",
                body={
                    "name": "pg_demo",
                    "jdbcUrl": "jdbc:postgresql://127.0.0.1:5432/etl_data",
                    "user": "postgres",
                    "password": "CATALOG_SECRET_VALUE",
                    "driverClass": "org.postgresql.Driver",
                })
            self.assertEqual(status, 200, cat)
            self.assertNotIn("CATALOG_SECRET_VALUE", json.dumps(cat))

            status, cats = server.api("GET", "/api/doris/catalogs")
            self.assertEqual(status, 200, cats)
            self.assertNotIn("CATALOG_SECRET_VALUE", json.dumps(cats))
            self.assertEqual(len(cats["data"]["catalogs"]), 1)
            self.assertEqual(cats["data"]["catalogs"][0]["name"], "pg_demo")

            status, dropped = server.api("DELETE", "/api/doris/catalogs/pg_demo")
            self.assertEqual(status, 200, dropped)
            status, cats = server.api("GET", "/api/doris/catalogs")
            self.assertEqual(cats["data"]["catalogs"], [])

    def test_overview_hides_auth_password(self) -> None:
        with ConsoleTestServer() as server:
            svc = mock.Mock(port=9030, options={"auth": "doris_admin:SUPER_SECRET_PW"})
            project = mock.Mock(data=server.tmp)
            project.service.return_value = svc
            supervisor = mock.Mock()
            supervisor.snapshot.return_value = {
                "project": {"data": server.tmp},
                "services": [{"name": "doris", "port": 9030, "running": True}],
            }
            supervisor.active_project.return_value = project
            supervisor.get_middleware.return_value = None
            server.middleware.supervisor = supervisor

            status, overview = server.api("GET", "/api/doris/overview")
            self.assertEqual(status, 200, overview)
            self.assertNotIn("SUPER_SECRET_PW", json.dumps(overview))
            self.assertTrue(overview["data"]["authEnabled"])
            self.assertEqual(overview["data"]["authUser"], "doris_admin")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
