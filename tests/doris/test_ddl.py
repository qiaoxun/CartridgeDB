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

    def test_duplicate_key_column_cannot_be_dropped(self) -> None:
        self.session.execute(
            "CREATE TABLE events (id INT, label VARCHAR(20)) DUPLICATE KEY(id)")
        with self.assertRaises(DorisError) as raised:
            self.session.execute("ALTER TABLE events DROP COLUMN id")
        self.assertEqual(raised.exception.code, 1235)

    def test_partition_distribution_and_properties_are_accepted_but_ignored(self) -> None:
        self.session.execute(
            "CREATE TABLE daily (id INT, day DATE) ENGINE=OLAP "
            "DUPLICATE KEY(id) "
            "PARTITION BY RANGE(day) (PARTITION p1 VALUES LESS THAN ('2025-01-01')) "
            "DISTRIBUTED BY HASH(id) BUCKETS 4 "
            "PROPERTIES ('replication_num'='1')")
        self.session.execute("INSERT INTO daily VALUES (1, '2024-01-01')")
        self.assertEqual(self.session.execute("SELECT COUNT(*) FROM daily").rows, [(1,)])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
