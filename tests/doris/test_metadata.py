from __future__ import annotations

import sqlite3
import unittest
from unittest import mock

from server.doris.session import DorisError, DorisSession


class DorisMetadataTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.session = DorisSession(self.conn)
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE events (id BIGINT NOT NULL, title VARCHAR(30) "
            "COMMENT 'event title', score DECIMAL(9,2) DEFAULT 0) "
            "DUPLICATE KEY(id)")

    def tearDown(self) -> None:
        self.conn.close()

    def test_show_tables_and_columns(self) -> None:
        tables = self.session.execute("SHOW TABLES")
        self.assertEqual(tables.rows, [("events",)])
        self.assertEqual(self.session.execute(
            "SHOW TABLES FROM analytics").rows, [("events",)])
        columns = self.session.execute("SHOW COLUMNS FROM events")
        self.assertEqual([row[0] for row in columns.rows], ["id", "title", "score"])
        self.assertEqual(columns.rows[1][1], "VARCHAR(30)")

    def test_show_results_obey_row_and_byte_budgets(self) -> None:
        self.session.execute("CREATE DATABASE extra")
        databases = self.session.execute(
            "SHOW DATABASES", max_rows=2, max_bytes=1024)
        self.assertEqual(len(databases.rows), 2)
        self.assertTrue(databases.truncated)

        for table in ("events_copy", "events_archive"):
            self.session.execute(
                f"CREATE TABLE {table} (id INT) DUPLICATE KEY(id)")
        tables = self.session.execute("SHOW TABLES", max_rows=2, max_bytes=1024)
        self.assertEqual(len(tables.rows), 2)
        self.assertTrue(tables.truncated)

    def test_describe_and_show_create_table(self) -> None:
        description = self.session.execute("DESC events")
        self.assertEqual(description.columns[:3], ["Field", "Type", "Null"])
        self.assertEqual(description.rows[0][0], "id")
        create = self.session.execute("SHOW CREATE TABLE events")
        self.assertEqual(create.columns, ["Table", "Create Table"])
        self.assertIn("DUPLICATE KEY", create.rows[0][1])
        self.assertIn("event title", create.rows[0][1])

    def test_basic_information_schema_tables_and_columns(self) -> None:
        result = self.session.execute(
            "SELECT TABLE_SCHEMA, TABLE_NAME FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'events'")
        self.assertEqual(result.rows, [("analytics", "events")])
        columns = self.session.execute(
            "SELECT COLUMN_NAME, DATA_TYPE FROM information_schema.columns "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'events' "
            "ORDER BY ORDINAL_POSITION")
        self.assertEqual(columns.rows,
                         [("id", "BIGINT"), ("title", "VARCHAR"), ("score", "DECIMAL")])

    def test_information_schema_refresh_ignores_string_literals(self) -> None:
        with mock.patch.object(
                self.session, "refresh_information_schema",
                wraps=self.session.refresh_information_schema) as refresh:
            self.session.execute("SELECT 'information_schema'")
            refresh.assert_not_called()
            self.session.execute(
                "SELECT TABLE_NAME FROM information_schema.tables")
            refresh.assert_called_once()

    def test_information_schema_timeout_returns_doris_error(self) -> None:
        with (mock.patch.object(
                self.session, "refresh_information_schema",
                side_effect=sqlite3.OperationalError("interrupted")),
              self.assertRaises(DorisError) as raised):
            self.session.execute("SELECT TABLE_NAME FROM information_schema.tables")
        self.assertEqual(raised.exception.code, 3024)

    def test_system_database_is_visible_but_not_droppable(self) -> None:
        self.assertIn(("information_schema",),
                      self.session.execute("SHOW DATABASES").rows)
        with self.assertRaises(DorisError):
            self.session.execute("DROP DATABASE information_schema")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
