from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from server.doris.catalog import Catalog, CatalogError


class CatalogTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.catalog = Catalog(self.conn)

    def tearDown(self) -> None:
        self.conn.close()

    def test_same_table_name_is_isolated_between_logical_databases(self) -> None:
        self.catalog.create_database("analytics")
        self.catalog.create_database("archive")
        columns = [{"name": "event_id", "type": "BIGINT",
                    "nullable": True, "default": None}]
        live = self.catalog.register_table(
            "analytics", "events", columns, ["event_id"],
            "CREATE TABLE events (event_id BIGINT) DUPLICATE KEY(event_id)",
            key_model="DUPLICATE")
        archive = self.catalog.register_table(
            "archive", "events", columns, ["event_id"],
            "CREATE TABLE events (event_id BIGINT) DUPLICATE KEY(event_id)",
            key_model="DUPLICATE")

        self.assertNotEqual(live, archive)
        live_record = self.catalog.table("analytics", "events")
        archive_record = self.catalog.table("archive", "events")
        self.assertIsNotNone(live_record)
        self.assertIsNotNone(archive_record)
        assert live_record is not None and archive_record is not None
        self.assertEqual(live_record["physical"], live)
        self.assertEqual(archive_record["physical"], archive)
        self.assertEqual(self.catalog.tables("analytics")[0]["name"], "events")

    def test_create_if_not_exists_is_idempotent_but_plain_duplicate_fails(self) -> None:
        self.catalog.create_database("analytics")
        self.assertFalse(self.catalog.create_database("analytics", if_not_exists=True))
        with self.assertRaises(CatalogError):
            self.catalog.create_database("analytics")

        columns = [{"name": "id", "type": "INT", "nullable": True, "default": None}]
        self.catalog.register_table(
            "analytics", "events", columns, ["id"], "ddl", key_model="DUPLICATE")
        self.assertIsNone(self.catalog.register_table(
            "analytics", "events", columns, ["id"], "ddl", if_not_exists=True,
            key_model="DUPLICATE"))
        with self.assertRaises(CatalogError):
            self.catalog.register_table(
                "analytics", "events", columns, ["id"], "ddl", key_model="DUPLICATE")

    def test_generated_physical_name_does_not_embed_untrusted_logical_name(self) -> None:
        logical = "x'; DROP TABLE _doris_catalog_tables; --"
        self.catalog.create_database(logical)
        physical = self.catalog.register_table(
            logical, "events", [], [], "ddl", key_model="DUPLICATE")

        self.assertRegex(physical, r"^_doris_t_[0-9a-f]{64}$")
        record = self.catalog.table(logical, "events")
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["physical"], physical)
        self.assertEqual(self.catalog.list_databases(), [logical])

    def test_drop_database_returns_physical_tables_and_removes_metadata(self) -> None:
        self.catalog.create_database("analytics")
        physical = self.catalog.register_table(
            "analytics", "events", [], [], "ddl", key_model="DUPLICATE")
        self.assertEqual(self.catalog.drop_database("analytics"), [physical])
        self.assertEqual(self.catalog.list_databases(), [])
        self.assertIsNone(self.catalog.table("analytics", "events"))
        self.assertEqual(self.catalog.drop_database("missing", if_exists=True), [])
        with self.assertRaises(CatalogError):
            self.catalog.drop_database("missing")

    def test_drop_database_rolls_back_when_database_delete_fails(self) -> None:
        self.catalog.create_database("analytics")
        physical = self.catalog.register_table(
            "analytics", "events", [], [], "ddl", key_model="DUPLICATE")
        self.conn.execute(
            "CREATE TRIGGER reject_analytics_drop "
            "BEFORE DELETE ON _doris_catalog_databases "
            "WHEN OLD.name = 'analytics' BEGIN "
            "SELECT RAISE(ABORT, 'blocked for test'); END")

        with self.assertRaises(sqlite3.IntegrityError):
            self.catalog.drop_database("analytics")

        self.assertEqual(self.catalog.list_databases(), ["analytics"])
        record = self.catalog.table("analytics", "events")
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["physical"], physical)

    def test_catalog_methods_keep_caller_transaction_open(self) -> None:
        self.conn.execute("BEGIN")
        catalog = Catalog(self.conn)
        catalog.create_database("analytics")
        physical = catalog.register_table(
            "analytics", "events", [], [], "ddl", key_model="DUPLICATE")
        self.assertEqual(catalog.drop_database("analytics"), [physical])

        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(catalog.list_databases(), [])

    def test_drop_database_uses_shared_catalog_across_connections(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqliteany_doris_catalog_") as tmp:
            path = str(Path(tmp) / "doris.db")
            first_conn = sqlite3.connect(path, isolation_level=None)
            second_conn = sqlite3.connect(path, isolation_level=None)
            try:
                first = Catalog(first_conn)
                second = Catalog(second_conn)
                first.create_database("analytics")
                physical = second.register_table(
                    "analytics", "events", [], [], "ddl", key_model="DUPLICATE")

                self.assertEqual(first.drop_database("analytics"), [physical])
                self.assertEqual(first.list_databases(), [])
                self.assertEqual(second.tables("analytics"), [])
            finally:
                first_conn.close()
                second_conn.close()

    def test_register_racing_database_drop_cannot_leave_orphan_metadata(self) -> None:
        ready = threading.Event()
        proceed = threading.Event()
        errors: list[sqlite3.OperationalError] = []
        with tempfile.TemporaryDirectory(prefix="sqliteany_doris_race_") as tmp:
            path = str(Path(tmp) / "doris.db")
            admin_conn = sqlite3.connect(path, isolation_level=None, timeout=2)
            admin_conn.execute("PRAGMA journal_mode=WAL")
            admin = Catalog(admin_conn)
            admin.create_database("analytics")

            def register() -> None:
                conn = sqlite3.connect(path, isolation_level=None, timeout=2)
                catalog = Catalog(conn)
                original = catalog._database_exists

                def wait_after_read(name: str) -> bool:
                    exists = original(name)
                    ready.set()
                    if not proceed.wait(timeout=3):
                        raise TimeoutError("test did not release the registration")
                    return exists

                catalog._database_exists = wait_after_read
                try:
                    catalog.register_table(
                        "analytics", "events", [], [], "ddl", key_model="DUPLICATE")
                except sqlite3.OperationalError as exc:
                    errors.append(exc)
                finally:
                    conn.close()

            worker = threading.Thread(target=register)
            worker.start()
            try:
                self.assertTrue(ready.wait(timeout=3))
                admin.drop_database("analytics")
            finally:
                proceed.set()
                worker.join(timeout=3)
                admin_conn.close()
            self.assertFalse(worker.is_alive())
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], sqlite3.OperationalError)

            check = sqlite3.connect(path)
            try:
                self.assertEqual(check.execute(
                    "SELECT COUNT(*) FROM _doris_catalog_databases").fetchone()[0], 0)
                self.assertEqual(check.execute(
                    "SELECT COUNT(*) FROM _doris_catalog_tables").fetchone()[0], 0)
            finally:
                check.close()

    def test_auto_increment_sequence_is_removed_with_table(self) -> None:
        self.catalog.create_database("analytics")
        physical = self.catalog.register_table(
            "analytics", "items",
            [{"name": "id", "type": "BIGINT", "nullable": False,
              "default": None, "auto_increment": True}],
            [], "ddl")
        self.catalog.create_auto_increment(physical)
        self.catalog.set_auto_increment_high_watermark(physical, 17)

        self.catalog.drop_table("analytics", "items")

        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM _doris_catalog_autoincrement "
            "WHERE physical = ?", (physical,)).fetchone()[0], 0)

    def test_register_table_requires_existing_database(self) -> None:
        with self.assertRaises(CatalogError):
            self.catalog.register_table(
                "missing", "events", [], [], "ddl", key_model="DUPLICATE")

    def test_new_catalog_records_key_model(self) -> None:
        self.catalog.create_database("analytics")
        self.catalog.register_table(
            "analytics", "items",
            [{"name": "id", "type": "INT", "nullable": False, "default": None}],
            ["id"], "ddl", key_model="UNIQUE")

        record = self.catalog.table("analytics", "items")
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["key_model"], "UNIQUE")

    def test_constraint_catalog_migrates_additively_and_is_repeatable(self) -> None:
        self.catalog.create_database("analytics")
        self.catalog.register_table(
            "analytics", "items", [], [], "ddl", key_model="DUPLICATE")
        self.conn.execute("DROP TABLE _doris_catalog_constraints")

        migrated = Catalog(self.conn)
        migrated_again = Catalog(self.conn)

        tables = {row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("_doris_catalog_constraints", tables)
        self.assertIsNotNone(migrated.table("analytics", "items"))
        self.assertEqual(migrated.constraints("analytics", "items"), [])
        self.assertEqual(migrated_again.constraints("analytics", "items"), [])

    def test_constraint_metadata_survives_catalog_reopen(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqliteany_doris_constraints_") as tmp:
            path = str(Path(tmp) / "doris.db")
            conn = sqlite3.connect(path, isolation_level=None)
            catalog = Catalog(conn)
            catalog.create_database("analytics")
            catalog.register_table(
                "analytics", "items", [], [], "ddl", key_model="DUPLICATE")
            catalog.add_constraint(
                "analytics", "items", "uq_email", "UNIQUE", ["email"],
                "_doris_u_test")
            conn.close()

            reopened = sqlite3.connect(path, isolation_level=None)
            try:
                metadata = Catalog(reopened).constraints("analytics", "items")
                self.assertEqual(metadata[0]["name"], "uq_email")
                self.assertEqual(metadata[0]["constraint_type"], "UNIQUE")
                self.assertEqual(metadata[0]["columns"], ["email"])
            finally:
                reopened.close()

    def test_constraints_persist_and_follow_table_rename_and_drop(self) -> None:
        self.catalog.create_database("analytics")
        physical = self.catalog.register_table(
            "analytics", "items", [], [], "ddl", key_model="DUPLICATE")
        assert physical is not None
        self.catalog.add_constraint(
            "analytics", "items", "uq_items", "UNIQUE", ["email"],
            "_doris_u_test")

        self.assertEqual(self.catalog.constraints("analytics", "items"), [{
            "name": "uq_items", "constraint_type": "UNIQUE",
            "columns": ["email"], "index_name": "_doris_u_test",
        }])
        self.catalog.rename_table(
            "analytics", "items", "renamed", "renamed ddl",
            rename_physical=lambda _old, _new: None)
        self.assertEqual(len(self.catalog.constraints("analytics", "renamed")), 1)
        self.catalog.drop_table("analytics", "renamed")
        self.assertEqual(self.catalog.constraints("analytics", "renamed"), [])

    def test_constraint_names_are_scoped_to_table_and_conflicts_reported(self) -> None:
        self.catalog.create_database("analytics")
        for table in ("first", "second"):
            self.catalog.register_table(
                "analytics", table, [], [], "ddl", key_model="DUPLICATE")
        self.catalog.add_constraint(
            "analytics", "first", "uq_name", "UNIQUE", ["a"], "_doris_u_a")
        with self.assertRaisesRegex(CatalogError, "约束名称已存在"):
            self.catalog.add_constraint(
                "analytics", "first", "uq_name", "UNIQUE", ["b"], "_doris_u_b")
        self.catalog.add_constraint(
            "analytics", "second", "uq_name", "UNIQUE", ["b"], "_doris_u_c")

    def test_existing_catalog_migrates_to_duplicate_key_model(self) -> None:
        self.conn.execute("DROP TABLE _doris_catalog_tables")
        self.conn.execute(
            "CREATE TABLE _doris_catalog_tables ("
            "database_name TEXT NOT NULL, name TEXT NOT NULL, physical TEXT NOT NULL UNIQUE, "
            "columns_json TEXT NOT NULL, key_columns_json TEXT NOT NULL, create_sql TEXT NOT NULL, "
            "PRIMARY KEY(database_name, name))")
        self.conn.execute("INSERT INTO _doris_catalog_databases(name) VALUES ('analytics')")
        self.conn.execute(
            "INSERT INTO _doris_catalog_tables "
            "(database_name, name, physical, columns_json, key_columns_json, create_sql) "
            "VALUES ('analytics', 'items', '_doris_t_old', '[]', '[\"id\"]', 'ddl')")

        migrated = Catalog(self.conn).table("analytics", "items")
        self.assertIsNotNone(migrated)
        assert migrated is not None
        self.assertEqual(migrated["key_model"], "DUPLICATE")

    def test_concurrent_legacy_catalog_migration_succeeds_for_all_initializers(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqliteany_doris_migration_") as tmp:
            path = str(Path(tmp) / "doris.db")
            setup = sqlite3.connect(path)
            try:
                Catalog(setup)
                setup.execute("DROP TABLE _doris_catalog_tables")
                setup.execute(
                    "CREATE TABLE _doris_catalog_tables ("
                    "database_name TEXT NOT NULL, name TEXT NOT NULL, "
                    "physical TEXT NOT NULL UNIQUE, columns_json TEXT NOT NULL, "
                    "key_columns_json TEXT NOT NULL, create_sql TEXT NOT NULL, "
                    "PRIMARY KEY(database_name, name))")
                setup.commit()
            finally:
                setup.close()

            start = threading.Barrier(2)
            errors: list[sqlite3.Error | threading.BrokenBarrierError] = []

            def initialize_catalog() -> None:
                conn = sqlite3.connect(path, isolation_level=None, timeout=2)
                try:
                    start.wait(timeout=3)
                    Catalog(conn)
                except (sqlite3.Error, threading.BrokenBarrierError) as exc:
                    errors.append(exc)
                finally:
                    conn.close()

            workers = [threading.Thread(target=initialize_catalog) for _ in range(2)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=3)

            self.assertTrue(all(not worker.is_alive() for worker in workers))
            self.assertEqual(errors, [])
            check = sqlite3.connect(path)
            try:
                columns = check.execute(
                    "PRAGMA table_info(_doris_catalog_tables)").fetchall()
                self.assertTrue(any(column[1] == "key_model" for column in columns))
            finally:
                check.close()

    def test_update_table_records_key_model(self) -> None:
        self.catalog.create_database("analytics")
        self.catalog.register_table(
            "analytics", "items", [], [], "ddl", key_model="DUPLICATE")
        self.catalog.update_table(
            "analytics", "items", [], [], "updated ddl", key_model="UNIQUE")

        record = self.catalog.table("analytics", "items")
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["key_model"], "UNIQUE")

    def test_update_table_preserves_key_model_when_omitted(self) -> None:
        self.catalog.create_database("analytics")
        self.catalog.register_table(
            "analytics", "items", [], [], "ddl", key_model="UNIQUE")

        self.catalog.update_table("analytics", "items", [], [], "updated ddl")

        record = self.catalog.table("analytics", "items")
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["key_model"], "UNIQUE")

    def test_auto_increment_column_metadata_is_stable_and_optional(self) -> None:
        self.catalog.create_database("analytics")
        columns = [
            {"name": "id", "type": "BIGINT", "nullable": False,
             "default": None, "auto_increment": True},
            {"name": "value", "type": "INT", "nullable": True,
             "default": None},
        ]
        self.catalog.register_table(
            "analytics", "items", columns, ["id"],
            "CREATE TABLE items (id BIGINT AUTO_INCREMENT) DUPLICATE KEY(id)")

        record = self.catalog.table("analytics", "items")

        self.assertIsNotNone(record)
        assert record is not None
        self.assertTrue(record["columns"][0]["auto_increment"])
        self.assertNotIn("auto_increment", record["columns"][1])

    def test_register_table_rejects_unknown_key_model(self) -> None:
        self.catalog.create_database("analytics")

        with self.assertRaisesRegex(CatalogError, "键模型错误"):
            self.catalog.register_table(
                "analytics", "items", [], [], "ddl", key_model="UNKNOWN")

        self.assertIsNone(self.catalog.table("analytics", "items"))

    def test_update_table_rejects_unknown_key_model_before_writing(self) -> None:
        self.catalog.create_database("analytics")
        self.catalog.register_table(
            "analytics", "items", [], [], "original ddl", key_model="UNIQUE")

        with self.assertRaisesRegex(CatalogError, "键模型错误"):
            self.catalog.update_table(
                "analytics", "items", [], [], "changed ddl", key_model="UNKNOWN")

        record = self.catalog.table("analytics", "items")
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["create_sql"], "original ddl")
        self.assertEqual(record["key_model"], "UNIQUE")

    def test_unknown_key_model_is_corrupt_catalog_metadata(self) -> None:
        self.catalog.create_database("analytics")
        self.catalog.register_table(
            "analytics", "items", [], [], "ddl", key_model="DUPLICATE")
        self.conn.execute(
            "UPDATE _doris_catalog_tables SET key_model = 'UNKNOWN' "
            "WHERE database_name = 'analytics' AND name = 'items'")

        with self.assertRaisesRegex(CatalogError, "键模型错误"):
            self.catalog.table("analytics", "items")

    def test_physical_name_reverse_lookup_is_internal_only(self) -> None:
        """D-b5 A：物理表名（_doris_t_<sha256>）反查只提供给改写链内部
        （session.table_record / Catalog.physical_table）；DDL 与元数据
        遍历共用的 Catalog.table() 不反查——用户语句里的 `_doris_t_`
        标识符按正常不存在路径处理（真实 Doris 报表不存在）。"""
        self.catalog.create_database("analytics")
        columns = [{"name": "event_id", "type": "BIGINT",
                    "nullable": True, "default": None}]
        physical = self.catalog.register_table(
            "analytics", "events", columns, ["event_id"],
            "CREATE TABLE events (event_id BIGINT) DUPLICATE KEY(event_id)",
            key_model="DUPLICATE")
        self.assertTrue(physical.startswith("_doris_t_"))
        # 逻辑名可查；物理名经 table() 不可查（用户可见通道已封）。
        self.assertIsNotNone(self.catalog.table("analytics", "events"))
        self.assertIsNone(self.catalog.table("analytics", physical))
        # 改写链内部的反查入口可用。
        self.assertIsNotNone(
            self.catalog.physical_table("analytics", physical))
        self.assertIsNone(
            self.catalog.physical_table("analytics", "_doris_t_abc"))

    def test_user_statements_referencing_physical_names_are_rejected(self) -> None:
        """D-b5 A（终验补漏，经理实测 SELECT 物理名仍返回行）：用户语句
        （COM_QUERY 与 PREPARE）里出现 `_doris_t_<sha256>` 物理名——即使
        该哈希恰好对应一个已存在的逻辑表——一律按表不存在拒绝；SELECT /
        DROP / ALTER / INSERT 四种形态各一条。改写链内部对改写产物
        （物理名）的解析不受影响（反向用例：写入强制/CTE/prepared 正常）。"""
        import hashlib

        from tests.doris.helper import DorisServer
        from tests.mysql.helper import QueryError

        with DorisServer(timezone_offset="+08:00") as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE physical_probe")
                client.query("USE physical_probe")
                client.query(
                    "CREATE TABLE events (id INT) DUPLICATE KEY(id)"
                    " DISTRIBUTED BY HASH(id) BUCKETS 1"
                    " PROPERTIES('replication_num'='1')")
                client.query("INSERT INTO events VALUES (1), (2)")
                physical = "_doris_t_" + hashlib.sha256(
                    b"physical_probe\0events").hexdigest()
                # 真实 Doris 语义：Table [_doris_t_…] does not exist
                #（compat 1146 表不存在，与既有未知表消息同风格）。
                for statement in (
                        f"SELECT COUNT(*) FROM physical_probe.{physical}",
                        f"SELECT COUNT(*) FROM {physical}",
                        f"SELECT id FROM events WHERE id IN (SELECT id FROM {physical})",
                        f"DROP TABLE physical_probe.{physical}",
                        f"ALTER TABLE physical_probe.{physical} ADD COLUMN extra INT",
                        f"INSERT INTO physical_probe.{physical} VALUES (9)",
                        # CREATE 也拒绝（前缀整体保留）：真实 Doris 接受该
                        # 形状建表（实测 19030），compat 更严——单向差异，
                        # 防"先建后用"把保留前缀重新变成可用通道。
                        "CREATE TABLE _doris_t_probe_name (id INT)"
                        " DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1"
                        " PROPERTIES('replication_num'='1')"):
                    with self.subTest(statement=statement[:50]):
                        with self.assertRaises(QueryError) as raised:
                            client.query(statement)
                        self.assertIn("_doris_t_", raised.exception.message)
                # 元数据遍历不暴露物理名。
                self.assertEqual(client.query("SHOW TABLES").rows,
                                 [["events"]])
            finally:
                client.close()

    def test_internal_physical_resolution_still_works(self) -> None:
        """D-b5 A 反向用例：改写链内部对改写产物（物理名）的解析不受
        入口拒绝影响——写入强制、INSERT … SELECT 逐位、UPDATE、CTE、
        prepared 全部正常。"""
        from tests.doris.helper import DorisServer

        with DorisServer(timezone_offset="+08:00") as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE physical_probe")
                client.query("USE physical_probe")
                client.query(
                    "CREATE TABLE m_w (id INT, ti TINYINT,"
                    " dec2 DECIMAL(10,2), dbl DOUBLE) UNIQUE KEY(id)"
                    " DISTRIBUTED BY HASH(id) BUCKETS 1"
                    " PROPERTIES('replication_num'='1')")
                # 写入强制（内部解析物化物理名取列类型）。
                client.query(
                    "INSERT INTO m_w (id, ti, dec2, dbl)"
                    " VALUES (1, 10 / 4, 10 / 4, 10 / 4)")
                self.assertEqual(
                    client.query(
                        "SELECT id, ti, dec2, dbl FROM m_w ORDER BY id").rows,
                    [["1", "2", "2.50", "2.5"]])
                # INSERT … SELECT 逐位强制。
                client.query(
                    "INSERT INTO m_w (id, ti, dec2) SELECT id + 9, id / 2,"
                    " id / 4 FROM m_w")
                self.assertEqual(
                    client.query(
                        "SELECT id, ti, dec2 FROM m_w WHERE id = 10").rows,
                    [["10", "0", "0.25"]])
                # UPDATE 与 CTE。
                client.query("UPDATE m_w SET ti = 7 / 2, dec2 = dec2 + 1"
                             " WHERE id = 1")
                self.assertEqual(
                    client.query(
                        "SELECT ti, dec2 FROM m_w WHERE id = 1").rows,
                    [["3", "3.50"]])
                self.assertEqual(
                    client.query(
                        "WITH c AS (SELECT id AS x FROM m_w)"
                        " SELECT x FROM c ORDER BY x").rows,
                    [["1"], ["10"]])
                # prepared。
                statement_id, _ = client.prepare(
                    "SELECT ti FROM m_w WHERE id = ?")
                self.assertEqual(
                    client.execute(statement_id, [10]).rows, [[0]])
            finally:
                client.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
