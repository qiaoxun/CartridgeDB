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

    def test_auto_increment_metadata_and_show_create_survive_column_rename(self) -> None:
        self.session.execute(
            "CREATE TABLE generated (id BIGINT NOT NULL AUTO_INCREMENT, value INT) "
            "DUPLICATE KEY(id)")
        record = self.session.catalog.table("analytics", "generated")
        self.assertIsNotNone(record)
        assert record is not None
        self.assertTrue(record["columns"][0]["auto_increment"])
        self.assertIn("auto_increment", self.session.execute(
            "DESC generated").rows[0][5])
        self.assertEqual(self.session.execute(
            "SELECT EXTRA FROM information_schema.columns "
            "WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='generated' "
            "AND COLUMN_NAME='id'").rows, [("auto_increment",)])

        self.session.execute("ALTER TABLE generated RENAME COLUMN id TO generated_id")

        record = self.session.catalog.table("analytics", "generated")
        assert record is not None
        self.assertTrue(record["columns"][0]["auto_increment"])
        self.assertIn("AUTO_INCREMENT", self.session.execute(
            "SHOW CREATE TABLE generated").rows[0][1])
        self.session.execute("ALTER TABLE generated ADD COLUMN note INT")
        self.assertTrue(self.session.catalog.table(
            "analytics", "generated")["columns"][0]["auto_increment"])
        self.assertEqual(self.session.execute(
            "INSERT INTO generated (value, note) VALUES (9, 3)").last_insert_id, 1)
        self.session.execute("ALTER TABLE generated DROP COLUMN note")
        self.assertEqual(self.session.execute(
            "INSERT INTO generated (value) VALUES (10)").last_insert_id, 2)

    def test_auto_increment_sequence_survives_table_rename(self) -> None:
        self.session.execute(
            "CREATE TABLE old_generated (id BIGINT NOT NULL AUTO_INCREMENT, value INT) "
            "UNIQUE KEY(id)")
        self.session.execute(
            "INSERT INTO old_generated (id, value) VALUES (25, 1)")
        self.session.execute("ALTER TABLE old_generated RENAME TO renamed_generated")

        self.assertIsNone(self.session.catalog.table("analytics", "old_generated"))
        renamed = self.session.catalog.table("analytics", "renamed_generated")
        self.assertIsNotNone(renamed)
        assert renamed is not None
        self.assertTrue(renamed["columns"][0]["auto_increment"])
        self.assertEqual(renamed["key_model"], "UNIQUE")
        self.assertIn("`renamed_generated`", self.session.execute(
            "SHOW CREATE TABLE renamed_generated").rows[0][1])
        self.assertEqual(self.session.execute(
            "INSERT INTO renamed_generated (value) VALUES (2)").last_insert_id, 26)

    def test_auto_increment_rejects_noninteger_and_multiple_columns(self) -> None:
        statements = (
            "CREATE TABLE bad_text (id VARCHAR(10) AUTO_INCREMENT) DUPLICATE KEY(id)",
            "CREATE TABLE bad_decimal (id DECIMAL(10,0) AUTO_INCREMENT) DUPLICATE KEY(id)",
            "CREATE TABLE bad_complex (id ARRAY<INT> AUTO_INCREMENT) DUPLICATE KEY(id)",
            ("CREATE TABLE bad_many (a INT AUTO_INCREMENT, b BIGINT AUTO_INCREMENT) "
             "DUPLICATE KEY(a)"),
        )
        for statement in statements:
            with self.subTest(statement=statement):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(statement)
                self.assertEqual(raised.exception.code, 1235)

    def test_auto_increment_column_cannot_be_dropped_or_added_late(self) -> None:
        self.session.execute(
            "CREATE TABLE generated (id INT AUTO_INCREMENT) DUPLICATE KEY(id)")
        for statement in (
                "ALTER TABLE generated DROP COLUMN id",
                "ALTER TABLE generated ADD COLUMN next_id INT AUTO_INCREMENT"):
            with self.subTest(statement=statement):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(statement)
                self.assertEqual(raised.exception.code, 1235)

    def test_usl_metadata_auto_increment_table_definitions(self) -> None:
        statements = (
            (
                "CREATE TABLE _meta_object_type ("
                "object_type_id VARCHAR(255) NOT NULL, id BIGINT NOT NULL AUTO_INCREMENT, "
                "table_name VARCHAR(255) NOT NULL, id_column VARCHAR(255) NOT NULL, "
                "description STRING NULL, domain_id VARCHAR(255) NOT NULL) "
                "UNIQUE KEY(object_type_id) DISTRIBUTED BY HASH(object_type_id) BUCKETS 1 "
                "PROPERTIES ('replication_num'='1')"),
            (
                "CREATE TABLE _meta_object_type_field ("
                "object_type_id VARCHAR(255) NOT NULL, field_name VARCHAR(255) NOT NULL, "
                "id BIGINT NOT NULL AUTO_INCREMENT, column_name VARCHAR(255) NOT NULL, "
                "column_type VARCHAR(255) NOT NULL, categorical TINYINT NOT NULL DEFAULT 0, "
                "description STRING NULL) UNIQUE KEY(object_type_id, field_name)"),
            (
                "CREATE TABLE _meta_link_type ("
                "link_type_id VARCHAR(255) NOT NULL, id BIGINT NOT NULL AUTO_INCREMENT, "
                "table_name VARCHAR(255) NOT NULL, src_column VARCHAR(255) NOT NULL, "
                "dst_column VARCHAR(255) NOT NULL, src_object_type_id VARCHAR(255) NOT NULL, "
                "dst_object_type_id VARCHAR(255) NOT NULL, storage_kind VARCHAR(32) NOT NULL, "
                "fk_object_type_id VARCHAR(255) NULL, fk_column VARCHAR(255) NULL, "
                "description STRING NULL, domain_id VARCHAR(255) NOT NULL) "
                "UNIQUE KEY(link_type_id)"),
            (
                "CREATE TABLE _meta_link_type_field ("
                "link_type_id VARCHAR(255) NOT NULL, field_name VARCHAR(255) NOT NULL, "
                "id BIGINT NOT NULL AUTO_INCREMENT, column_name VARCHAR(255) NOT NULL, "
                "column_type VARCHAR(255) NOT NULL, description STRING NULL) "
                "UNIQUE KEY(link_type_id, field_name)"),
        )
        for statement in statements:
            self.session.execute(statement)

        self.assertEqual(self.session.execute(
            "INSERT INTO _meta_object_type "
            "(object_type_id, table_name, id_column, description, domain_id) "
            "VALUES ('plant', 'plant', 'id', NULL, 'domain')").last_insert_id, 1)
        self.assertEqual(self.session.execute(
            "INSERT INTO _meta_object_type_field "
            "(object_type_id, field_name, column_name, column_type) "
            "VALUES ('plant', 'name', 'name', 'VARCHAR')").last_insert_id, 1)
        self.assertEqual(self.session.execute(
            "INSERT INTO _meta_link_type "
            "(link_type_id, table_name, src_column, dst_column, src_object_type_id, "
            "dst_object_type_id, storage_kind, domain_id) "
            "VALUES ('owns', 'owns', 'src', 'dst', 'plant', 'line', 'join', 'domain')"
        ).last_insert_id, 1)
        self.assertEqual(self.session.execute(
            "INSERT INTO _meta_link_type_field "
            "(link_type_id, field_name, column_name, column_type) "
            "VALUES ('owns', 'since', 'since', 'DATE')").last_insert_id, 1)

    def test_column_rename_updates_preserved_partition_and_distribution_columns(self) -> None:
        self.session.execute(
            "CREATE TABLE daily (id INT, day DATE) DUPLICATE KEY(id) "
            "PARTITION BY RANGE(day) "
            "(PARTITION p1 VALUES LESS THAN ('2025-01-01')) "
            "DISTRIBUTED BY HASH(id) BUCKETS 4")

        self.session.execute("ALTER TABLE daily RENAME COLUMN day TO event_day")
        self.session.execute("ALTER TABLE daily RENAME COLUMN id TO row_id")

        create_sql = self.session.execute("SHOW CREATE TABLE daily").rows[0][1]
        self.assertIn("PARTITION BY RANGE(event_day)", create_sql)
        self.assertIn("DISTRIBUTED BY HASH(row_id)", create_sql)
        self.assertNotIn("RANGE(day)", create_sql)
        self.assertNotIn("HASH(id)", create_sql)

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

    def test_add_named_unique_constraint_matching_unique_key_is_idempotent(self) -> None:
        self.session.execute(
            "CREATE TABLE settings (tenant_id INT NOT NULL, name VARCHAR(20) NOT NULL) "
            "UNIQUE KEY(tenant_id, name)")

        self.session.execute(
            "ALTER TABLE settings ADD CONSTRAINT uq_settings UNIQUE (tenant_id, name)")
        self.session.execute(
            "ALTER TABLE settings ADD CONSTRAINT uq_settings UNIQUE (tenant_id, name)")

        constraints = self.session.catalog.constraints("analytics", "settings")
        self.assertEqual(len(constraints), 1)
        self.assertEqual(constraints[0]["name"], "uq_settings")
        self.assertEqual(constraints[0]["constraint_type"], "UNIQUE")
        self.assertEqual(constraints[0]["columns"], ["tenant_id", "name"])
        create_sql = self.session.execute("SHOW CREATE TABLE settings").rows[0][1]
        self.assertIn("CONSTRAINT `uq_settings` UNIQUE (`tenant_id`, `name`)", create_sql)

    def test_additional_unique_constraint_creates_enforced_local_index(self) -> None:
        self.session.execute(
            "CREATE TABLE users (id INT NOT NULL, email VARCHAR(100), "
            "username VARCHAR(40)) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO users VALUES (1, 'a@example.test', 'alice')")

        self.session.execute(
            "ALTER TABLE users ADD CONSTRAINT uq_email UNIQUE (email)")

        record = self.session.catalog.table("analytics", "users")
        assert record is not None
        indexes = self.conn.execute(
            f"PRAGMA index_list('{record['physical']}')").fetchall()
        self.assertTrue(any(row[2] for row in indexes))
        with self.assertRaises(DorisError) as duplicate:
            self.session.execute(
                "INSERT INTO users VALUES (2, 'a@example.test', 'bob')")
        self.assertEqual(duplicate.exception.code, 1062)
        self.assertEqual(self.session.execute(
            "SELECT id, username FROM users").rows, [(1, "alice")])
        constraints = self.session.catalog.constraints("analytics", "users")
        self.assertEqual(constraints[0]["columns"], ["email"])
        self.assertIn("CONSTRAINT `uq_email` UNIQUE (`email`)",
                      self.session.execute("SHOW CREATE TABLE users").rows[0][1])

    def test_add_unique_constraint_validates_before_mutation(self) -> None:
        self.session.execute(
            "CREATE TABLE users (id INT NOT NULL, email VARCHAR(100), "
            "username VARCHAR(40)) DUPLICATE KEY(id)")
        invalid = (
            ("ALTER TABLE users ADD CONSTRAINT uq_unknown UNIQUE (missing)", 1072),
            ("ALTER TABLE users ADD CONSTRAINT uq_empty UNIQUE ()", 1064),
            ("ALTER TABLE users ADD CONSTRAINT uq_repeat UNIQUE (email, email)", 1064),
            ("ALTER TABLE users ADD CONSTRAINT uq_bad CHECK (id > 0)", 1235),
        )
        for statement, code in invalid:
            with self.subTest(statement=statement):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(statement)
                self.assertEqual(raised.exception.code, code)
        self.session.execute(
            "ALTER TABLE users ADD CONSTRAINT uq_name UNIQUE (email)")
        with self.assertRaises(DorisError) as conflict:
            self.session.execute(
                "ALTER TABLE users ADD CONSTRAINT uq_name UNIQUE (username)")
        self.assertEqual(conflict.exception.code, 1061)
        self.assertEqual([item["columns"] for item in
                          self.session.catalog.constraints("analytics", "users")],
                         [["email"]])

    def test_duplicate_data_rolls_back_unique_index_and_catalog_metadata(self) -> None:
        self.session.execute(
            "CREATE TABLE users (id INT NOT NULL, email VARCHAR(100)) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO users VALUES (1, 'same@example.test'), (2, 'same@example.test')")
        record = self.session.catalog.table("analytics", "users")
        assert record is not None
        indexes_before = self.conn.execute(
            f"PRAGMA index_list('{record['physical']}')").fetchall()

        with self.assertRaises(DorisError) as raised:
            self.session.execute(
                "ALTER TABLE users ADD CONSTRAINT uq_email UNIQUE (email)")

        self.assertEqual(raised.exception.code, 1062)
        self.assertEqual(self.session.catalog.constraints("analytics", "users"), [])
        self.assertEqual(self.conn.execute(
            f"PRAGMA index_list('{record['physical']}')").fetchall(), indexes_before)

    def test_unique_constraint_catalog_failure_rolls_back_local_index(self) -> None:
        self.session.execute(
            "CREATE TABLE users (id INT NOT NULL, email VARCHAR(100)) "
            "DUPLICATE KEY(id)")
        record = self.session.catalog.table("analytics", "users")
        assert record is not None
        self.conn.execute(
            "CREATE TRIGGER reject_constraint_metadata "
            "BEFORE INSERT ON _doris_catalog_constraints BEGIN "
            "SELECT RAISE(ABORT, 'blocked for test'); END")

        with self.assertRaises(DorisError):
            self.session.execute(
                "ALTER TABLE users ADD CONSTRAINT uq_email UNIQUE (email)")

        self.assertEqual(self.session.catalog.constraints("analytics", "users"), [])
        self.assertEqual(self.conn.execute(
            f"PRAGMA index_list('{record['physical']}')").fetchall(), [])

    def test_unique_constraint_tracks_column_and_table_renames(self) -> None:
        self.session.execute(
            "CREATE TABLE users (id INT NOT NULL, email VARCHAR(100)) "
            "DUPLICATE KEY(id)")
        self.session.execute("ALTER TABLE users ADD CONSTRAINT uq_email UNIQUE (email)")

        self.session.execute("ALTER TABLE users RENAME COLUMN email TO address")
        self.assertEqual(self.session.catalog.constraints(
            "analytics", "users")[0]["columns"], ["address"])
        self.session.execute("ALTER TABLE users RENAME TO accounts")
        self.assertEqual(self.session.catalog.constraints(
            "analytics", "accounts")[0]["name"], "uq_email")
        self.assertIn("UNIQUE (`address`)",
                      self.session.execute("SHOW CREATE TABLE accounts").rows[0][1])
        self.session.execute(
            "CREATE TABLE users (id INT NOT NULL, email VARCHAR(100)) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "ALTER TABLE users ADD CONSTRAINT uq_email UNIQUE (email)")
        self.assertEqual(self.session.catalog.constraints(
            "analytics", "users")[0]["columns"], ["email"])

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
