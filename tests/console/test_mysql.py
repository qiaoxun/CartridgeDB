"""MySQL 5.7 / 8.0 控制台 API 测试：只读概览、建表、DDL、认证热更新与安全限制。"""
from __future__ import annotations

import json
import os
import sqlite3
import unittest
from types import SimpleNamespace
from unittest import mock

from server.console import mysql as mysql_console
from server.mysql.core import MySQL57Middleware, MySQL80Middleware
from tests.console.helper import ConsoleTestServer


class _FakeSupervisor:
    def __init__(self, data_dir: str, service_name: str, options: dict,
                 port: int) -> None:
        self._data_dir = data_dir
        self._service_name = service_name
        self._service = SimpleNamespace(port=port, options=options, enabled=True)
        self._project = SimpleNamespace(
            id="default",
            name="default",
            data=data_dir,
            service=lambda name: self._service if name == service_name else None,
        )
        self.live_mw = None
        self.saved = 0
        self.fail_save = False

    def snapshot(self) -> dict:
        return {
            "project": {"id": "default", "name": "default", "data": self._data_dir},
            "services": [{
                "name": self._service_name,
                "port": self._service.port,
                "running": True,
            }],
        }

    def active_project(self):
        return self._project

    def get_middleware(self, name: str):
        return self.live_mw if name == self._service_name else None

    def save_config(self) -> None:
        if self.fail_save:
            raise RuntimeError("disk full")
        self.saved += 1


class MySQLConsoleEnhancementTests(unittest.TestCase):
    def test_overview_readonly_metadata_and_no_password_leak(self) -> None:
        with ConsoleTestServer() as server:
            opts = {
                "database": "app_db",
                "auth": "mysql_admin:SUPER_SECRET_MYSQL_PW",
                "auth_plugin": "mysql_native_password",
            }
            server.middleware.supervisor = _FakeSupervisor(
                server.tmp, "mysql57", opts, port=3307)

            db_path = os.path.join(server.tmp, "mysql57.db")
            self.assertFalse(os.path.exists(db_path))

            status, payload = server.api("GET", "/api/mysql57/overview")
            self.assertEqual(status, 200, payload)
            # overview 不应创建不存在的数据文件
            self.assertFalse(os.path.exists(db_path))
            raw = json.dumps(payload)
            self.assertNotIn("SUPER_SECRET_MYSQL_PW", raw)
            data = payload["data"]
            self.assertEqual(data["version"], "5.7.44")
            self.assertEqual(data["serverVersion"], "5.7.44")
            self.assertEqual(data["major"], "5.7")
            self.assertEqual(data["port"], 3307)
            self.assertEqual(data["database"], "app_db")
            self.assertEqual(data["authPlugin"], "mysql_native_password")
            self.assertTrue(data["authEnabled"])
            self.assertEqual(data["authUser"], "mysql_admin")

    def test_create_table_view_ddl_and_count_skip(self) -> None:
        with ConsoleTestServer() as server:
            status, created = server.api(
                "POST", "/api/mysql80/tables",
                body={
                    "name": "orders",
                    "columns": [
                        {"name": "id", "type": "BIGINT", "primaryKey": True,
                         "notNull": True, "autoIncrement": True},
                        {"name": "code", "type": "VARCHAR(64)", "notNull": True},
                        {"name": "amount", "type": "DECIMAL(18, 2)", "default": "0"},
                    ],
                })
            self.assertEqual(status, 200, created)
            self.assertIn("AUTO_INCREMENT", created["data"]["sql"])

            # 复合主键与非法校验
            status, comp = server.api(
                "POST", "/api/mysql80/tables",
                body={
                    "name": "order_items",
                    "columns": [
                        {"name": "order_id", "type": "BIGINT", "primaryKey": True, "notNull": True},
                        {"name": "line_no", "type": "INT", "primaryKey": True, "notNull": True},
                    ],
                })
            self.assertEqual(status, 200, comp)

            status, dup = server.api(
                "POST", "/api/mysql80/tables",
                body={"name": "orders", "columns": [{"name": "id", "type": "INT"}]})
            self.assertEqual(status, 409, dup)

            status, bad_type = server.api(
                "POST", "/api/mysql80/tables",
                body={"name": "bad", "columns": [{"name": "id", "type": "INT; DROP TABLE orders"}]})
            self.assertEqual(status, 400, bad_type)

            status, bad_ai = server.api(
                "POST", "/api/mysql80/tables",
                body={"name": "bad_ai", "columns": [{"name": "id", "type": "INT", "autoIncrement": True}]})
            self.assertEqual(status, 400, bad_ai)

            # 创建视图检查 objectType
            conn = sqlite3.connect(os.path.join(server.tmp, "mysql80.db"))
            try:
                conn.execute("CREATE VIEW v_orders AS SELECT id, code FROM orders")
                conn.commit()
            finally:
                conn.close()

            status, overview = server.api("GET", "/api/mysql80/overview")
            self.assertEqual(status, 200, overview)
            by_name = {t["name"]: t for t in overview["data"]["tables"]}
            self.assertEqual(by_name["orders"]["objectType"], "TABLE")
            self.assertEqual(by_name["v_orders"]["objectType"], "VIEW")

            status, tbl = server.api("GET", "/api/mysql80/table", query={"name": "orders"})
            self.assertEqual(status, 200, tbl)
            self.assertTrue(tbl["data"]["createSql"])

            with mock.patch.object(mysql_console, "_AUTO_COUNT_MAX_BYTES", 0):
                status, skipped = server.api("GET", "/api/mysql80/overview")
            self.assertTrue(skipped["data"]["countsSkipped"])
            self.assertIsNone(skipped["data"]["totalRows"])

    def test_auth_manage_reveal_hot_sync_and_rollback(self) -> None:
        with ConsoleTestServer() as server:
            opts = {"database": "sqliteany", "auth": None}
            sup = _FakeSupervisor(server.tmp, "mysql80", opts, port=3306)
            live_mw = MySQL80Middleware({"data_dir": server.tmp, "port": 0})
            sup.live_mw = live_mw
            server.middleware.supervisor = sup

            # 启用认证
            status, payload = server.api(
                "PUT", "/api/mysql80/auth",
                body={"enabled": True, "user": "root", "password": "INIT_PASSWORD"})
            self.assertEqual(status, 200, payload)
            self.assertTrue(payload["data"]["hotReloaded"])
            self.assertEqual(opts["auth"], "root:INIT_PASSWORD")
            self.assertEqual(live_mw.auth, ("root", "INIT_PASSWORD"))

            # GET /auth 不返回密码
            status, info = server.api("GET", "/api/mysql80/auth")
            self.assertEqual(status, 200, info)
            self.assertNotIn("INIT_PASSWORD", json.dumps(info))
            self.assertTrue(info["data"]["authEnabled"])

            # GET /auth/password 返回密码且 no-store
            status, headers, body = server.request("GET", "/api/mysql80/auth/password")
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("cache-control"), "no-store")
            self.assertEqual(
                json.loads(body.decode("utf-8"))["data"]["password"],
                "INIT_PASSWORD")

            # 修改用户名但留空密码保留原密码
            status, payload = server.api(
                "PUT", "/api/mysql80/auth",
                body={"enabled": True, "user": "app_user", "password": ""})
            self.assertEqual(status, 200, payload)
            self.assertEqual(opts["auth"], "app_user:INIT_PASSWORD")
            self.assertEqual(live_mw.auth, ("app_user", "INIT_PASSWORD"))

            # 保存失败时回滚
            sup.fail_save = True
            status, payload = server.api(
                "PUT", "/api/mysql80/auth",
                body={"enabled": True, "user": "bad_user", "password": "NEW"})
            self.assertEqual(status, 500, payload)
            self.assertEqual(opts["auth"], "app_user:INIT_PASSWORD")
            self.assertEqual(live_mw.auth, ("app_user", "INIT_PASSWORD"))
            sup.fail_save = False

            # 关闭认证
            status, payload = server.api(
                "PUT", "/api/mysql80/auth", body={"enabled": False})
            self.assertEqual(status, 200, payload)
            self.assertIsNone(opts["auth"])
            self.assertIsNone(live_mw.auth)

    def test_mysql57_live_sync_and_query_rejects_multi_statement(self) -> None:
        with ConsoleTestServer() as server:
            live_mw = MySQL57Middleware({"data_dir": server.tmp, "port": 0})
            live_mw.sync_auth("dev:pass57")
            self.assertEqual(live_mw.auth, ("dev", "pass57"))
            live_mw.sync_auth(None)
            self.assertIsNone(live_mw.auth)

            server.api("POST", "/api/mysql57/tables", body={
                "name": "t1", "columns": [{"name": "id", "type": "INT"}]})
            status, multi = server.api(
                "POST", "/api/mysql57/query",
                body={"sql": "SELECT 1; SELECT 2"})
            self.assertEqual(status, 400, multi)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
