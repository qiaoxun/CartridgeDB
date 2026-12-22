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
            "CREATE TABLE events (event_id BIGINT) DUPLICATE KEY(event_id)")
        archive = self.catalog.register_table(
            "archive", "events", columns, ["event_id"],
            "CREATE TABLE events (event_id BIGINT) DUPLICATE KEY(event_id)")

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
        self.catalog.register_table("analytics", "events", columns, ["id"], "ddl")
        self.assertIsNone(self.catalog.register_table(
            "analytics", "events", columns, ["id"], "ddl", if_not_exists=True))
        with self.assertRaises(CatalogError):
            self.catalog.register_table("analytics", "events", columns, ["id"], "ddl")

    def test_generated_physical_name_does_not_embed_untrusted_logical_name(self) -> None:
        logical = "x'; DROP TABLE _doris_catalog_tables; --"
        self.catalog.create_database(logical)
        physical = self.catalog.register_table(logical, "events", [], [], "ddl")

        self.assertRegex(physical, r"^_doris_t_[0-9a-f]{64}$")
        record = self.catalog.table(logical, "events")
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["physical"], physical)
        self.assertEqual(self.catalog.list_databases(), [logical])

    def test_drop_database_returns_physical_tables_and_removes_metadata(self) -> None:
        self.catalog.create_database("analytics")
        physical = self.catalog.register_table("analytics", "events", [], [], "ddl")
        self.assertEqual(self.catalog.drop_database("analytics"), [physical])
        self.assertEqual(self.catalog.list_databases(), [])
        self.assertIsNone(self.catalog.table("analytics", "events"))
        self.assertEqual(self.catalog.drop_database("missing", if_exists=True), [])
        with self.assertRaises(CatalogError):
            self.catalog.drop_database("missing")

    def test_drop_database_rolls_back_when_database_delete_fails(self) -> None:
        self.catalog.create_database("analytics")
        physical = self.catalog.register_table("analytics", "events", [], [], "ddl")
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
        physical = catalog.register_table("analytics", "events", [], [], "ddl")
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
                physical = second.register_table("analytics", "events", [], [], "ddl")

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
                    catalog.register_table("analytics", "events", [], [], "ddl")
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

    def test_register_table_requires_existing_database(self) -> None:
        with self.assertRaises(CatalogError):
            self.catalog.register_table("missing", "events", [], [], "ddl")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
