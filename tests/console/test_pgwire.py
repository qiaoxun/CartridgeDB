"""pgwire 控制台 API 测试：单库兼容、多库切换、模式解析、安全限制与概览大小。"""
from __future__ import annotations

import json
import os
import sqlite3
import unittest
from types import SimpleNamespace
from unittest import mock

from server.console import pgwire as pgwire_console
from server.supervisor import _data_file_info
from tests.console.helper import ConsoleTestServer


def _make_db(path: str, statements: list[str]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        for sql in statements:
            conn.execute(sql)
        conn.commit()
    finally:
        conn.close()


class _FakeSupervisor:
    def __init__(self, data_dir: str, options: dict, port: int = 5434) -> None:
        self._data_dir = data_dir
        self._service = SimpleNamespace(port=port, options=options, enabled=True)
        self._project = SimpleNamespace(
            id="default",
            name="default",
            data=data_dir,
            service=lambda name: self._service if name == "pgwire" else None,
        )
        self.live_mw = None
        self.saved = 0
        self.fail_save = False

    def active_data_dir(self) -> str:
        return self._data_dir

    def active_project(self):
        return self._project

    def get_middleware(self, name: str):
        return self.live_mw if name == "pgwire" else None

    def save_config(self) -> None:
        if self.fail_save:
            raise RuntimeError("disk full")
        self.saved += 1

    def snapshot(self) -> dict:
        return {
            "project": {"id": "default", "name": "default", "data": self._data_dir},
            "projects": [],
            "services": [{
                "name": "pgwire",
                "label": "PostgreSQL",
                "port": self._service.port,
                "running": True,
                "dataFile": "pgwire/*.db",
                "dataSize": 0,
            }],
            "server": {},
        }


class PgwireSingleDbConsoleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = ConsoleTestServer()
        db_path = os.path.join(self.server.tmp, "pgwire.db")
        _make_db(db_path, [
            "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL, raw BLOB)",
            "INSERT INTO items VALUES (1, 'alpha', X'01AB')",
        ])

    def tearDown(self) -> None:
        self.server.stop()

    def test_single_db_overview_table_query(self):
        status, payload = self.server.api("GET", "/api/pgwire/overview")
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        self.assertFalse(data["multiDb"])
        self.assertEqual(data["tableCount"], 1)
        self.assertEqual(data["totalRows"], 1)
        self.assertEqual(len(data["databases"]), 1)

        status, payload = self.server.api(
            "GET", "/api/pgwire/table", query={"name": "items"})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["rows"][0], [1, "alpha", "\\x01ab"])

        status, payload = self.server.api(
            "POST", "/api/pgwire/query",
            body={"sql": "SELECT name FROM items WHERE id = 1"})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["rows"], [["alpha"]])

        status, payload = self.server.api(
            "POST", "/api/pgwire/query",
            body={"sql": "DELETE FROM items"})
        self.assertEqual(status, 400, payload)
        self.assertEqual(payload["error"]["code"], "ReadOnly")

    def test_single_db_rejects_create_database_but_allows_create_table(self):
        status, payload = self.server.api(
            "POST", "/api/pgwire/databases", body={"name": "another"})
        self.assertEqual(status, 400, payload)
        self.assertEqual(payload["error"]["code"], "SingleDbMode")

        status, payload = self.server.api(
            "POST", "/api/pgwire/tables",
            body={
                "name": "notes",
                "columns": [
                    {"name": "id", "type": "INTEGER", "primaryKey": True, "notNull": True},
                    {"name": "body", "type": "TEXT", "default": "empty"},
                ],
            })
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["name"], "notes")

    def test_static_page_exists(self):
        status, headers, body = self.server.request("GET", "/pgwire/index.js")
        self.assertEqual(status, 200)
        self.assertIn("text/javascript", headers["content-type"])
        self.assertTrue(body)


class PgwireMultiDbConsoleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = ConsoleTestServer()
        pg_dir = os.path.join(self.server.tmp, "pgwire")
        # 配置的默认库为空
        _make_db(os.path.join(pg_dir, "bi_semantic_dw.db"), [
            "CREATE TABLE IF NOT EXISTS _pgwire_schemas (name TEXT PRIMARY KEY, created TEXT)",
        ])
        # 有自定义模式的业务库
        _make_db(os.path.join(pg_dir, "dw.db"), [
            "CREATE TABLE IF NOT EXISTS _pgwire_schemas (name TEXT PRIMARY KEY, created TEXT)",
            "INSERT INTO _pgwire_schemas VALUES ('dw_ontology', '2026-01-01')",
            "CREATE TABLE dw_event_log (id INTEGER PRIMARY KEY, msg TEXT)",
            "INSERT INTO dw_event_log VALUES (1, 'boot')",
            'CREATE TABLE "dw_ontology.table_registry" (id INTEGER PRIMARY KEY, label TEXT)',
            'INSERT INTO "dw_ontology.table_registry" VALUES (10, \'orders\')',
        ])
        # pgwire/ 下未写入配置的额外库
        _make_db(os.path.join(pg_dir, "extra_db.db"), [
            "CREATE TABLE extra_tbl (id INTEGER PRIMARY KEY)",
        ])
        # 旧版单库文件（不应出现在多库列表）
        _make_db(os.path.join(self.server.tmp, "pgwire.db"), [
            "CREATE TABLE legacy_only (id INTEGER PRIMARY KEY)",
        ])

        self.options = {
            "database": "bi_semantic_dw",
            "databases": ["bi_semantic_dw", "dw"],
            "users": {
                "postgres": {
                    "password": "SUPER_SECRET_PASSWORD_1",
                    "databases": ["bi_semantic_dw", "dw"],
                },
                "dw_reader": {
                    "password": "SUPER_SECRET_PASSWORD_2",
                    "databases": ["dw"],
                },
            },
        }
        self.server.middleware.supervisor = _FakeSupervisor(
            self.server.tmp, self.options, port=5434)

    def tearDown(self) -> None:
        self.server.stop()

    def test_overview_lists_all_dbs_and_hides_passwords(self):
        status, payload = self.server.api("GET", "/api/pgwire/overview")
        self.assertEqual(status, 200, payload)
        raw_text = json.dumps(payload)
        self.assertNotIn("SUPER_SECRET_PASSWORD_1", raw_text)
        self.assertNotIn("SUPER_SECRET_PASSWORD_2", raw_text)

        data = payload["data"]
        self.assertTrue(data["multiDb"])
        self.assertEqual(data["port"], 5434)
        self.assertEqual(data["database"], "bi_semantic_dw")
        self.assertEqual(data["defaultDatabase"], "bi_semantic_dw")
        self.assertEqual(data["tableCount"], 0)
        self.assertEqual(data["allowedUsers"], ["postgres"])

        by_name = {db["name"]: db for db in data["databases"]}
        self.assertEqual(set(by_name.keys()), {"bi_semantic_dw", "dw", "extra_db"})
        self.assertTrue(by_name["bi_semantic_dw"]["isDefault"])
        self.assertTrue(by_name["dw"]["configured"])
        self.assertEqual(by_name["dw"]["tableCount"], 2)
        self.assertEqual(by_name["dw"]["schemaCount"], 1)
        self.assertEqual(by_name["dw"]["users"], ["postgres", "dw_reader"])
        self.assertFalse(by_name["extra_db"]["configured"])
        self.assertEqual(by_name["extra_db"]["tableCount"], 1)

    def test_switch_db_schemas_table_and_query(self):
        status, payload = self.server.api(
            "GET", "/api/pgwire/overview", query={"database": "dw"})
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        self.assertEqual(data["database"], "dw")
        self.assertEqual(data["schemas"], ["public", "dw_ontology"])
        self.assertEqual(data["tableCount"], 2)
        self.assertEqual(data["totalRows"], 2)
        tables = {item["name"]: item for item in data["tables"]}
        self.assertEqual(tables["dw_ontology.table_registry"]["schema"], "dw_ontology")
        self.assertEqual(tables["dw_ontology.table_registry"]["shortName"], "table_registry")
        self.assertEqual(tables["dw_event_log"]["schema"], "public")

        status, payload = self.server.api(
            "GET", "/api/pgwire/table",
            query={"database": "dw", "name": "dw_ontology.table_registry"})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["schema"], "dw_ontology")
        self.assertEqual(payload["data"]["rows"], [[10, "orders"]])

        status, payload = self.server.api(
            "POST", "/api/pgwire/query",
            body={"database": "dw", "sql": 'SELECT label FROM "dw_ontology.table_registry"'})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["database"], "dw")
        self.assertEqual(payload["data"]["rows"], [["orders"]])

    def test_rejects_unknown_db_and_traversal(self):
        for bad_db in ("nonexistent", "../pgwire", "foo/bar"):
            status, payload = self.server.api(
                "GET", "/api/pgwire/overview", query={"database": bad_db})
            self.assertEqual(status, 404, (bad_db, payload))

            status, payload = self.server.api(
                "POST", "/api/pgwire/query",
                body={"database": bad_db, "sql": "SELECT 1"})
            self.assertEqual(status, 404, (bad_db, payload))

    def test_skips_counts_for_large_db(self):
        with mock.patch.object(pgwire_console, "_AUTO_COUNT_MAX_BYTES", 0):
            status, payload = self.server.api(
                "GET", "/api/pgwire/overview", query={"database": "dw"})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["data"]["countsSkipped"])
        self.assertIsNone(payload["data"]["totalRows"])
        self.assertTrue(all(item["rows"] is None for item in payload["data"]["tables"]))

    def test_demo_targets_selected_configured_db(self):
        status, payload = self.server.api(
            "POST", "/api/pgwire/demo", query={"database": "dw"})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["database"], "dw")

        status, payload = self.server.api(
            "GET", "/api/pgwire/overview", query={"database": "dw"})
        self.assertIn("demo_particles", [t["name"] for t in payload["data"]["tables"]])

        status, payload = self.server.api(
            "DELETE", "/api/pgwire/demo", query={"database": "dw"})
        self.assertEqual(status, 200, payload)

        status, payload = self.server.api(
            "POST", "/api/pgwire/demo", query={"database": "extra_db"})
        self.assertEqual(status, 400, payload)
        self.assertEqual(payload["error"]["code"], "UnconfiguredDatabase")

    def test_supervisor_data_file_info_sums_multidb(self):
        service = SimpleNamespace(options=self.options)
        label, size = _data_file_info(self.server.tmp, "pgwire", service)
        self.assertEqual(label, "pgwire/*.db")
        self.assertGreater(size, 0)
        # 确保统计的是 pgwire/ 目录，而不是 0 以外的旧文件本身
        expected = sum(
            os.path.getsize(os.path.join(self.server.tmp, "pgwire", f))
            for f in os.listdir(os.path.join(self.server.tmp, "pgwire"))
            if f.endswith(".db") or f.endswith(".db-wal")
        )
        self.assertEqual(size, expected)

    def test_create_database_persists_and_hot_registers(self):
        from server.pgwire.core import PgWireMiddleware

        live_mw = PgWireMiddleware({
            "data_dir": self.server.tmp,
            "port": 0,
            "database": self.options["database"],
            "databases": list(self.options["databases"]),
            "users": {
                k: {"password": v["password"], "databases": list(v["databases"])}
                for k, v in self.options["users"].items()
            },
        })
        self.server.middleware.supervisor.live_mw = live_mw

        status, payload = self.server.api(
            "POST", "/api/pgwire/databases",
            body={"name": "analytics_new", "users": ["postgres", "dw_reader"]})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["data"]["hotReloaded"])
        self.assertEqual(self.server.middleware.supervisor.saved, 1)
        self.assertIn("analytics_new", self.options["databases"])
        self.assertIn("analytics_new", self.options["users"]["postgres"]["databases"])
        self.assertIn("analytics_new", self.options["users"]["dw_reader"]["databases"])
        self.assertIn("analytics_new", live_mw.db_paths)
        self.assertIn("analytics_new", live_mw.users["dw_reader"][1])
        self.assertTrue(os.path.exists(live_mw.db_paths["analytics_new"]))

        # 重名/非法名称校验
        status, _ = self.server.api(
            "POST", "/api/pgwire/databases", body={"name": "analytics_new"})
        self.assertEqual(status, 409)
        status, _ = self.server.api(
            "POST", "/api/pgwire/databases", body={"name": "bad/name"})
        self.assertEqual(status, 400)

        # 保存 config 失败时回滚
        self.server.middleware.supervisor.fail_save = True
        status, payload = self.server.api(
            "POST", "/api/pgwire/databases", body={"name": "rollback_db"})
        self.assertEqual(status, 500, payload)
        self.assertNotIn("rollback_db", self.options["databases"])
        self.assertNotIn("rollback_db", live_mw.db_paths)
        self.assertFalse(os.path.exists(
            os.path.join(self.server.tmp, "pgwire", "rollback_db.db")))

    def test_create_table_with_schema_composite_pk_and_validation(self):
        status, payload = self.server.api(
            "POST", "/api/pgwire/tables",
            body={
                "database": "dw",
                "schema": "sales",
                "name": "order_items",
                "columns": [
                    {"name": "order_id", "type": "BIGINT", "primaryKey": True, "notNull": True},
                    {"name": "line_no", "type": "INTEGER", "primaryKey": True, "notNull": True},
                    {"name": "sku", "type": "VARCHAR(64)", "notNull": True},
                    {"name": "note", "type": "TEXT", "default": "it's ok"},
                    {"name": "created_at", "type": "TIMESTAMP", "default": "CURRENT_TIMESTAMP"},
                ],
            })
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["name"], "sales.order_items")
        self.assertEqual(payload["data"]["schema"], "sales")
        self.assertIn('PRIMARY KEY ("order_id", "line_no")', payload["data"]["sql"])

        status, payload = self.server.api(
            "GET", "/api/pgwire/overview", query={"database": "dw"})
        self.assertIn("sales", payload["data"]["schemas"])
        tbl_names = [t["name"] for t in payload["data"]["tables"]]
        self.assertIn("sales.order_items", tbl_names)

        # 重复建表
        status, _ = self.server.api(
            "POST", "/api/pgwire/tables",
            body={
                "database": "dw",
                "schema": "sales",
                "name": "order_items",
                "columns": [{"name": "id", "type": "INTEGER"}],
            })
        self.assertEqual(status, 409)

        # 非法类型与未配置库拒绝
        status, payload = self.server.api(
            "POST", "/api/pgwire/tables",
            body={
                "database": "dw",
                "name": "bad_tbl",
                "columns": [{"name": "id", "type": "INT; DROP TABLE dw_event_log"}],
            })
        self.assertEqual(status, 400, payload)

        status, payload = self.server.api(
            "POST", "/api/pgwire/tables",
            body={
                "database": "extra_db",
                "name": "blocked_tbl",
                "columns": [{"name": "id", "type": "INTEGER"}],
            })
        self.assertEqual(status, 400, payload)
        self.assertEqual(payload["error"]["code"], "UnconfiguredDatabase")

        # overview 返回 allUsers（不含密码）
        status, payload = self.server.api("GET", "/api/pgwire/overview")
        self.assertEqual(payload["data"]["allUsers"], ["postgres", "dw_reader"])

    def test_user_management_crud_reveal_and_rollback(self):
        from server.pgwire.core import PgWireMiddleware

        live_mw = PgWireMiddleware({
            "data_dir": self.server.tmp,
            "port": 0,
            "database": self.options["database"],
            "databases": list(self.options["databases"]),
            "users": {
                k: {"password": v["password"], "databases": list(v["databases"])}
                for k, v in self.options["users"].items()
            },
        })
        self.server.middleware.supervisor.live_mw = live_mw

        # 列表不含密码
        status, payload = self.server.api("GET", "/api/pgwire/users")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["authMode"], "users")
        raw = json.dumps(payload)
        self.assertNotIn("SUPER_SECRET_PASSWORD_1", raw)
        self.assertNotIn("SUPER_SECRET_PASSWORD_2", raw)

        # 按需查看密码 + no-store
        status, headers, body = self.server.request(
            "GET", "/api/pgwire/users/dw_reader/password")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("cache-control"), "no-store")
        self.assertEqual(
            json.loads(body.decode("utf-8"))["data"]["password"],
            "SUPER_SECRET_PASSWORD_2")

        # 新建「全部数据库」用户（字符串简写）并热同步
        status, payload = self.server.api(
            "POST", "/api/pgwire/users",
            body={"name": "super_admin", "password": "ADMIN_PASS_VALUE",
                  "allDatabases": True})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["data"]["hotReloaded"])
        self.assertEqual(self.options["users"]["super_admin"], "ADMIN_PASS_VALUE")
        self.assertIsNone(live_mw.users["super_admin"][1])

        # 编辑用户权限且密码留空保持原密码
        status, payload = self.server.api(
            "PUT", "/api/pgwire/users/dw_reader",
            body={"allDatabases": False, "databases": ["bi_semantic_dw", "dw"]})
        self.assertEqual(status, 200, payload)
        self.assertEqual(
            self.options["users"]["dw_reader"]["password"],
            "SUPER_SECRET_PASSWORD_2")
        self.assertEqual(
            set(live_mw.users["dw_reader"][1]),
            {"bi_semantic_dw", "dw"})

        # 编辑用户并重置密码
        status, payload = self.server.api(
            "PUT", "/api/pgwire/users/dw_reader",
            body={"password": "NEW_READER_PASS", "allDatabases": False,
                  "databases": ["dw"]})
        self.assertEqual(status, 200, payload)
        self.assertEqual(live_mw.users["dw_reader"][0], "NEW_READER_PASS")

        # 非全部数据库时不允许空列表
        status, payload = self.server.api(
            "PUT", "/api/pgwire/users/dw_reader",
            body={"allDatabases": False, "databases": []})
        self.assertEqual(status, 400, payload)

        # 保存失败时回滚配置与内存
        self.server.middleware.supervisor.fail_save = True
        status, payload = self.server.api(
            "POST", "/api/pgwire/users",
            body={"name": "ghost_user", "password": "pw", "allDatabases": True})
        self.assertEqual(status, 500, payload)
        self.assertNotIn("ghost_user", self.options["users"])
        self.assertNotIn("ghost_user", live_mw.users)
        self.server.middleware.supervisor.fail_save = False

        # 删除用户，但禁止删除最后一个用户
        for u in ("super_admin", "dw_reader"):
            status, payload = self.server.api("DELETE", f"/api/pgwire/users/{u}")
            self.assertEqual(status, 200, payload)
            self.assertNotIn(u, live_mw.users)
        status, payload = self.server.api("DELETE", "/api/pgwire/users/postgres")
        self.assertEqual(status, 400, payload)
        self.assertEqual(payload["error"]["code"], "LastUser")

    def test_user_auto_migrate_from_legacy_auth(self):
        legacy_opts = {
            "database": "bi_semantic_dw",
            "databases": ["bi_semantic_dw", "dw"],
            "auth": "legacy_admin:LEGACY_PASS",
        }
        self.server.middleware.supervisor = _FakeSupervisor(
            self.server.tmp, legacy_opts, port=5434)

        status, payload = self.server.api("GET", "/api/pgwire/users")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["authMode"], "auth")
        self.assertEqual(payload["data"]["users"][0]["name"], "legacy_admin")
        self.assertTrue(payload["data"]["users"][0]["legacy"])

        status, payload = self.server.api(
            "POST", "/api/pgwire/users",
            body={"name": "new_user", "password": "NEW_PASS",
                  "allDatabases": False, "databases": ["dw"]})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["data"]["migrated"])
        self.assertIsNone(legacy_opts["auth"])
        self.assertEqual(legacy_opts["users"]["legacy_admin"], "LEGACY_PASS")
        self.assertEqual(
            legacy_opts["users"]["new_user"],
            {"password": "NEW_PASS", "databases": ["dw"]})
        self.assertIn("legacy_admin", payload["data"]["notice"])

    def test_user_auto_migrate_from_trust_mode(self):
        trust_opts = {
            "database": "bi_semantic_dw",
            "databases": ["bi_semantic_dw"],
        }
        self.server.middleware.supervisor = _FakeSupervisor(
            self.server.tmp, trust_opts, port=5434)

        status, payload = self.server.api("GET", "/api/pgwire/users")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["authMode"], "trust")
        self.assertEqual(payload["data"]["users"], [])

        status, payload = self.server.api(
            "POST", "/api/pgwire/users",
            body={"name": "first_user", "password": "FIRST_PASS",
                  "allDatabases": True})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["data"]["migrated"])
        self.assertEqual(trust_opts["users"], {"first_user": "FIRST_PASS"})


