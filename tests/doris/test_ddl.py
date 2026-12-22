from __future__ import annotations

import sqlite3
import unittest

from server.doris.session import DorisError, DorisSession


class DorisDdlTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.session = DorisSession(self.conn)
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")

    def tearDown(self) -> None:
        self.conn.close()

    def test_drop_table_removes_logical_and_physical_table(self) -> None:
        self.session.execute(
            "CREATE TABLE events (id INT) DUPLICATE KEY(id)")
        physical = self.session.catalog.table("analytics", "events")["physical"]

        self.session.execute("DROP TABLE events")

        self.assertIsNone(self.session.catalog.table("analytics", "events"))
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (physical,)).fetchone())
        self.session.execute("DROP TABLE IF EXISTS events")

    def test_truncate_table_removes_rows(self) -> None:
        self.session.execute(
            "CREATE TABLE events (id INT) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO events VALUES (1), (2)")

        self.session.execute("TRUNCATE TABLE events")

        self.assertEqual(self.session.execute("SELECT COUNT(*) FROM events").rows, [(0,)])

    def test_alter_add_rename_and_drop_column_preserves_rows(self) -> None:
        self.session.execute(
            "CREATE TABLE events (id INT, label VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO events VALUES (1, 'kept')")

        self.session.execute("ALTER TABLE events ADD COLUMN note VARCHAR(20) DEFAULT 'x'")
        self.assertEqual(self.session.execute("SELECT note FROM events").rows, [("x",)])
        self.session.execute("ALTER TABLE events RENAME COLUMN label TO category")
        self.assertEqual(self.session.execute("SELECT category FROM events").rows,
                         [("kept",)])
        self.session.execute("ALTER TABLE events DROP COLUMN note")
        self.assertEqual(self.session.execute("SELECT category FROM events").rows,
                         [("kept",)])

    def test_default_string_keywords_are_not_parsed_as_constraints(self) -> None:
        self.session.execute(
            "CREATE TABLE defaults (id INT, value VARCHAR(80) "
            "DEFAULT 'NULL NOT NULL UNSIGNED') DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO defaults (id) VALUES (1)")
        self.assertEqual(self.session.execute("SELECT value FROM defaults").rows,
                         [("NULL NOT NULL UNSIGNED",)])

    def test_alter_column_lookup_is_case_insensitive_and_preserves_spelling(self) -> None:
        self.session.execute(
            "CREATE TABLE events (OrderID INT, DisplayName VARCHAR(20)) "
            "DUPLICATE KEY(OrderID)")

        with self.assertRaises(DorisError) as raised:
            self.session.execute("ALTER TABLE events ADD COLUMN displayname VARCHAR(20)")
        self.assertEqual(raised.exception.code, 1060)

        self.session.execute(
            "ALTER TABLE events RENAME COLUMN dIsPlAyNaMe TO Category")
        create_sql = self.session.execute("SHOW CREATE TABLE events").rows[0][1]
        self.assertIn("`OrderID` INT", create_sql)
        self.assertIn("`Category` VARCHAR(20)", create_sql)
        self.assertNotIn("DisplayName", create_sql)

        self.session.execute("ALTER TABLE events DROP COLUMN cAtEgOrY")

        create_sql = self.session.execute("SHOW CREATE TABLE events").rows[0][1]
        self.assertNotIn("Category", create_sql)

    def test_duplicate_key_column_cannot_be_dropped(self) -> None:
        self.session.execute(
            "CREATE TABLE events (id INT, label VARCHAR(20)) DUPLICATE KEY(id)")
        with self.assertRaises(DorisError) as raised:
            self.session.execute("ALTER TABLE events DROP COLUMN id")
        self.assertEqual(raised.exception.code, 1235)

    def test_unique_key_creates_sqlite_unique_constraint(self) -> None:
        self.session.execute(
            "CREATE TABLE settings (tenant_id INT NOT NULL, name VARCHAR(20) NOT NULL, "
            "value VARCHAR(20)) UNIQUE KEY(tenant_id, name)")

        record = self.session.catalog.table("analytics", "settings")

        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["key_model"], "UNIQUE")
        indexes = self.conn.execute(
            f"PRAGMA index_list('{record['physical']}')").fetchall()
        self.assertTrue(any(index[2] for index in indexes))

    def test_unique_key_resolves_column_names_case_insensitively(self) -> None:
        self.session.execute(
            "CREATE TABLE settings (TenantID INT NOT NULL, Name VARCHAR(20) NOT NULL) "
            "UNIQUE KEY(tenantid, name)")

        record = self.session.catalog.table("analytics", "settings")

        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["key_columns"], ["TenantID", "Name"])

    def test_usl_metadata_unique_key_contract(self) -> None:
        self.session.execute(
            "CREATE TABLE _meta_object_type (object_type_id VARCHAR(128) NOT NULL, "
            "table_name VARCHAR(128) NOT NULL, description TEXT) "
            "UNIQUE KEY(object_type_id)")
        self.session.execute(
            "INSERT INTO _meta_object_type VALUES "
            "('plant', 'plant_v1', 'old metadata')")
        self.session.execute(
            "INSERT INTO _meta_object_type VALUES "
            "('plant', 'plant_v2', 'replacement metadata')")

        self.assertEqual(
            self.session.execute(
                "SELECT object_type_id, table_name, description "
                "FROM _meta_object_type").rows,
            [("plant", "plant_v2", "replacement metadata")])

        self.session.execute(
            "CREATE TABLE plant (id INT, name VARCHAR(128)) DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO plant VALUES (1, 'alpha'), (1, 'beta')")

        self.assertEqual(
            self.session.execute("SELECT id, name FROM plant ORDER BY name").rows,
            [(1, "alpha"), (1, "beta")])

    def test_unique_key_rejects_nullable_and_complex_key_columns(self) -> None:
        for statement in (
            "CREATE TABLE nullable_key (id INT, value VARCHAR(20)) UNIQUE KEY(id)",
            "CREATE TABLE complex_key (id ARRAY<INT> NOT NULL) UNIQUE KEY(id)",
        ):
            with self.subTest(statement=statement):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(statement)
                self.assertEqual(raised.exception.code, 1235)

    def test_unique_key_rejects_repeated_key_columns(self) -> None:
        with self.assertRaises(DorisError) as raised:
            self.session.execute(
                "CREATE TABLE items (id INT NOT NULL) UNIQUE KEY(id, id)")
        self.assertEqual(raised.exception.code, 1064)

    def test_unique_key_rejects_malformed_key_columns(self) -> None:
        for declaration in ("id unexpected", "id,"):
            with self.subTest(declaration=declaration):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(
                        "CREATE TABLE items (id INT NOT NULL) "
                        f"UNIQUE KEY({declaration})")
                self.assertEqual(raised.exception.code, 1064)

    def test_rename_unique_key_column_preserves_show_create_key_model(self) -> None:
        self.session.execute(
            "CREATE TABLE settings (tenant_id INT NOT NULL, name VARCHAR(20) NOT NULL) "
            "UNIQUE KEY(tenant_id, name)")

        self.session.execute("ALTER TABLE settings RENAME COLUMN tenant_id TO account_id")

        create_sql = self.session.execute("SHOW CREATE TABLE settings").rows[0][1]
        self.assertIn("UNIQUE KEY (`account_id`, `name`)", create_sql)

    def test_partition_distribution_and_properties_are_accepted_but_ignored(self) -> None:
        self.session.execute(
            "CREATE TABLE daily (id INT, day DATE) ENGINE=OLAP "
            "DUPLICATE KEY(id) "
            "PARTITION BY RANGE(day) (PARTITION p1 VALUES LESS THAN ('2025-01-01')) "
            "DISTRIBUTED BY HASH(id) BUCKETS 4 "
            "PROPERTIES ('replication_num'='1')")
        self.session.execute("INSERT INTO daily VALUES (1, '2024-01-01')")
        self.assertEqual(self.session.execute("SELECT COUNT(*) FROM daily").rows, [(1,)])

    def test_show_create_preserves_accepted_options_after_alter(self) -> None:
        self.session.execute(
            "CREATE TABLE daily (id INT, day DATE) ENGINE=OLAP "
            "DUPLICATE KEY(id) "
            "PARTITION BY RANGE(day) (PARTITION p1 VALUES LESS THAN ('2025-01-01')) "
            "DISTRIBUTED BY HASH(id) BUCKETS 4 "
            "PROPERTIES ('replication_num'='1')")

        self.session.execute("ALTER TABLE daily ADD COLUMN label VARCHAR(20)")

        create_sql = self.session.execute("SHOW CREATE TABLE daily").rows[0][1]
        self.assertIn("ENGINE=OLAP", create_sql)
        self.assertIn(
            "PARTITION BY RANGE(day) (PARTITION p1 VALUES LESS THAN ('2025-01-01'))",
            create_sql)
        self.assertIn("DISTRIBUTED BY HASH(id) BUCKETS 4", create_sql)
        self.assertIn("PROPERTIES ('replication_num'='1')", create_sql)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
