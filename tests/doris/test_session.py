from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from server.doris.session import DorisError, DorisSession


class DorisSessionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.session = DorisSession(self.conn)

    def tearDown(self) -> None:
        self.conn.close()

    def test_database_lifecycle_and_current_database_functions(self) -> None:
        self.assertEqual(self.session.execute("SELECT DATABASE()").rows, [(None,)])
        self.session.execute("CREATE DATABASE analytics")
        result = self.session.execute("SHOW DATABASES")
        self.assertIn(("analytics",), result.rows)
        self.session.execute("USE analytics")
        self.assertEqual(self.session.execute("SELECT DATABASE()").rows,
                         [("analytics",)])
        self.assertIn("DorisCompat", self.session.execute("SELECT VERSION()").rows[0][0])
        self.assertEqual(self.session.execute("DROP DATABASE IF EXISTS absent").affected_rows, 0)
        self.session.execute("CREATE DATABASE empty_db")
        self.assertEqual(self.session.execute("DROP DATABASE empty_db").affected_rows, 1)

    def test_identifier_names_are_capped_by_utf8_bytes(self) -> None:
        boundary_name = "é" * 128
        self.session.execute(f"CREATE DATABASE `{boundary_name}`")
        with self.assertRaises(DorisError) as raised:
            self.session.execute(f"CREATE DATABASE `{boundary_name}x`")
        self.assertEqual(raised.exception.code, 1059)

    def test_show_database_like_filter(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("CREATE DATABASE archive")
        result = self.session.execute("SHOW DATABASES LIKE 'ana%'")
        self.assertEqual(result.rows, [("analytics",)])

    def test_unique_key_insert_does_not_replace_rows_for_secondary_constraint_conflict(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE settings (id INT NOT NULL, email VARCHAR(40) NOT NULL) "
            "UNIQUE KEY(id)")
        self.session.execute(
            "ALTER TABLE settings ADD CONSTRAINT uq_email UNIQUE(email)")
        self.session.execute(
            "INSERT INTO settings VALUES (1, 'first@example.test'), "
            "(2, 'second@example.test')")

        with self.assertRaises(DorisError) as conflict:
            self.session.execute(
                "INSERT INTO settings VALUES (1, 'second@example.test')")
        self.assertEqual(conflict.exception.code, 1062)
        self.assertEqual(self.session.execute(
            "SELECT id, email FROM settings ORDER BY id").rows,
            [(1, "first@example.test"), (2, "second@example.test")])

        self.session.execute("INSERT INTO settings VALUES (1, 'updated@example.test')")
        self.assertEqual(self.session.execute(
            "SELECT id, email FROM settings ORDER BY id").rows,
            [(1, "updated@example.test"), (2, "second@example.test")])

    def test_duplicate_key_table_keeps_duplicate_rows_after_multirow_insert(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE events (event_id BIGINT, category VARCHAR(32)) "
            "DUPLICATE KEY(event_id) DISTRIBUTED BY HASH(event_id) BUCKETS 2")
        inserted = self.session.execute(
            "INSERT INTO events VALUES (7, 'gamma'), (7, 'alpha')")
        result = self.session.execute(
            "SELECT event_id, category FROM events ORDER BY category")

        self.assertEqual(inserted.affected_rows, 2)
        self.assertEqual(result.rows, [(7, "alpha"), (7, "gamma")])

    def test_nested_cte_name_collision_resolves_to_the_cte(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute("CREATE TABLE x (id INT) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO x VALUES (1)")

        result = self.session.execute(
            "SELECT d.id FROM (WITH x AS (SELECT 2 AS id) "
            "SELECT id FROM x) d")

        self.assertEqual(result.rows, [(2,)])
        with self.assertRaises(DorisError):
            self.session.execute("WITH x AS (SELECT id FROM x) SELECT id FROM x")

    def test_unique_key_insert_replaces_entire_row(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE items (id INT NOT NULL, label VARCHAR(20), rank INT DEFAULT 7) "
            "UNIQUE KEY(id)")
        self.session.execute("INSERT INTO items VALUES (1, 'first', 3)")
        self.session.execute("INSERT INTO items (id, label) VALUES (1, 'second')")

        self.assertEqual(
            self.session.execute("SELECT id, label, rank FROM items").rows,
            [(1, "second", 7)])

    def test_auto_increment_generates_ids_tracks_explicit_ids_and_last_insert_id(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE generated (id BIGINT NOT NULL AUTO_INCREMENT, value INT) "
            "DUPLICATE KEY(id)")

        first = self.session.execute("INSERT INTO generated (value) VALUES (10)")
        explicit = self.session.execute(
            "INSERT INTO generated (id, value) VALUES (40, 20)")
        following = self.session.execute("INSERT INTO generated (value) VALUES (30)")

        self.assertEqual(first.last_insert_id, 1)
        self.assertEqual(explicit.last_insert_id, 40)
        self.assertEqual(following.last_insert_id, 41)
        bulk = self.session.execute(
            "INSERT INTO generated (value) VALUES (50), (60)")
        self.assertEqual(bulk.last_insert_id, 42)
        null_value = self.session.execute(
            "INSERT INTO generated (id, value) VALUES (NULL, 70)")
        self.assertEqual(null_value.last_insert_id, 44)
        zero_value = self.session.execute(
            "INSERT INTO generated (id, value) VALUES (0, 80)")
        self.assertEqual(zero_value.last_insert_id, 45)
        self.assertEqual(self.session.execute("SELECT LAST_INSERT_ID()").rows, [(45,)])
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM generated ORDER BY id").rows,
            [(1, 10), (40, 20), (41, 30), (42, 50), (43, 60),
             (44, 70), (45, 80)])

    def test_auto_increment_survives_reopen_and_rollback_is_atomic(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqliteany_doris_auto_") as tmp:
            path = Path(tmp) / "doris.db"
            first = DorisSession(sqlite3.connect(path, isolation_level=None))
            first.execute("CREATE DATABASE analytics")
            first.execute("USE analytics")
            first.execute(
                "CREATE TABLE generated (id BIGINT NOT NULL AUTO_INCREMENT, value INT) "
                "DUPLICATE KEY(id)")
            self.assertEqual(first.execute(
                "INSERT INTO generated (value) VALUES (1)").last_insert_id, 1)
            first.execute("SET AUTOCOMMIT=0")
            self.assertEqual(first.execute(
                "INSERT INTO generated (value) VALUES (2)").last_insert_id, 2)
            first.execute("ROLLBACK")
            first.close()

            reopened = DorisSession(sqlite3.connect(path, isolation_level=None))
            try:
                reopened.execute("USE analytics")
                result = reopened.execute(
                    "INSERT INTO generated (value) VALUES (3)")
                self.assertEqual(result.last_insert_id, 2)
                self.assertEqual(reopened.execute(
                    "SELECT id, value FROM generated ORDER BY id").rows,
                    [(1, 1), (2, 3)])
                record = reopened.catalog.table("analytics", "generated")
                self.assertIsNotNone(record)
                assert record is not None
                self.assertTrue(record["columns"][0]["auto_increment"])
            finally:
                reopened.close()

    def test_auto_increment_insert_select_generates_ids(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE source (value INT) DUPLICATE KEY(value)")
        self.session.execute(
            "CREATE TABLE generated (id BIGINT NOT NULL AUTO_INCREMENT, value INT) "
            "DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO source VALUES (20), (10)")

        inserted = self.session.execute(
            "INSERT INTO generated (value) SELECT value FROM source ORDER BY value")

        self.assertEqual(inserted.affected_rows, 2)
        self.assertEqual(inserted.last_insert_id, 1)
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM generated ORDER BY id").rows,
            [(1, 10), (2, 20)])

    def test_auto_increment_allocations_are_unique_across_connections(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqliteany_doris_auto_race_") as tmp:
            path = str(Path(tmp) / "doris.db")
            setup = DorisSession(sqlite3.connect(path, isolation_level=None))
            setup.execute("CREATE DATABASE analytics")
            setup.execute("USE analytics")
            setup.execute(
                "CREATE TABLE generated (id BIGINT AUTO_INCREMENT, value INT) "
                "DUPLICATE KEY(id)")
            setup.close()
            barrier = threading.Barrier(2)
            generated_ids: list[int] = []
            errors: list[BaseException] = []
            lock = threading.Lock()

            def insert(value: int) -> None:
                session = DorisSession(sqlite3.connect(path, isolation_level=None, timeout=5))
                try:
                    session.execute("USE analytics")
                    session.execute("SET AUTOCOMMIT=0")
                    barrier.wait(timeout=3)
                    generated_id = session.execute(
                        f"INSERT INTO generated (value) VALUES ({value})").last_insert_id
                    session.commit()
                    with lock:
                        generated_ids.append(generated_id)
                except BaseException as exc:  # noqa: BLE001 - report worker failures
                    with lock:
                        errors.append(exc)
                finally:
                    session.close()

            workers = [threading.Thread(target=insert, args=(value,))
                       for value in (1, 2)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=10)

            self.assertEqual([worker.is_alive() for worker in workers], [False, False])
            self.assertEqual(errors, [])
            self.assertEqual(sorted(generated_ids), [1, 2])

    def test_auto_increment_explicit_values_advance_in_multirow_order(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE generated (id BIGINT NOT NULL AUTO_INCREMENT, value INT) "
            "DUPLICATE KEY(id)")

        inserted = self.session.execute(
            "INSERT INTO generated (id, value) VALUES "
            "(NULL, 1), (100, 2), (NULL, 3)")

        self.assertEqual(inserted.last_insert_id, 1)
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM generated ORDER BY value").rows,
            [(1, 1), (100, 2), (101, 3)])

    def test_auto_increment_rejects_hidden_rowid_in_insert_column_list(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE generated (id BIGINT AUTO_INCREMENT, value INT) "
            "DUPLICATE KEY(id)")

        with self.assertRaises(DorisError) as raised:
            self.session.execute(
                "INSERT INTO generated (rowid, value) VALUES (100, 1)")

        self.assertEqual(raised.exception.code, 1235)
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM generated").rows, [])

    def test_duplicate_auto_increment_table_keeps_duplicate_key_rows(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE generated (id BIGINT NOT NULL AUTO_INCREMENT, value INT) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO generated (id, value) VALUES (7, 1), (7, 2)")

        self.assertEqual(self.session.execute(
            "SELECT id, value FROM generated ORDER BY value").rows,
            [(7, 1), (7, 2)])
        self.assertEqual(self.session.execute(
            "INSERT INTO generated (value) VALUES (3)").last_insert_id, 8)

    def test_autocommit_auto_increment_allocations_are_unique_across_connections(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqliteany_doris_auto_race_") as tmp:
            path = str(Path(tmp) / "doris.db")
            setup = DorisSession(sqlite3.connect(path, isolation_level=None))
            setup.execute("CREATE DATABASE analytics")
            setup.execute("USE analytics")
            setup.execute(
                "CREATE TABLE generated (id BIGINT AUTO_INCREMENT, value INT) "
                "DUPLICATE KEY(id)")
            setup.close()
            barrier = threading.Barrier(2)
            generated_ids: list[int] = []
            errors: list[BaseException] = []
            lock = threading.Lock()

            def insert(value: int) -> None:
                session = DorisSession(sqlite3.connect(path, isolation_level=None, timeout=5))
                try:
                    session.execute("USE analytics")
                    barrier.wait(timeout=3)
                    generated_id = session.execute(
                        f"INSERT INTO generated (value) VALUES ({value})").last_insert_id
                    with lock:
                        generated_ids.append(generated_id)
                except BaseException as exc:  # noqa: BLE001 - report worker failures
                    with lock:
                        errors.append(exc)
                finally:
                    session.close()

            workers = [threading.Thread(target=insert, args=(value,))
                       for value in (1, 2)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=10)

            self.assertEqual([worker.is_alive() for worker in workers], [False, False])
            self.assertEqual(errors, [])
            self.assertEqual(sorted(generated_ids), [1, 2])

    def test_multirow_zero_ids_generate_distinct_unique_ids(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE generated (id BIGINT NOT NULL AUTO_INCREMENT, value INT) "
            "UNIQUE KEY(id)")

        inserted = self.session.execute(
            "INSERT INTO generated (id, value) VALUES (0, 10), (0, 20)")

        self.assertEqual(inserted.affected_rows, 2)
        self.assertEqual(inserted.last_insert_id, 1)
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM generated ORDER BY id").rows,
            [(1, 10), (2, 20)])

    def test_insert_select_zero_ids_generate_distinct_unique_ids(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute("CREATE TABLE source (id INT, value INT) DUPLICATE KEY(id)")
        self.session.execute(
            "CREATE TABLE generated (id BIGINT NOT NULL AUTO_INCREMENT, value INT) "
            "UNIQUE KEY(id)")
        self.session.execute("INSERT INTO source VALUES (0, 10), (0, 20)")

        inserted = self.session.execute(
            "INSERT INTO generated (id, value) "
            "SELECT id, value FROM source ORDER BY value")

        self.assertEqual(inserted.affected_rows, 2)
        self.assertEqual(inserted.last_insert_id, 1)
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM generated ORDER BY id").rows,
            [(1, 10), (2, 20)])

    def test_unique_auto_increment_keeps_unique_key_replacement_semantics(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE generated (id BIGINT NOT NULL AUTO_INCREMENT, value INT) "
            "UNIQUE KEY(id)")
        self.session.execute("INSERT INTO generated (id, value) VALUES (5, 1)")
        self.session.execute("INSERT INTO generated (id, value) VALUES (5, 2)")

        self.assertEqual(self.session.execute(
            "SELECT id, value FROM generated").rows, [(5, 2)])
        self.assertEqual(self.session.execute(
            "INSERT INTO generated (value) VALUES (3)").last_insert_id, 6)

    def test_unique_key_persists_after_file_backed_session_reopens(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqliteany_doris_unique_") as tmp:
            path = Path(tmp) / "doris.db"
            first = DorisSession(sqlite3.connect(path, isolation_level=None))
            try:
                first.execute("CREATE DATABASE analytics")
                first.execute("USE analytics")
                first.execute(
                    "CREATE TABLE settings (id BIGINT NOT NULL, value VARCHAR(20)) "
                    "UNIQUE KEY(id)")
                first.execute("INSERT INTO settings VALUES (1, 'old')")
                first.execute("INSERT INTO settings VALUES (1, 'new')")
            finally:
                first.close()

            reopened = DorisSession(sqlite3.connect(path, isolation_level=None))
            try:
                record = reopened.table_record("analytics", "settings")
                self.assertIsNotNone(record)
                assert record is not None
                self.assertEqual(record["key_model"], "UNIQUE")
                reopened.execute("USE analytics")
                self.assertEqual(
                    reopened.execute("SELECT id, value FROM settings").rows,
                    [(1, "new")])
            finally:
                reopened.close()

    def test_concurrent_rewritten_inserts_keep_one_complete_unique_key_row(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqliteany_doris_unique_") as tmp:
            path = str(Path(tmp) / "doris.db")
            setup_conn = sqlite3.connect(path, isolation_level=None, timeout=30.0)
            try:
                setup_conn.execute("PRAGMA journal_mode=WAL")
                setup_conn.execute("PRAGMA busy_timeout=5000")
                setup = DorisSession(setup_conn)
                setup.execute("CREATE DATABASE analytics")
                setup.execute("USE analytics")
                setup.execute(
                    "CREATE TABLE settings (id BIGINT NOT NULL, value VARCHAR(20), "
                    "revision INT) UNIQUE KEY(id)")
            finally:
                setup_conn.close()

            rewritten_insert_submitted = threading.Barrier(2)
            observation_lock = threading.Lock()
            rewritten_insert_statements: list[str] = []
            synchronization_errors: list[BaseException] = []
            errors: list[BaseException] = []
            submitted_rows = [(1, "first", 10), (1, "second", 20)]

            def writer(row: tuple[int, str, int]) -> None:
                conn = sqlite3.connect(path, isolation_level=None, timeout=30.0)
                try:
                    conn.execute("PRAGMA busy_timeout=5000")

                    def trace(statement: str) -> None:
                        normalized = statement.lstrip().upper()
                        if (normalized.startswith("INSERT INTO")
                                and " ON CONFLICT (" in normalized):
                            with observation_lock:
                                rewritten_insert_statements.append(statement)
                            try:
                                rewritten_insert_submitted.wait(timeout=5)
                            except BaseException as exc:
                                with observation_lock:
                                    synchronization_errors.append(exc)
                                raise

                    conn.set_trace_callback(trace)
                    session = DorisSession(conn)
                    session.execute("USE analytics")
                    session.execute(
                        "INSERT INTO settings VALUES "
                        f"({row[0]}, '{row[1]}', {row[2]})")
                except BaseException as exc:  # noqa: BLE001 - assert in test thread
                    rewritten_insert_submitted.abort()
                    with observation_lock:
                        errors.append(exc)
                finally:
                    conn.set_trace_callback(None)
                    conn.close()

            workers = [threading.Thread(target=writer, args=(row,))
                       for row in submitted_rows]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=10)

            with observation_lock:
                observed_rewrites = list(rewritten_insert_statements)
                observed_synchronization_errors = list(synchronization_errors)
                observed_errors = list(errors)
            self.assertEqual([worker.is_alive() for worker in workers], [False, False])
            self.assertEqual(len(observed_rewrites), 2)
            self.assertEqual(observed_synchronization_errors, [])
            self.assertEqual(observed_errors, [])
            check = DorisSession(sqlite3.connect(path, isolation_level=None))
            try:
                check.execute("USE analytics")
                rows = check.execute(
                    "SELECT id, value, revision FROM settings").rows
                self.assertEqual(len(rows), 1)
                self.assertIn(rows[0], submitted_rows)
            finally:
                check.close()

    def test_sqlite_conflict_insert_forms_do_not_mutate_unique_key_rows(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE items (id INT NOT NULL, label VARCHAR(20)) UNIQUE KEY(id)")
        self.session.execute("INSERT INTO items VALUES (1, 'original')")

        for statement in (
                "INSERT OR IGNORE INTO items VALUES (1, 'ignored')",
                "INSERT OR REPLACE INTO items VALUES (1, 'replaced')",
                (
                    "INSERT INTO items VALUES (1, 'updated') "
                    "ON CONFLICT(id) DO UPDATE SET label = excluded.label"
                ),
                ):
            with self.subTest(statement=statement):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(statement)
                self.assertEqual(raised.exception.code, 1235)
                self.assertEqual(
                    self.session.execute("SELECT id, label FROM items").rows,
                    [(1, "original")])

    def test_unique_key_composite_and_multirow_insert_last_row_wins(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE items (tenant INT NOT NULL, name VARCHAR(20) NOT NULL, value INT) "
            "UNIQUE KEY(tenant, name)")
        self.session.execute(
            "INSERT INTO items VALUES (1, 'a', 1), (1, 'a', 2), (2, 'a', 3)")

        self.assertEqual(
            self.session.execute("SELECT tenant, name, value FROM items ORDER BY tenant").rows,
            [(1, "a", 2), (2, "a", 3)])

    def test_insert_into_select_replaces_unique_key_destination_row(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE source (id INT, label VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute(
            "CREATE TABLE destination (id INT NOT NULL, label VARCHAR(20)) UNIQUE KEY(id)")
        self.session.execute("INSERT INTO destination VALUES (1, 'old')")
        self.session.execute("INSERT INTO source VALUES (1, 'new'), (2, 'other')")

        self.session.execute(
            "INSERT INTO destination SELECT id, label FROM source")

        self.assertEqual(
            self.session.execute("SELECT id, label FROM destination ORDER BY id").rows,
            [(1, "new"), (2, "other")])

    def test_unique_key_cte_compound_insert_select_defaults_upserts(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE target (id INT NOT NULL, domain_id VARCHAR(20) NOT NULL) "
            "UNIQUE KEY(id)")
        self.session.execute("CREATE TABLE source (id INT) DUPLICATE KEY(id)")
        self.session.execute("CREATE TABLE other (id INT) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO target VALUES (2, 'stale')")
        self.session.execute("INSERT INTO source VALUES (4), (5)")
        self.session.execute("INSERT INTO other VALUES (2)")

        self.session.execute(
            "INSERT INTO target (id) WITH picked AS ("
            "SELECT id FROM source WHERE id > 3) "
            "SELECT id FROM picked UNION ALL SELECT id FROM other ORDER BY id LIMIT 2")

        self.assertEqual(
            self.session.execute("SELECT id, domain_id FROM target ORDER BY id").rows,
            [(2, ""), (4, "")])

    def test_same_table_name_is_isolated_across_logical_databases(self) -> None:
        for database, value in (("current", "one"), ("archive", "two")):
            self.session.execute(f"CREATE DATABASE {database}")
            self.session.execute(f"USE {database}")
            self.session.execute(
                "CREATE TABLE events (event_id INT, label VARCHAR(20)) "
                "DUPLICATE KEY(event_id)")
            self.session.execute(f"INSERT INTO events VALUES (1, '{value}')")

        self.session.execute("USE current")
        current = self.session.execute("SELECT label FROM events")
        self.session.execute("USE archive")
        archive = self.session.execute("SELECT label FROM events")
        self.assertEqual(current.rows, [("one",)])
        self.assertEqual(archive.rows, [("two",)])

    def test_join_aggregates_having_order_limit_and_qualified_tables(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE sales (event_id INT, category VARCHAR(20), amount DOUBLE) "
            "DUPLICATE KEY(event_id)")
        self.session.execute(
            "CREATE TABLE groups (category VARCHAR(20), label VARCHAR(20)) "
            "DUPLICATE KEY(category)")
        self.session.execute(
            "INSERT INTO sales VALUES (1, 'a', 2.0), (1, 'a', 3.0), (2, 'b', 1.0)")
        self.session.execute("INSERT INTO groups VALUES ('a', 'alpha'), ('b', 'beta')")

        result = self.session.execute(
            "SELECT g.label, COUNT(DISTINCT s.event_id) AS ids, SUM(s.amount) AS total "
            "FROM analytics.sales s JOIN analytics.groups g "
            "ON s.category = g.category WHERE s.amount > 0 "
            "GROUP BY g.label HAVING SUM(s.amount) >= 2 "
            "ORDER BY total DESC LIMIT 1")

        self.assertEqual(result.columns, ["label", "ids", "total"])
        self.assertEqual(result.rows, [("alpha", 1, 5.0)])

    def test_insert_returning_is_rejected_before_mutation(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE events (event_id INT) DUPLICATE KEY(event_id)")
        with self.assertRaises(DorisError) as raised:
            self.session.execute("INSERT INTO events VALUES (1) RETURNING event_id")
        self.assertEqual(raised.exception.code, 1235)
        self.assertEqual(self.session.execute("SELECT * FROM events").rows, [])

    def test_derived_scalar_and_correlated_subqueries_use_logical_tables(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE groups (id INT, label VARCHAR(20), active INT) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "CREATE TABLE events (id INT, group_id INT, score INT) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO groups VALUES (1, 'one', 1), (2, 'two', 0), (3, 'three', 1)")
        self.session.execute(
            "INSERT INTO events VALUES (10, 1, 8), (11, 1, 4), (12, 3, 9)")

        result = self.session.execute(
            "SELECT d.id, d.label, "
            "(SELECT COUNT(*) FROM analytics.events AS counted "
            "WHERE counted.group_id = d.id AND counted.score >= 8) AS high_scores "
            "FROM (SELECT id, label FROM analytics.groups WHERE active = 1) AS d "
            "WHERE EXISTS (SELECT 1 FROM analytics.events AS matched "
            "WHERE matched.group_id = d.id AND matched.score >= 8) "
            "AND NOT EXISTS (SELECT 1 FROM analytics.events AS absent "
            "WHERE absent.group_id = d.id AND absent.score < 0) "
            "ORDER BY d.id")

        self.assertEqual(result.rows, [(1, "one", 1), (3, "three", 1)])

    def test_single_and_multiple_ctes_resolve_names_before_catalog_tables(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE source (id INT, label VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute(
            "CREATE TABLE records (id INT, label VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute("CREATE TABLE later_rows (id INT) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO source VALUES (1, 'base'), (2, 'next')")
        self.session.execute("INSERT INTO records VALUES (9, 'catalog')")
        self.session.execute("INSERT INTO later_rows VALUES (9)")

        result = self.session.execute(
            "WITH records AS (SELECT id, label FROM analytics.source), "
            "selected AS (SELECT id, label FROM records WHERE id = 2) "
            "SELECT id, label FROM selected")
        forward_reference = self.session.execute(
            "WITH first_rows AS (SELECT id FROM later_rows), "
            "later_rows AS (SELECT id FROM source WHERE id = 1) "
            "SELECT id FROM first_rows")

        self.assertEqual(result.rows, [(2, "next")])
        self.assertEqual(forward_reference.rows, [(1,)])

    def test_nested_ctes_derived_queries_and_correlated_sources(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE events (id INT, group_id INT, label VARCHAR(20)) "
            "DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO events VALUES (1, 7, 'one'), (2, 7, 'two')")

        nested = self.session.execute(
            "SELECT d.id FROM (WITH local_rows AS ("
            "SELECT id FROM analytics.events WHERE group_id = 7) "
            "SELECT id FROM local_rows) AS d ORDER BY d.id")
        correlated = self.session.execute(
            "SELECT outer_row.id, (WITH local_row AS ("
            "SELECT label FROM analytics.events e WHERE e.id = outer_row.id) "
            "SELECT label FROM local_row) AS label "
            "FROM analytics.events AS outer_row WHERE outer_row.id = 1")

        self.assertEqual(nested.rows, [(1,), (2,)])
        self.assertEqual(correlated.rows, [(1, "one")])

    def test_nested_cte_scope_shadows_outer_cte_only_inside_nested_query(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute("CREATE TABLE source (id INT) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO source VALUES (1)")

        result = self.session.execute(
            "WITH rows AS (SELECT id FROM source) "
            "SELECT outer_rows.id, (WITH rows AS (SELECT 9 AS id) "
            "SELECT id FROM rows) AS shadowed FROM rows AS outer_rows")

        self.assertEqual(result.rows, [(1, 9)])

    def test_cte_rows_obey_result_limits(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE values_table (id INT, value VARCHAR(5)) "
            "DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO values_table VALUES (1, '12345'), (2, '67890')")
        limited_rows = self.session.execute(
            "WITH values_cte AS (SELECT id FROM values_table) "
            "SELECT id FROM values_cte ORDER BY id", max_rows=1)
        limited_bytes = self.session.execute(
            "WITH values_cte AS (SELECT value FROM values_table) "
            "SELECT value FROM values_cte ORDER BY value", max_bytes=14)

        self.assertEqual(limited_rows.rows, [(1,)])
        self.assertTrue(limited_rows.truncated)
        self.assertEqual(limited_bytes.rows, [("12345",)])
        self.assertTrue(limited_bytes.truncated)

    def test_malformed_ctes_are_rejected_without_mutation(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
        statements = (
            "WITH missing_as (SELECT 1) SELECT * FROM missing_as",
            "WITH bad AS SELECT 1 SELECT * FROM bad",
            ("WITH repeated AS (SELECT 1), repeated AS (SELECT 2) "
             "SELECT * FROM repeated"),
            "WITH RECURSIVE missing_as (SELECT 1) SELECT * FROM missing_as",
            "WITH RECURSIVE bad AS SELECT 1 SELECT * FROM bad",
            ("WITH RECURSIVE repeated AS (SELECT 1), repeated AS (SELECT 2) "
             "SELECT * FROM repeated"),
            "WITH RECURSIVE empty_cte AS () SELECT * FROM empty_cte",
            "WITH RECURSIVE",
        )
        for statement in statements:
            with self.subTest(statement=statement):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(statement)
                self.assertEqual(raised.exception.code, 1064)
        self.assertEqual(self.session.execute("SELECT id FROM events").rows, [])

    def test_recursive_cte_series_nesting_qualify_and_unique_insert(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE seq (id INT NOT NULL, label VARCHAR(16)) "
            "UNIQUE KEY(id)")
        self.session.execute("INSERT INTO seq VALUES (1, 'seed')")

        series = self.session.execute(
            "WITH RECURSIVE s(n) AS ("
            "SELECT 1 UNION ALL SELECT n + 1 FROM s WHERE n < 5) "
            "SELECT n FROM s ORDER BY n")
        self.assertEqual(series.rows, [(1,), (2,), (3,), (4,), (5,)])

        nested = self.session.execute(
            "SELECT n FROM ("
            "WITH RECURSIVE s(n) AS ("
            "SELECT 1 UNION ALL SELECT n + 1 FROM s WHERE n < 4) "
            "SELECT n FROM s"
            ") AS sub ORDER BY n DESC")
        self.assertEqual(nested.rows, [(4,), (3,), (2,), (1,)])

        qualified = self.session.execute(
            "WITH RECURSIVE s(n) AS ("
            "SELECT 1 UNION ALL SELECT n + 1 FROM s WHERE n < 6) "
            "SELECT n FROM s "
            "QUALIFY ROW_NUMBER() OVER (ORDER BY n DESC) <= 2 "
            "ORDER BY n")
        self.assertEqual(qualified.rows, [(5,), (6,)])

        # CTE name shadows real table `seq`; `analytics.seq` still reads the base table.
        shadow = self.session.execute(
            "WITH RECURSIVE seq(n) AS ("
            "SELECT id FROM analytics.seq UNION ALL SELECT n + 1 FROM seq WHERE n < 3) "
            "SELECT n FROM seq ORDER BY n")
        self.assertEqual(shadow.rows, [(1,), (2,), (3,)])

        # INSERT INTO unique_tbl WITH RECURSIVE ... must upsert via ON CONFLICT.
        self.session.execute(
            "INSERT INTO seq WITH RECURSIVE gen(id, label) AS ("
            "SELECT 1, 'updated' UNION ALL "
            "SELECT id + 1, 'row' FROM gen WHERE id < 3) "
            "SELECT id, label FROM gen")
        self.assertEqual(
            self.session.execute("SELECT id, label FROM seq ORDER BY id").rows,
            [(1, "updated"), (2, "row"), (3, "row")])

    def test_recursive_cte_base_table_rewriting_in_anchor_and_recursive_members(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE roots (id INT NOT NULL) DUPLICATE KEY(id)")
        self.session.execute(
            "CREATE TABLE edges (src INT NOT NULL, dst INT NOT NULL) DUPLICATE KEY(src)")
        self.session.execute("INSERT INTO roots VALUES (1)")
        self.session.execute("INSERT INTO edges VALUES (1, 2), (2, 3), (3, 4)")

        result = self.session.execute(
            "WITH RECURSIVE walk(id) AS ("
            "SELECT id FROM roots "
            "UNION DISTINCT "
            "SELECT e.dst FROM walk w JOIN edges e ON e.src = w.id) "
            "SELECT id FROM walk ORDER BY id")
        self.assertEqual(result.rows, [(1,), (2,), (3,), (4,)])

    def test_recursive_cte_infinite_loop_aborts_with_timeout_without_corruption(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute("CREATE TABLE events (id INT NOT NULL) UNIQUE KEY(id)")
        self.session.execute("INSERT INTO events VALUES (42)")

        with self.assertRaises(DorisError) as raised:
            self.session.execute(
                "WITH RECURSIVE inf(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM inf) "
                "SELECT n FROM inf",
                timeout=0.2)
        self.assertEqual(raised.exception.code, 3024)

        with self.assertRaises(DorisError) as write_raised:
            self.session.execute(
                "INSERT OVERWRITE events "
                "WITH RECURSIVE inf(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM inf) "
                "SELECT n FROM inf",
                timeout=0.2)
        self.assertEqual(write_raised.exception.code, 3024)
        self.assertEqual(self.session.execute("SELECT id FROM events").rows, [(42,)])

        with self.assertRaises(DorisError) as ctas_raised:
            self.session.execute(
                "CREATE TABLE bad_ctas UNIQUE KEY(n) AS "
                "WITH RECURSIVE inf(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM inf) "
                "SELECT n FROM inf",
                timeout=0.2)
        self.assertEqual(ctas_raised.exception.code, 3024)
        self.assertIsNone(self.session.catalog.table("analytics", "bad_ctas"))

    def test_row_number_order_partition_case_nulls_cte_and_parameters(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE scores (id INT, team VARCHAR(8), score INT) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO scores VALUES "
            "(1, 'a', 20), (2, 'a', NULL), (3, 'a', 10), "
            "(4, 'b', NULL), (5, 'b', 5)")

        ordered = self.session.execute(
            "SELECT id, ROW_NUMBER() OVER (ORDER BY score, id) AS position "
            "FROM scores ORDER BY position")
        partitioned = self.session.execute(
            "SELECT id, ROW_NUMBER() OVER (PARTITION BY team ORDER BY "
            "CASE WHEN score IS NULL THEN 1 ELSE 0 END, score, id) AS position "
            "FROM scores WHERE team = ? ORDER BY position",
            parameters=("a",))
        nulls_last = self.session.execute(
            "SELECT id, ROW_NUMBER() OVER (ORDER BY score NULLS LAST, id) "
            "AS position FROM scores WHERE team = 'a' ORDER BY position")
        cte = self.session.execute(
            "WITH ranked AS (SELECT id, team, ROW_NUMBER() OVER "
            "(PARTITION BY team ORDER BY score, id) AS position FROM scores) "
            "SELECT id, position FROM ranked WHERE team = 'b' ORDER BY position")

        self.assertEqual(ordered.rows, [(2, 1), (4, 2), (5, 3), (3, 4), (1, 5)])
        self.assertEqual(partitioned.rows, [(3, 1), (1, 2), (2, 3)])
        self.assertEqual(nulls_last.rows, [(3, 1), (1, 2), (2, 3)])
        self.assertEqual(cte.rows, [(4, 1), (5, 2)])

    def test_row_number_rejects_unsupported_frames_and_functions(self) -> None:
        for statement in (
                ("SELECT ROW_NUMBER() OVER (ORDER BY 1 ROWS BETWEEN 1 PRECEDING "
                 "AND CURRENT ROW)"),
                ("SELECT DENSE_RANK() OVER (ORDER BY 1 RANGE BETWEEN UNBOUNDED "
                 "PRECEDING AND CURRENT ROW)"),
                ("SELECT FIRST_VALUE(1) OVER (ORDER BY 1 GROUPS BETWEEN 1 "
                 "PRECEDING AND CURRENT ROW)"),
                "SELECT RANK() OVER (ORDER BY 1)",
                "SELECT LAG(1) OVER (ORDER BY 1)",
                "SELECT LEAD(1) OVER (ORDER BY 1)",
                "SELECT SUM(1) OVER (ORDER BY 1)",
                "SELECT ROW_NUMBER() OVER ()",
                "SELECT DENSE_RANK() OVER ()",
                "SELECT DENSE_RANK(1) OVER (ORDER BY 1)",
                "SELECT FIRST_VALUE() OVER (ORDER BY 1)",
                "SELECT FIRST_VALUE(1, 2) OVER (ORDER BY 1)",
                "SELECT FIRST_VALUE(1)"):
            with self.subTest(statement=statement), self.assertRaises(DorisError) as raised:
                self.session.execute(statement)
            self.assertEqual(raised.exception.code, 1235)

    def test_dense_rank_and_first_value_window_functions(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE scores (id INT, team VARCHAR(8), score INT, label VARCHAR(16)) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO scores VALUES "
            "(1, 'a', 20, 'hi'), (2, 'a', 20, NULL), (3, 'a', 10, 'lo'), "
            "(4, 'b', NULL, 'only'), (5, 'b', 5, 'top')")

        dense = self.session.execute(
            "SELECT id, DENSE_RANK() OVER (PARTITION BY team ORDER BY score DESC) AS dr "
            "FROM scores ORDER BY team, dr, id")
        self.assertEqual(dense.rows, [(1, 1), (2, 1), (3, 2), (5, 1), (4, 2)])

        first_val = self.session.execute(
            "SELECT s.id, "
            "FIRST_VALUE(s.`label`) OVER (PARTITION BY s.team ORDER BY "
            "CASE WHEN s.`label` IS NULL THEN 1 ELSE 0 END, s.score, s.id) AS picked, "
            "FIRST_VALUE(COALESCE(s.`label`, 'fallback')) OVER (PARTITION BY s.team "
            "ORDER BY s.score NULLS LAST, s.id) AS fallback_label "
            "FROM scores s ORDER BY s.id")
        self.assertEqual(first_val.rows, [
            (1, "lo", "lo"),
            (2, "lo", "lo"),
            (3, "lo", "lo"),
            (4, "only", "top"),
            (5, "only", "top"),
        ])

    def test_qualify_rewrite_filters_after_window_without_leaking_helper_column(self) -> None:
        self.session.execute("CREATE DATABASE ontology_dw")
        self.session.execute("USE ontology_dw")
        self.session.execute(
            "CREATE TABLE im (entity_id VARCHAR(16), source_pk INT, source_type VARCHAR(16)) "
            "DUPLICATE KEY(entity_id)")
        self.session.execute(
            "CREATE TABLE p (source_pk INT, source_type VARCHAR(16), "
            "customer_name VARCHAR(32), phone VARCHAR(32), city VARCHAR(32)) "
            "DUPLICATE KEY(source_pk)")
        self.session.execute(
            "CREATE TABLE m (pk_a INT, src_a VARCHAR(16), pk_b INT, src_b VARCHAR(16), "
            "confidence DOUBLE) DUPLICATE KEY(pk_a)")
        self.session.execute(
            "INSERT INTO im VALUES "
            "('e1', 1, 'b2b_customer'), ('e1', 2, 'dtc_customer'), ('e2', 3, 'pos_customer')")
        self.session.execute(
            "INSERT INTO p VALUES "
            "(1, 'b2b_customer', 'B2B Name', '111-1111', 'Shanghai'), "
            "(2, 'dtc_customer', NULL, '222-2222', NULL), "
            "(3, 'pos_customer', 'POS Name', NULL, 'Beijing')")
        self.session.execute(
            "INSERT INTO m VALUES (1, 'b2b_customer', 2, 'dtc_customer', 0.9)")

        # Mirror mg_a3c48d43_customer_object.sql pattern inside CTAS with UNIQUE KEY.
        self.session.execute(
            "CREATE TABLE customer_obj UNIQUE KEY(entity_id) AS "
            "WITH entity_scores AS ("
            "  SELECT im.entity_id, AVG(m.confidence) AS match_confidence "
            "  FROM im JOIN m ON ((m.pk_a = im.source_pk AND m.src_a = im.source_type) "
            "    OR (m.pk_b = im.source_pk AND m.src_b = im.source_type)) "
            "  GROUP BY im.entity_id"
            ") "
            "SELECT im.entity_id, "
            "FIRST_VALUE(p.`customer_name`) OVER (PARTITION BY im.entity_id ORDER BY "
            "CASE WHEN p.`customer_name` IS NULL THEN 1 ELSE 0 END, "
            "CASE p.source_type WHEN 'dtc_customer' THEN 0 WHEN 'pos_customer' THEN 1 "
            "WHEN 'b2b_customer' THEN 2 ELSE 999 END, CAST(p.source_pk AS VARCHAR)) "
            "AS `customer_name`, "
            "FIRST_VALUE(p.`phone`) OVER (PARTITION BY im.entity_id ORDER BY "
            "CASE WHEN p.`phone` IS NULL THEN 1 ELSE 0 END, "
            "CASE p.source_type WHEN 'dtc_customer' THEN 0 WHEN 'pos_customer' THEN 1 "
            "WHEN 'b2b_customer' THEN 2 ELSE 999 END, CAST(p.source_pk AS VARCHAR)) "
            "AS `phone`, "
            "FIRST_VALUE(p.`city`) OVER (PARTITION BY im.entity_id ORDER BY "
            "CASE WHEN p.`city` IS NULL THEN 1 ELSE 0 END, "
            "CASE p.source_type WHEN 'dtc_customer' THEN 0 WHEN 'pos_customer' THEN 1 "
            "WHEN 'b2b_customer' THEN 2 ELSE 999 END, CAST(p.source_pk AS VARCHAR)) "
            "AS `city`, "
            "COALESCE(es.match_confidence, 0) AS match_confidence, "
            "NOW() AS created_at, NOW() AS updated_at "
            "FROM im JOIN p ON p.source_pk = im.source_pk AND p.source_type = im.source_type "
            "LEFT JOIN entity_scores es ON es.entity_id = im.entity_id "
            "QUALIFY ROW_NUMBER() OVER (PARTITION BY im.entity_id ORDER BY im.entity_id) = 1")

        rows = self.session.execute(
            "SELECT entity_id, customer_name, phone, city, match_confidence "
            "FROM customer_obj ORDER BY entity_id")
        self.assertEqual(rows.columns, [
            "entity_id", "customer_name", "phone", "city", "match_confidence"])
        self.assertEqual(rows.rows, [
            ("e1", "B2B Name", "222-2222", "Shanghai", "0.9"),
            ("e2", "POS Name", None, "Beijing", "0"),
        ])
        meta = self.session.table_record("ontology_dw", "customer_obj")
        assert meta is not None
        self.assertEqual(meta["key_model"], "UNIQUE")
        self.assertEqual([c["name"] for c in meta["columns"]], [
            "entity_id", "customer_name", "phone", "city",
            "match_confidence", "created_at", "updated_at"])

    def test_qualify_with_order_limit_cte_parameters_distinct_and_star_rejection(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE items (grp VARCHAR(8), val INT, label VARCHAR(16)) "
            "DUPLICATE KEY(grp)")
        self.session.execute(
            "INSERT INTO items VALUES "
            "('a', 30, 'a3'), ('a', 10, 'a1'), ('a', 20, 'a2'), "
            "('b', 50, 'b5'), ('b', 40, 'b4')")

        param_res = self.session.execute(
            "SELECT grp, val, label FROM items WHERE grp IN (?, ?) "
            "QUALIFY ROW_NUMBER() OVER (PARTITION BY grp ORDER BY val) <= ? "
            "ORDER BY grp, val LIMIT ?",
            parameters=("a", "b", 2, 3))
        self.assertEqual(param_res.columns, ["grp", "val", "label"])
        self.assertEqual(param_res.rows, [("a", 10, "a1"), ("a", 20, "a2"), ("b", 40, "b4")])

        cte_res = self.session.execute(
            "WITH top_items AS ("
            "  SELECT grp, val FROM items "
            "  QUALIFY ROW_NUMBER() OVER (PARTITION BY grp ORDER BY val DESC) = 1"
            ") SELECT grp, val FROM top_items ORDER BY grp")
        self.assertEqual(cte_res.columns, ["grp", "val"])
        self.assertEqual(cte_res.rows, [("a", 30), ("b", 50)])

        distinct_res = self.session.execute(
            "SELECT DISTINCT grp FROM items "
            "QUALIFY ROW_NUMBER() OVER (PARTITION BY grp ORDER BY val) <= 2 "
            "ORDER BY grp")
        self.assertEqual(distinct_res.columns, ["grp"])
        self.assertEqual(distinct_res.rows, [("a",), ("b",)])

        union_res = self.session.execute(
            "SELECT grp, val FROM items WHERE grp = 'a' "
            "QUALIFY ROW_NUMBER() OVER (PARTITION BY grp ORDER BY val) = 1 "
            "UNION ALL "
            "SELECT grp, val FROM items WHERE grp = 'b' "
            "QUALIFY ROW_NUMBER() OVER (PARTITION BY grp ORDER BY val DESC) = 1 "
            "ORDER BY grp")
        self.assertEqual(union_res.columns, ["grp", "val"])
        self.assertEqual(union_res.rows, [("a", 10), ("b", 50)])

        self.session.execute(
            "CREATE TABLE out_items (grp VARCHAR(8), val INT) DUPLICATE KEY(grp)")
        self.session.execute(
            "INSERT OVERWRITE out_items "
            "SELECT grp, val FROM items "
            "QUALIFY ROW_NUMBER() OVER (PARTITION BY grp ORDER BY val) = 1")
        self.assertEqual(
            self.session.execute("SELECT grp, val FROM out_items ORDER BY grp").rows,
            [("a", 10), ("b", 40)])

        derived_res = self.session.execute(
            "SELECT grp, val FROM ("
            "  SELECT grp, val FROM items "
            "  QUALIFY ROW_NUMBER() OVER (PARTITION BY grp ORDER BY val DESC) = 1"
            ") AS sub ORDER BY grp")
        self.assertEqual(derived_res.columns, ["grp", "val"])
        self.assertEqual(derived_res.rows, [("a", 30), ("b", 50)])

        dup_res = self.session.execute(
            "SELECT grp, grp, val + 1 FROM items WHERE grp = 'a' "
            "QUALIFY ROW_NUMBER() OVER (PARTITION BY grp ORDER BY val) = 1")
        self.assertEqual(dup_res.columns, ["grp", "grp", "val + 1"])
        self.assertEqual(dup_res.rows, [("a", "a", 11)])

        # `<` / `<=` in projection must not swallow subsequent columns.
        cmp_res = self.session.execute(
            "SELECT items.val <= 10, grp FROM items "
            "QUALIFY ROW_NUMBER() OVER (PARTITION BY grp ORDER BY val) = 1 "
            "ORDER BY grp")
        self.assertEqual(cmp_res.columns, ["items.val <= 10", "grp"])
        self.assertEqual(cmp_res.rows, [(1, "a"), (0, "b")])

        # Trailing line comments inside QUALIFY predicate must not comment out wrapper paren.
        dash_comment = self.session.execute(
            "SELECT grp, val FROM items "
            "QUALIFY ROW_NUMBER() OVER (PARTITION BY grp ORDER BY val) = 1 -- pick min")
        self.assertEqual(sorted(dash_comment.rows), [("a", 10), ("b", 40)])
        hash_comment = self.session.execute(
            "SELECT grp, val FROM items "
            "QUALIFY ROW_NUMBER() OVER (PARTITION BY grp ORDER BY val) = 1 # pick min")
        self.assertEqual(sorted(hash_comment.rows), [("a", 10), ("b", 40)])

        # Quoted SQL keyword as implicit alias must still be recognized as an alias.
        quoted_alias = self.session.execute(
            "SELECT val `from`, grp FROM items "
            "QUALIFY ROW_NUMBER() OVER (PARTITION BY grp ORDER BY val) = 1 "
            "ORDER BY grp")
        self.assertEqual(quoted_alias.columns, ["from", "grp"])
        self.assertEqual(quoted_alias.rows, [(10, "a"), (40, "b")])

        # GREATEST DECIMAL(p, s) widening and >38 precision fallback.
        dec_widened = self.session.execute(
            "SELECT GREATEST(CAST(1 AS DECIMAL(10, 2)), CAST(2 AS DECIMAL(12, 4)))")
        self.assertEqual(dec_widened.column_types, ["DECIMAL(12, 4)"])
        dec_overflow = self.session.execute(
            "SELECT GREATEST(CAST(1 AS DECIMAL(36, 0)), CAST(2 AS DECIMAL(10, 4)))")
        self.assertEqual(dec_overflow.column_types, [None])
        dec_cross_shape = self.session.execute(
            "SELECT GREATEST(CAST(1 AS DECIMAL(10, 0)), CAST(2 AS DECIMAL(6, 4)))")
        self.assertEqual(dec_cross_shape.column_types, ["DECIMAL(14, 4)"])

        with self.assertRaises(DorisError) as star_err:
            self.session.execute(
                "SELECT * FROM items "
                "QUALIFY ROW_NUMBER() OVER (PARTITION BY grp ORDER BY val) = 1")
        self.assertEqual(star_err.exception.code, 1235)

    def test_set_operations_match_sqlite_duplicate_order_and_nested_cte_behavior(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE source (id BIGINT, label VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute(
            "CREATE TABLE other (id BIGINT, label VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO source VALUES (1, 'a'), (1, 'a'), (2, 'b'), (3, 'c')")
        self.session.execute(
            "INSERT INTO other VALUES (1, 'a'), (2, 'x'), (4, 'd')")

        union = self.session.execute(
            "SELECT id, label FROM analytics.source UNION "
            "SELECT id, label FROM analytics.other ORDER BY id, label")
        union_all = self.session.execute(
            "SELECT id, label FROM source UNION ALL SELECT id, label FROM other "
            "ORDER BY id, label LIMIT 4")
        union_distinct = self.session.execute(
            "SELECT id FROM source UNION DISTINCT SELECT id FROM other ORDER BY id")
        intersect = self.session.execute(
            "SELECT id FROM source INTERSECT SELECT id FROM other ORDER BY id")
        except_rows = self.session.execute(
            "SELECT id FROM source EXCEPT SELECT id FROM other ORDER BY id")
        nested_query = self.session.execute(
            "SELECT id FROM (SELECT id FROM analytics.source WHERE id < 3 "
            "UNION SELECT id FROM analytics.other WHERE id > 3) AS nested "
            "ORDER BY id")
        nested_cte = self.session.execute(
            "WITH combined AS (SELECT id FROM analytics.source WHERE id <= 2 "
            "UNION SELECT id FROM analytics.other WHERE id >= 2) "
            "SELECT id FROM combined ORDER BY id DESC LIMIT 2")
        independent_nested = self.session.execute(
            "SELECT (SELECT COUNT(*) FROM (SELECT id FROM source "
            "INTERSECT SELECT id FROM other)) AS common, "
            "(SELECT COUNT(*) FROM (SELECT id FROM source "
            "UNION SELECT id FROM other)) AS combined")

        self.assertEqual(union.columns, ["id", "label"])
        self.assertEqual(union.rows, [
            (1, "a"), (2, "b"), (2, "x"), (3, "c"), (4, "d")])
        self.assertEqual(union_all.rows, [
            (1, "a"), (1, "a"), (1, "a"), (2, "b")])
        self.assertEqual(union_distinct.rows, [(1,), (2,), (3,), (4,)])
        self.assertEqual(intersect.rows, [(1,), (2,)])
        self.assertEqual(except_rows.rows, [(3,)])
        self.assertEqual(nested_query.rows, [(1,), (2,), (4,)])
        self.assertEqual(nested_cte.rows, [(4,), (2,)])
        self.assertEqual(independent_nested.rows, [(2, 4)])

    def test_set_operations_reject_unsupported_and_invalid_forms(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute("CREATE TABLE source (id INT) DUPLICATE KEY(id)")
        self.session.execute("CREATE TABLE other (id INT) DUPLICATE KEY(id)")

        mismatched_columns = "SELECT id FROM source UNION SELECT id, id FROM other"
        with self.assertRaises(DorisError) as mismatch:
            self.session.execute(mismatched_columns)
        self.assertEqual(mismatch.exception.code, 1064)
        self.assertIn("result columns", mismatch.exception.message.lower())

        for statement in (
                "SELECT id FROM source INTERSECT ALL SELECT id FROM other",
                "SELECT id FROM source EXCEPT ALL SELECT id FROM other",
                ("SELECT id FROM source INTERSECT SELECT id FROM other "
                 "UNION SELECT id FROM source")):
            with self.subTest(statement=statement), self.assertRaises(DorisError) as raised:
                self.session.execute(statement)
            self.assertEqual(raised.exception.code, 1235)

        with self.assertRaises(DorisError) as grouping_sets:
            self.session.execute(
                "SELECT id FROM source GROUP BY GROUPING SETS ((id), ())")
        self.assertEqual(grouping_sets.exception.code, 1235)
        self.assertIn("GROUPING SETS", grouping_sets.exception.message)

    def test_unqualified_table_requires_selected_database(self) -> None:
        with self.assertRaises(DorisError) as raised:
            self.session.execute(
                "CREATE TABLE events (event_id INT) DUPLICATE KEY(event_id)")
        self.assertEqual(raised.exception.code, 1046)

    def test_use_unknown_database_returns_bad_database_error(self) -> None:
        with self.assertRaises(DorisError) as raised:
            self.session.execute("USE missing")
        self.assertEqual(raised.exception.code, 1049)

    def test_set_charset_statements_accept_safe_quoted_and_unquoted_names(self) -> None:
        statements = (
            "SET NAMES utf8mb4",
            "SET NAMES 'utf8'",
            'SET NAMES "utf8"',
            "SET NAMES utf8 COLLATE utf8_general_ci",
            "SET NAMES 'utf8' COLLATE 'utf8_general_ci'",
            'SET NAMES "utf8" COLLATE "utf8_general_ci"',
            "SET CHARACTER SET utf8",
            "SET CHARACTER SET 'utf8' COLLATE utf8_general_ci",
            "SET CHARACTER SET utf8 COLLATE 'utf8_general_ci'",
        )
        for statement in statements:
            with self.subTest(statement=statement):
                result = self.session.execute(statement)
                self.assertEqual(result.columns, [])
                self.assertEqual(result.rows, [])

    def test_set_charset_statements_reject_malformed_or_unsafe_names(self) -> None:
        statements = (
            ("SET NAMES", 1235),
            ("SET NAMES 'utf8", 1064),
            ("SET NAMES utf8 COLLATE", 1235),
            ("SET NAMES utf8 COLLATE 'utf8_general_ci' trailing", 1235),
            ("SET NAMES utf8; SELECT 1", 1064),
            ("SET NAMES utf8' OR 1=1 --", 1064),
            ("SET NAMES utf8 OR 1=1", 1235),
            ("SET NAMES utf8 COLLATE utf8_general_ci; DROP TABLE t", 1064),
            ("SET NAMES Ktf8", 1235),
            ("SET CHARACTER SET `utf8`; SELECT 1", 1064),
            ("SET CHARACTER SET utf8 COLLATE utf8_general_ci = 'x'", 1235),
        )
        for statement, code in statements:
            with self.subTest(statement=statement), self.assertRaises(DorisError) as raised:
                self.session.execute(statement)
            self.assertEqual(raised.exception.code, code)

    def test_autocommit_state_and_explicit_transaction_commands(self) -> None:
        self.assertTrue(self.session.autocommit)
        self.assertFalse(self.session.in_transaction)

        self.session.execute("SET SESSION AUTOCOMMIT = 0")
        self.assertFalse(self.session.autocommit)
        self.assertFalse(self.session.in_transaction)
        self.session.execute("BEGIN")
        self.assertTrue(self.session.in_transaction)
        self.session.execute("COMMIT")
        self.assertFalse(self.session.in_transaction)
        self.session.execute("START TRANSACTION")
        self.assertTrue(self.session.in_transaction)
        self.session.execute("ROLLBACK")
        self.assertFalse(self.session.in_transaction)
        self.session.execute("SET AUTOCOMMIT = 1")
        self.assertTrue(self.session.autocommit)

    def test_lazy_transaction_visibility_commit_rollback_and_set_one(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqliteany_doris_transactions_") as tmp:
            path = Path(tmp) / "doris.db"
            first = DorisSession(sqlite3.connect(path, isolation_level=None))
            second = DorisSession(sqlite3.connect(path, isolation_level=None))
            try:
                first.execute("CREATE DATABASE analytics")
                first.execute("USE analytics")
                second.execute("USE analytics")
                first.execute("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
                first.execute("SET AUTOCOMMIT = 0")
                first.execute("INSERT INTO events VALUES (1)")
                self.assertTrue(first.in_transaction)
                self.assertEqual(first.execute("SELECT id FROM events").rows, [(1,)])
                self.assertEqual(second.execute("SELECT id FROM events").rows, [])

                first.execute("COMMIT")
                self.assertFalse(first.in_transaction)
                self.assertEqual(second.execute("SELECT id FROM events").rows, [(1,)])
                first.execute("INSERT INTO events VALUES (2)")
                first.execute("ROLLBACK")
                self.assertEqual(second.execute("SELECT id FROM events").rows, [(1,)])
                first.execute("INSERT INTO events VALUES (3)")
                first.execute("SET AUTOCOMMIT = 1")
                self.assertTrue(first.autocommit)
                self.assertFalse(first.in_transaction)
                self.assertEqual(
                    second.execute("SELECT id FROM events ORDER BY id").rows,
                    [(1,), (3,)])
            finally:
                first.close()
                second.close()

    def test_autocommit_off_select_starts_repeatable_read_transaction(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqliteany_doris_read_tx_") as tmp:
            path = Path(tmp) / "doris.db"
            setup = sqlite3.connect(path, isolation_level=None)
            setup.execute("PRAGMA journal_mode=WAL")
            setup.close()
            first = DorisSession(sqlite3.connect(path, isolation_level=None))
            second = DorisSession(sqlite3.connect(path, isolation_level=None))
            try:
                first.execute("CREATE DATABASE analytics")
                first.execute("USE analytics")
                second.execute("USE analytics")
                first.execute("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
                first.execute("SET AUTOCOMMIT = 0")

                self.assertEqual(first.execute("SELECT id FROM events").rows, [])
                self.assertTrue(first.in_transaction)
                second.execute("INSERT INTO events VALUES (1)")
                self.assertEqual(first.execute("SELECT id FROM events").rows, [])

                first.execute("COMMIT")
                self.assertEqual(first.execute("SELECT id FROM events").rows, [(1,)])
            finally:
                first.close()
                second.close()

    def test_ddl_implicitly_commits_and_unique_key_replacement_rolls_back(self) -> None:
        self.session.execute("SET AUTOCOMMIT = 0")
        self.session.execute("CREATE DATABASE persistent")
        self.assertFalse(self.session.autocommit)
        self.assertFalse(self.session.in_transaction)
        self.session.execute("USE persistent")
        self.session.execute(
            "CREATE TABLE settings (id INT NOT NULL, value VARCHAR(20)) UNIQUE KEY(id)")
        self.assertFalse(self.session.autocommit)
        self.assertFalse(self.session.in_transaction)
        self.session.execute("ROLLBACK")
        self.assertTrue(self.session.catalog.has_database("persistent"))
        self.assertEqual(self.session.execute("SELECT DATABASE()").rows, [("persistent",)])

        self.session.execute("SET AUTOCOMMIT = 1")
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE settings (id INT NOT NULL, value VARCHAR(20)) UNIQUE KEY(id)")
        self.session.execute("INSERT INTO settings VALUES (1, 'old')")
        self.session.execute("SET AUTOCOMMIT = 0")
        self.session.execute("INSERT INTO settings VALUES (1, 'new')")
        self.session.execute("ROLLBACK")
        self.assertEqual(
            self.session.execute("SELECT id, value FROM settings").rows,
            [(1, "old")])

    def test_autocommit_off_ddl_sequence_commits_and_is_visible_across_connections(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqliteany_doris_ddl_commit_") as tmp:
            path = Path(tmp) / "doris.db"
            setup = sqlite3.connect(path, isolation_level=None)
            setup.execute("PRAGMA journal_mode=WAL")
            setup.execute("PRAGMA busy_timeout=5000")
            setup.close()
            first = DorisSession(sqlite3.connect(path, isolation_level=None))
            second = DorisSession(sqlite3.connect(path, isolation_level=None))
            try:
                first.execute("CREATE DATABASE analytics")
                first.execute("USE analytics")
                second.execute("USE analytics")
                first.execute("CREATE TABLE source (id INT) DUPLICATE KEY(id)")
                first.execute("INSERT INTO source VALUES (1), (2)")
                first.execute("SET AUTOCOMMIT = 0")
                # Start an open read snapshot like dbt-doris does before DDL.
                self.assertEqual(first.execute("SELECT COUNT(*) FROM source").rows, [(2,)])
                self.assertTrue(first.in_transaction)

                first.execute(
                    "CREATE TABLE model__dbt_tmp AS SELECT id FROM source")
                self.assertFalse(first.autocommit)
                self.assertFalse(first.in_transaction)
                self.assertEqual(
                    second.execute("SELECT id FROM model__dbt_tmp ORDER BY id").rows,
                    [(1,), (2,)])

                first.execute("DROP TABLE IF EXISTS model")
                self.assertFalse(first.in_transaction)
                first.execute("ALTER TABLE model__dbt_tmp RENAME TO model")
                self.assertFalse(first.autocommit)
                self.assertFalse(first.in_transaction)
                self.assertEqual(
                    second.execute("SELECT id FROM model ORDER BY id").rows,
                    [(1,), (2,)])

                first.execute("DROP TABLE IF EXISTS model__dbt_tmp")
                first.execute("ROLLBACK")
                self.assertEqual(
                    second.execute("SELECT id FROM model ORDER BY id").rows,
                    [(1,), (2,)])
            finally:
                first.close()
                second.close()

            reopened = DorisSession(sqlite3.connect(path, isolation_level=None))
            try:
                reopened.execute("USE analytics")
                self.assertEqual(
                    reopened.execute("SELECT id FROM model ORDER BY id").rows,
                    [(1,), (2,)])
            finally:
                reopened.close()

    def test_autocommit_off_concurrent_ddl_across_connections(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqliteany_doris_ddl_conc_") as tmp:
            path = Path(tmp) / "doris.db"
            setup = sqlite3.connect(path, isolation_level=None)
            setup.execute("PRAGMA journal_mode=WAL")
            setup.execute("PRAGMA busy_timeout=5000")
            setup.close()
            init = DorisSession(sqlite3.connect(path, isolation_level=None))
            init.execute("CREATE DATABASE analytics")
            init.execute("USE analytics")
            init.execute("CREATE TABLE source (id INT) DUPLICATE KEY(id)")
            init.execute("INSERT INTO source VALUES (1)")
            init.close()

            barrier = threading.Barrier(2)
            errors: list[BaseException] = []

            def worker(worker_id: int) -> None:
                conn = sqlite3.connect(path, isolation_level=None, timeout=30.0)
                conn.execute("PRAGMA busy_timeout=5000")
                session = DorisSession(conn)
                try:
                    session.execute("USE analytics")
                    session.execute("SET AUTOCOMMIT = 0")
                    for step in range(10):
                        name = f"m_{worker_id}_{step}"
                        tmp_name = f"{name}__dbt_tmp"
                        session.execute("SELECT COUNT(*) FROM source")
                        if step == 0:
                            barrier.wait()
                        session.execute(f"CREATE TABLE {tmp_name} AS SELECT id FROM source")
                        session.execute(f"DROP TABLE IF EXISTS {name}")
                        session.execute(f"ALTER TABLE {tmp_name} RENAME TO {name}")
                        session.execute(f"DROP TABLE IF EXISTS {tmp_name}")
                    session.execute("ROLLBACK")
                except (DorisError, sqlite3.Error, threading.BrokenBarrierError) as exc:
                    errors.append(exc)
                finally:
                    session.close()

            threads = [threading.Thread(target=worker, args=(i,)) for i in (1, 2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=15)
            self.assertEqual(errors, [])

            observer = DorisSession(sqlite3.connect(path, isolation_level=None))
            try:
                observer.execute("USE analytics")
                tables = {row[0] for row in observer.execute("SHOW TABLES").rows}
                for worker_id in (1, 2):
                    for step in range(10):
                        self.assertIn(f"m_{worker_id}_{step}", tables)
            finally:
                observer.close()

    def test_autocommit_off_failed_ddl_rolls_back_atomically(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE guarded (id INT NOT NULL, value VARCHAR(20) DEFAULT 'x') "
            "DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO guarded VALUES (1, 'kept')")
        self.session.execute("SET AUTOCOMMIT = 0")

        # Failed CTAS with duplicate UNIQUE KEY leaves no table or catalog entry.
        with self.assertRaises(DorisError):
            self.session.execute(
                "CREATE TABLE bad_ctas UNIQUE KEY(id) AS "
                "SELECT 1 AS id UNION ALL SELECT 1 AS id")
        self.assertFalse(self.session.in_transaction)
        self.assertFalse(self.session.autocommit)
        self.assertIsNone(self.session.catalog.table("analytics", "bad_ctas"))

        # Failed duplicate ADD COLUMN mismatch leaves schema untouched.
        before_columns = [dict(c) for c in self.session.catalog.table("analytics", "guarded")["columns"]]
        with self.assertRaises(DorisError) as raised:
            self.session.execute("ALTER TABLE guarded ADD COLUMN value INT")
        self.assertEqual(raised.exception.code, 1060)
        self.assertFalse(self.session.in_transaction)
        self.assertEqual(
            self.session.catalog.table("analytics", "guarded")["columns"],
            before_columns)

        # Failed MODIFY COLUMN due to catalog abort leaves schema and rows intact.
        before_record = self.session.catalog.table("analytics", "guarded")
        self.conn.execute(
            "CREATE TRIGGER reject_modify_ac0 BEFORE UPDATE ON _doris_catalog_tables "
            "WHEN OLD.database_name='analytics' AND OLD.name='guarded' BEGIN "
            "SELECT RAISE(ABORT, 'blocked for test'); END")
        with self.assertRaises(DorisError):
            self.session.execute(
                "ALTER TABLE guarded MODIFY COLUMN value VARCHAR(50) NULL")
        self.assertFalse(self.session.in_transaction)
        self.assertEqual(
            self.session.catalog.table("analytics", "guarded"), before_record)
        self.assertEqual(
            self.session.execute("SELECT id, value FROM guarded").rows, [(1, "kept")])
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name LIKE '_doris_rebuild_%'")
            .fetchone())

    def test_close_rolls_back_active_transaction(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqliteany_doris_transactions_") as tmp:
            path = Path(tmp) / "doris.db"
            first = DorisSession(sqlite3.connect(path, isolation_level=None))
            first.execute("CREATE DATABASE analytics")
            first.execute("USE analytics")
            first.execute("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
            first.execute("SET AUTOCOMMIT = 0")
            first.execute("INSERT INTO events VALUES (1)")
            first.close()

            reopened = DorisSession(sqlite3.connect(path, isolation_level=None))
            try:
                reopened.execute("USE analytics")
                self.assertEqual(reopened.execute("SELECT id FROM events").rows, [])
            finally:
                reopened.close()

    def test_query_deadline_interrupts_expensive_sql(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute("CREATE TABLE samples (id INT) DUPLICATE KEY(id)")
        physical = self.session.catalog.table("analytics", "samples")["physical"]
        self.conn.executemany(
            f'INSERT INTO "{physical}" VALUES (?)', ((value,) for value in range(1000)))

        with self.assertRaises(DorisError) as raised:
            self.session.execute(
                "SELECT COUNT(*) FROM samples a JOIN samples b", timeout=0.0)
        self.assertEqual(raised.exception.code, 3024)
        with self.assertRaises(DorisError) as cte_raised:
            self.session.execute(
                "WITH sample_rows AS (SELECT id FROM samples) "
                "SELECT COUNT(*) FROM sample_rows a JOIN sample_rows b",
                timeout=0.0)
        self.assertEqual(cte_raised.exception.code, 3024)

    def test_oversized_sqlite_value_is_rejected_before_fetch(self) -> None:
        with self.assertRaises(DorisError) as raised:
            self.session.execute("SELECT zeroblob(100000000)")
        self.assertEqual(raised.exception.code, 1406)

    def test_console_query_limit_reports_truncation(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO events VALUES (1), (2), (3)")

        result = self.session.execute("SELECT id FROM events ORDER BY id", max_rows=2)

        self.assertEqual(result.rows, [(1,), (2,)])
        self.assertTrue(result.truncated)

    def test_single_statement_select_works_without_a_database(self) -> None:
        result = self.session.execute("SELECT 1 AS answer")
        self.assertEqual(result.columns, ["answer"])
        self.assertEqual(result.rows, [(1,)])

    def test_delete_supports_quoted_qualified_targets_and_aliases(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE `order items` (id INT, label VARCHAR(32)) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO `order items` VALUES (1, 'first'), (1, 'second'), (2, 'keep')")

        deleted = self.session.execute(
            "DELETE FROM analytics.`order items` AS item WHERE item.id = 1")

        self.assertEqual(deleted.affected_rows, 2)
        self.assertEqual(self.session.execute(
            "SELECT id, label FROM `order items`").rows, [(2, "keep")])

    def test_delete_supports_unique_keys_and_reports_no_match(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE settings (id INT NOT NULL, value VARCHAR(20)) UNIQUE KEY(id)")
        self.session.execute("INSERT INTO settings VALUES (1, 'one'), (2, 'two')")

        deleted = self.session.execute("DELETE FROM settings WHERE id = 1")
        unmatched = self.session.execute("DELETE FROM settings WHERE id = 9")

        self.assertEqual(deleted.affected_rows, 1)
        self.assertEqual(unmatched.affected_rows, 0)
        self.assertEqual(self.session.execute("SELECT id, value FROM settings").rows,
                         [(2, "two")])

    def test_delete_participates_in_commit_and_rollback(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO events VALUES (1), (2)")
        self.session.execute("SET AUTOCOMMIT = 0")

        self.session.execute("DELETE FROM events WHERE id = 1")
        self.session.execute("ROLLBACK")
        self.assertEqual(self.session.execute("SELECT id FROM events ORDER BY id").rows,
                         [(1,), (2,)])
        self.session.execute("DELETE FROM events WHERE id = 2")
        self.session.execute("COMMIT")
        self.assertEqual(self.session.execute("SELECT id FROM events ORDER BY id").rows,
                         [(1,)])

    def test_delete_rejects_read_only_multi_table_partition_and_returning_forms(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
        self.session.execute("CREATE TABLE source (id INT) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO events VALUES (1)")
        self.session.execute("INSERT INTO source VALUES (1)")

        statements = (
            "DELETE FROM information_schema.tables WHERE TABLE_NAME = 'events'",
            "DELETE events FROM events JOIN events other ON events.id = other.id",
            "DELETE FROM events, events other WHERE events.id = other.id",
            "DELETE FROM events USING events other WHERE events.id = other.id",
            "DELETE FROM events PARTITION (p0) WHERE id = 1",
            "DELETE FROM events WHERE id IN (SELECT id FROM source)",
            "DELETE FROM events WHERE id = 1 RETURNING id",
        )
        for statement in statements:
            with self.subTest(statement=statement):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(statement)
                self.assertEqual(raised.exception.code, 1235 if "information_schema" not in statement else 1044)
                self.assertEqual(self.session.execute("SELECT id FROM events").rows,
                                 [(1,)])

    def test_update_supports_unqualified_and_qualified_alias_targets(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE events (id INT, revision INT, label VARCHAR(32)) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO events VALUES (1, 10, 'one'), (2, 20, 'two')")

        unqualified = self.session.execute(
            "UPDATE events SET revision = revision + 1 WHERE id = 1")
        qualified = self.session.execute(
            "UPDATE analytics.events t SET t.revision = t.revision + ?, "
            "label = 't.id' WHERE t.id = ? /* t.revision */",
            parameters=(5, 2))

        self.assertEqual(unqualified.affected_rows, 1)
        self.assertEqual(qualified.affected_rows, 1)
        self.assertEqual(self.session.execute(
            "SELECT id, revision, label FROM events ORDER BY id").rows,
            [(1, 11, "one"), (2, 25, "t.id")])

    def test_single_target_update_allows_scalar_subquery_from(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute("CREATE TABLE events (id INT, value INT) DUPLICATE KEY(id)")
        self.session.execute("CREATE TABLE source (id INT, value INT) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO events VALUES (1, 0)")
        self.session.execute("INSERT INTO source VALUES (1, 99)")

        result = self.session.execute(
            "UPDATE events e SET value = (SELECT source.value FROM source "
            "WHERE source.id = e.id) WHERE e.id = 1")

        self.assertEqual(result.affected_rows, 1)
        self.assertEqual(self.session.execute("SELECT value FROM events").rows, [(99,)])

    def test_update_reports_matched_rows_and_zero_for_no_match(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute("CREATE TABLE events (id INT, value INT) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO events VALUES (1, 7)")

        matched = self.session.execute("UPDATE events SET value = 7 WHERE id = 1")
        unmatched = self.session.execute("UPDATE events SET value = 8 WHERE id = 9")

        self.assertEqual(matched.affected_rows, 1)
        self.assertEqual(unmatched.affected_rows, 0)

    def test_insert_overwrite_is_atomic_self_safe_and_parameterized(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE settings (id INT NOT NULL, email VARCHAR(40), "
            "value VARCHAR(20)) UNIQUE KEY(id)")
        self.session.execute(
            "ALTER TABLE settings ADD CONSTRAINT uq_email UNIQUE(email)")
        self.session.execute(
            "INSERT INTO settings VALUES (1, 'a@example.test', 'old'), "
            "(2, 'b@example.test', 'keep')")

        self.session.execute(
            "INSERT OVERWRITE TABLE settings "
            "SELECT id, email, value FROM settings WHERE id > ?", parameters=(1,))
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM settings").rows, [(2, "keep")])
        self.assertEqual(len(self.session.catalog.constraints("analytics", "settings")), 1)

        self.session.execute("INSERT OVERWRITE settings SELECT id, email, value FROM settings WHERE 0")
        self.assertEqual(self.session.execute("SELECT COUNT(*) FROM settings").rows, [(0,)])
        self.assertEqual(len(self.session.catalog.constraints("analytics", "settings")), 1)

    def test_insert_overwrite_failure_and_transaction_rollback_restore_rows(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE settings (id INT NOT NULL, email VARCHAR(40)) UNIQUE KEY(id)")
        self.session.execute("ALTER TABLE settings ADD CONSTRAINT uq_email UNIQUE(email)")
        self.session.execute(
            "INSERT INTO settings VALUES (1, 'old@example.test'), (2, 'keep@example.test')")

        with self.assertRaises(DorisError) as failed:
            self.session.execute(
                "INSERT OVERWRITE settings SELECT id, email FROM settings "
                "UNION ALL SELECT 3, 'keep@example.test'")
        self.assertEqual(failed.exception.code, 1062)
        self.assertEqual(self.session.execute(
            "SELECT id, email FROM settings ORDER BY id").rows,
            [(1, "old@example.test"), (2, "keep@example.test")])

        self.session.execute("SET AUTOCOMMIT=0")
        self.session.execute(
            "INSERT OVERWRITE TABLE settings SELECT id, email FROM settings WHERE id=1")
        self.assertEqual(self.session.execute("SELECT id FROM settings").rows, [(1,)])
        self.session.execute("ROLLBACK")
        self.assertEqual(self.session.execute(
            "SELECT id, email FROM settings ORDER BY id").rows,
            [(1, "old@example.test"), (2, "keep@example.test")])
        self.assertEqual(len(self.session.catalog.constraints("analytics", "settings")), 1)

    def test_insert_overwrite_preserves_auto_increment_sequence_and_constraints(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE generated (id BIGINT NOT NULL AUTO_INCREMENT, "
            "code VARCHAR(20)) UNIQUE KEY(id)")
        self.session.execute("ALTER TABLE generated ADD CONSTRAINT uq_code UNIQUE(code)")
        self.session.execute("INSERT INTO generated (id, code) VALUES (10, 'old')")
        record = self.session.catalog.table("analytics", "generated")
        assert record is not None
        physical = record["physical"]

        overwritten = self.session.execute(
            "INSERT OVERWRITE generated SELECT 0, 'replacement'")

        self.assertEqual(overwritten.last_insert_id, 11)
        self.assertEqual(self.session.execute("SELECT LAST_INSERT_ID()").rows, [(11,)])
        self.assertEqual(self.session.catalog.auto_increment_high_watermark(physical), 11)
        self.assertTrue(self.session.catalog.table(
            "analytics", "generated")["columns"][0]["auto_increment"])
        self.assertEqual(self.session.catalog.constraints(
            "analytics", "generated")[0]["name"], "uq_code")
        self.assertEqual(self.session.execute(
            "SELECT id, code FROM generated").rows, [(11, "replacement")])
        self.assertEqual(self.session.execute(
            "INSERT INTO generated (code) VALUES ('next')").last_insert_id, 12)

    def test_insert_overwrite_reserves_explicit_ids_before_generating_ids(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE generated (id BIGINT NOT NULL AUTO_INCREMENT, "
            "value VARCHAR(20)) UNIQUE KEY(id)")
        self.session.execute("INSERT INTO generated (id, value) VALUES (10, 'prior')")

        self.session.execute(
            "INSERT OVERWRITE generated "
            "SELECT 0 AS id, 'generated' AS value UNION ALL "
            "SELECT 11 AS id, 'explicit' AS value")

        self.assertEqual(self.session.execute(
            "SELECT id, value FROM generated ORDER BY id").rows,
            [(11, "explicit"), (12, "generated")])
        self.assertEqual(self.session.catalog.auto_increment_high_watermark(
            self.session.catalog.table("analytics", "generated")["physical"]), 12)

        explicit = self.session.execute(
            "INSERT OVERWRITE generated SELECT 20 AS id, 'only explicit' AS value")
        self.assertEqual(explicit.last_insert_id, 20)
        self.assertEqual(self.session.execute("SELECT LAST_INSERT_ID()").rows, [(20,)])

    def test_insert_overwrite_does_not_require_hidden_rowid_aliases_without_auto_increment(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE events (rowid INT, _rowid_ INT, oid INT) "
            "DUPLICATE KEY(rowid)")
        self.session.execute("INSERT INTO events VALUES (1, 2, 3)")

        self.session.execute("INSERT OVERWRITE events SELECT 4, 5, 6")

        self.assertEqual(self.session.execute(
            "SELECT rowid, _rowid_, oid FROM events").rows, [(4, 5, 6)])

    def test_insert_overwrite_rejects_unsupported_source_without_changing_target(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE events (id INT, value VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO events VALUES (1, 'kept')")

        for statement in (
                "INSERT OVERWRITE events VALUES (2, 'unsupported')",
                "INSERT OVERWRITE events SELECT NO_SUCH_SQL_FUNCTION(id), value FROM events"):
            with self.subTest(statement=statement), self.assertRaises(DorisError):
                self.session.execute(statement)
            self.assertEqual(self.session.execute(
                "SELECT id, value FROM events").rows, [(1, "kept")])

    def test_insert_overwrite_rejects_partial_and_physical_partition_forms(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE events (id INT, value INT) DUPLICATE KEY(id)")
        for statement in (
                "INSERT OVERWRITE events (id) SELECT 1",
                "INSERT OVERWRITE events PARTITION(p0) SELECT 1, 2",
                "INSERT OVERWRITE TABLE events TABLET(1) SELECT 1, 2"):
            with self.subTest(statement=statement), self.assertRaises(DorisError):
                self.session.execute(statement)
        self.assertEqual(self.session.execute("SELECT COUNT(*) FROM events").rows, [(0,)])

    def test_insert_overwrite_accepts_full_table_column_list_and_reordering(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE links (src_id BIGINT NOT NULL, dst_id BIGINT NOT NULL) "
            "UNIQUE KEY(src_id, dst_id)")
        self.session.execute("INSERT INTO links VALUES (9, 99)")
        self.session.execute(
            "INSERT OVERWRITE TABLE links (`src_id`, `dst_id`) SELECT 1, 10")
        self.assertEqual(
            self.session.execute("SELECT src_id, dst_id FROM links").rows, [(1, 10)])
        self.session.execute(
            "INSERT OVERWRITE TABLE links (`dst_id`, `src_id`) SELECT 20, 2")
        self.assertEqual(
            self.session.execute("SELECT src_id, dst_id FROM links").rows, [(2, 20)])
        with self.assertRaises(DorisError) as dup:
            self.session.execute(
                "INSERT OVERWRITE TABLE links (`src_id`, `src_id`) SELECT 3, 30")
        self.assertEqual(dup.exception.code, 1110)
        with self.assertRaises(DorisError) as unknown:
            self.session.execute(
                "INSERT OVERWRITE TABLE links (`src_id`, `missing`) SELECT 3, 30")
        self.assertEqual(unknown.exception.code, 1054)
        self.assertEqual(
            self.session.execute("SELECT src_id, dst_id FROM links").rows, [(2, 20)])

    def test_update_participates_in_commit_and_rollback(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute("CREATE TABLE events (id INT, value INT) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO events VALUES (1, 10)")
        self.session.execute("SET AUTOCOMMIT = 0")

        self.session.execute("UPDATE events SET value = 20 WHERE id = 1")
        self.session.execute("ROLLBACK")
        self.assertEqual(self.session.execute("SELECT value FROM events").rows, [(10,)])
        self.session.execute("UPDATE events SET value = 30 WHERE id = 1")
        self.session.execute("COMMIT")
        self.assertEqual(self.session.execute("SELECT value FROM events").rows, [(30,)])

    def test_update_preserves_unique_key_and_rejects_conflicting_key_change(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE settings (id INT NOT NULL, value VARCHAR(20)) UNIQUE KEY(id)")
        self.session.execute("INSERT INTO settings VALUES (1, 'first'), (2, 'second')")

        changed = self.session.execute(
            "UPDATE settings SET value = 'renamed' WHERE id = 1")
        moved = self.session.execute("UPDATE settings SET id = 3 WHERE id = 2")
        with self.assertRaises(DorisError) as conflict:
            self.session.execute("UPDATE settings SET id = 1 WHERE id = 3")
        self.assertEqual(conflict.exception.code, 1062)

        self.assertEqual(changed.affected_rows, 1)
        self.assertEqual(moved.affected_rows, 1)
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM settings ORDER BY id").rows,
            [(1, "renamed"), (3, "second")])

    def test_bitmap_aggregates_do_not_share_state_across_concurrent_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "bitmap.db"
            setup = DorisSession(sqlite3.connect(database_path, isolation_level=None))
            try:
                setup.execute("CREATE DATABASE analytics")
                setup.execute("USE analytics")
                setup.execute(
                    "CREATE TABLE ids (id BIGINT) DUPLICATE KEY(id)")
                setup.execute("INSERT INTO ids VALUES (1), (2), (3)")
            finally:
                setup.close()

            barrier = threading.Barrier(2)
            results: list[bytes | None] = [None, None]
            failures: list[Exception] = []

            def aggregate(index: int, condition: str) -> None:
                session = DorisSession(sqlite3.connect(database_path, isolation_level=None))
                try:
                    session.execute("USE analytics")
                    barrier.wait()
                    results[index] = session.execute(
                        f"SELECT BITMAP_AGG(id) FROM ids WHERE {condition}").rows[0][0]
                except (sqlite3.Error, DorisError, threading.BrokenBarrierError) as exc:
                    failures.append(exc)
                finally:
                    session.close()

            threads = [threading.Thread(target=aggregate, args=(0, "id <= 2")),
                       threading.Thread(target=aggregate, args=(1, "id >= 3"))]
            for worker in threads:
                worker.start()
            for worker in threads:
                worker.join()
            self.assertEqual(failures, [])
            self.assertEqual(results, [
                b"SABM1\x00\x00\x00\x02" + (1).to_bytes(8, "big") + (2).to_bytes(8, "big"),
                b"SABM1\x00\x00\x00\x01" + (3).to_bytes(8, "big"),
            ])

    def test_bitmap_guided_scan_cte_join_matches_usl_shape(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE links (src_id BIGINT, entity_id BIGINT) DUPLICATE KEY(src_id)")
        self.session.execute(
            "CREATE TABLE entities (entity_id BIGINT, label VARCHAR(16)) "
            "DUPLICATE KEY(entity_id)")
        self.session.execute("INSERT INTO links VALUES (7, 101), (7, 103), (8, 102)")
        self.session.execute(
            "INSERT INTO entities VALUES (101, 'first'), (102, 'second'), (103, 'third')")
        result = self.session.execute("""
            WITH guided AS (
                SELECT bitmap_agg(entity_id) AS bm
                FROM (SELECT src_id AS entity_id FROM links WHERE src_id = 7)
            )
            SELECT e.label FROM guided JOIN links AS lk
              ON bitmap_contains(guided.bm, lk.src_id) = 1
            JOIN entities AS e ON e.entity_id = lk.entity_id
            ORDER BY e.entity_id
        """)
        self.assertEqual(result.rows, [("first",), ("third",)])

    def test_update_rejects_information_schema_multi_table_and_partition_forms(self) -> None:
        with self.assertRaises(DorisError) as read_only:
            self.session.execute(
                "UPDATE information_schema.tables SET TABLE_NAME = 'x'")
        self.assertEqual(read_only.exception.code, 1044)

        for statement in (
                ("UPDATE events e JOIN events other ON e.id = other.id "
                 "SET e.value = 2"),
                "UPDATE events, other SET value = 2",
                "UPDATE events SET value = 2 FROM other",
                "UPDATE events PARTITION (p0) SET value = 2"):
            with self.subTest(statement=statement), self.assertRaises(DorisError) as raised:
                self.session.execute(statement)
            self.assertEqual(raised.exception.code, 1235)

    def test_mysql_async_server_variables_are_allowlisted_and_typed(self) -> None:
        direct = self.session.execute(
            "SELECT @@socket, @@max_allowed_packet, @@wait_timeout")
        self.assertEqual(direct.rows, [(None, 16 * 1024 * 1024 - 1024, 8 * 60 * 60)])
        self.assertEqual(direct.column_types, ["VARCHAR", "BIGINT", "BIGINT"])

        scoped = self.session.execute(
            "SELECT @@session.max_allowed_packet AS packet, "
            "@@global.wait_timeout AS timeout, @@global.socket AS path")
        self.assertEqual(scoped.rows, [(16 * 1024 * 1024 - 1024, 8 * 60 * 60, None)])
        self.assertEqual(scoped.columns, ["packet", "timeout", "path"])
        self.assertEqual(scoped.column_types, ["BIGINT", "BIGINT", "VARCHAR"])

        self.assertEqual(
            self.session.execute("SELECT '@@socket' AS literal /* @@wait_timeout */").rows,
            [("@@socket",)])
        with self.assertRaises(DorisError) as identifier:
            self.session.execute("SELECT `@@socket`")
        self.assertEqual(identifier.exception.code, 1064)
        with self.assertRaises(DorisError) as unsupported:
            self.session.execute("SELECT @@session.sql_mode")
        self.assertEqual(unsupported.exception.code, 1193)
        with self.assertRaises(DorisError) as assignment:
            self.session.execute("SET @@session.wait_timeout = 1")
        self.assertEqual(assignment.exception.code, 1235)

    def test_insert_parenthesized_select_duplicate_and_unique_upsert(self) -> None:
        self.session.execute("CREATE DATABASE ontology_dw")
        self.session.execute("USE ontology_dw")
        self.session.execute(
            "CREATE TABLE `customer_matching__dbt_tmp` ("
            "`pk_a` VARCHAR(20), `src_a` VARCHAR(20), "
            "`pk_b` VARCHAR(20), `src_b` VARCHAR(20), `confidence` DOUBLE) "
            "DUPLICATE KEY(pk_a)")
        self.session.execute(
            "CREATE TABLE `customer_matching_dup` ("
            "`pk_a` VARCHAR(20), `src_a` VARCHAR(20), "
            "`pk_b` VARCHAR(20), `src_b` VARCHAR(20), `confidence` DOUBLE) "
            "DUPLICATE KEY(pk_a)")
        self.session.execute(
            "CREATE TABLE `customer_matching_uniq` ("
            "`pk_a` VARCHAR(20) NOT NULL, `src_a` VARCHAR(20), "
            "`pk_b` VARCHAR(20), `src_b` VARCHAR(20), `confidence` DOUBLE) "
            "UNIQUE KEY(pk_a)")
        self.session.execute(
            "INSERT INTO `customer_matching__dbt_tmp` VALUES "
            "('a1', 'crm', 'b1', 'erp', 0.9), ('a2', 'crm', 'b2', 'erp', 0.5)")
        self.session.execute(
            "INSERT INTO `customer_matching_uniq` VALUES "
            "('a1', 'old', 'b0', 'old', 0.1), ('a3', 'keep', 'b3', 'keep', 1.0)")

        dup_sql = (
            "insert into `ontology_dw`.`customer_matching_dup` "
            "(`pk_a`, `src_a`, `pk_b`, `src_b`, `confidence`)\n"
            "(\n"
            "   select `pk_a`, `src_a`, `pk_b`, `src_b`, `confidence`\n"
            "   from `ontology_dw`.`customer_matching__dbt_tmp`\n"
            ")"
        )
        self.session.execute(dup_sql)
        self.assertEqual(self.session.execute(
            "SELECT pk_a, confidence FROM customer_matching_dup ORDER BY pk_a").rows,
            [("a1", 0.9), ("a2", 0.5)])

        uniq_sql = dup_sql.replace("customer_matching_dup", "customer_matching_uniq")
        self.session.execute(uniq_sql)
        self.assertEqual(self.session.execute(
            "SELECT pk_a, src_a, confidence FROM customer_matching_uniq ORDER BY pk_a").rows,
            [("a1", "crm", 0.9), ("a2", "crm", 0.5), ("a3", "keep", 1.0)])

        # Nested outer parens, no space before "(", and comments/literals containing ")"
        self.session.execute(
            "INSERT INTO customer_matching_dup "
            "(pk_a, src_a, pk_b, src_b, confidence)("
            "/* ) */ (SELECT /* ) */ 'a4', ')', 'b4', 'erp', 0.8 -- )\n)"
            ")")
        self.assertEqual(self.session.execute(
            "SELECT src_a FROM customer_matching_dup WHERE pk_a = 'a4'").rows,
            [(")",)])

        # Parenthesized WITH ... SELECT on both DUPLICATE KEY and UNIQUE KEY
        self.session.execute(
            "INSERT INTO customer_matching_dup "
            "(pk_a, src_a, pk_b, src_b, confidence) ("
            "WITH src AS (SELECT 'a5' AS pk_a, 'w' AS src_a, 'b5' AS pk_b, "
            "'erp' AS src_b, 0.7 AS confidence) "
            "SELECT pk_a, src_a, pk_b, src_b, confidence FROM src"
            ")")
        self.session.execute(
            "INSERT INTO customer_matching_uniq "
            "(pk_a, src_a, pk_b, src_b, confidence) ("
            "WITH src AS (SELECT 'a1' AS pk_a, 'cte' AS src_a, 'b1' AS pk_b, "
            "'erp' AS src_b, 0.99 AS confidence) "
            "SELECT pk_a, src_a, pk_b, src_b, confidence FROM src"
            ")")
        self.assertEqual(self.session.execute(
            "SELECT pk_a, src_a FROM customer_matching_dup WHERE pk_a = 'a5'").rows,
            [("a5", "w")])
        self.assertEqual(self.session.execute(
            "SELECT pk_a, src_a, confidence FROM customer_matching_uniq WHERE pk_a = 'a1'").rows,
            [("a1", "cte", 0.99)])

        # Normal VALUES remains unaffected
        self.session.execute(
            "INSERT INTO customer_matching_dup "
            "(pk_a, src_a, pk_b, src_b, confidence) VALUES ('a6', 'v', 'b6', 'v', 0.2)")
        self.assertEqual(self.session.execute(
            "SELECT src_a FROM customer_matching_dup WHERE pk_a = 'a6'").rows,
            [("v",)])

        # Implicit NOT NULL default fill and AUTO_INCREMENT allocation also work
        self.session.execute(
            "CREATE TABLE req_target (id INT NOT NULL, note VARCHAR(20) NOT NULL) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO req_target (id) (SELECT 10)")
        self.assertEqual(self.session.execute(
            "SELECT id, note FROM req_target").rows, [(10, "")])

        self.session.execute(
            "CREATE TABLE auto_target (id BIGINT NOT NULL AUTO_INCREMENT, value INT) "
            "UNIQUE KEY(id)")
        inserted = self.session.execute(
            "INSERT INTO auto_target (id, value) (SELECT 0, 42)")
        self.assertEqual(inserted.last_insert_id, 1)
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM auto_target").rows, [(1, 42)])

        self.session.execute(
            "CREATE TABLE ai (id BIGINT NOT NULL AUTO_INCREMENT, value INT) "
            "UNIQUE KEY(id)")
        ai_select = self.session.execute("INSERT INTO ai (SELECT 0, 1)")
        self.assertEqual(ai_select.last_insert_id, 1)
        ai_with = self.session.execute(
            "INSERT INTO ai (WITH c AS (SELECT 0, 2) SELECT * FROM c)")
        self.assertEqual(ai_with.last_insert_id, 2)
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM ai ORDER BY id").rows, [(1, 1), (2, 2)])

        self.session.execute("CREATE TABLE plain (id INT) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO plain ((SELECT 2))")
        self.session.execute("INSERT INTO plain (/* c */ (SELECT 4))")
        self.assertEqual(self.session.execute(
            "SELECT id FROM plain ORDER BY id").rows, [(2,), (4,)])

    def test_insert_parenthesized_union_branches_are_not_unwrapped(self) -> None:
        from server.doris.sql import _unwrap_parenthesized_insert_query

        cases = (
            "INSERT INTO t (a) (SELECT 1) UNION (SELECT 2)",
            "INSERT INTO t (a) ((SELECT 1) UNION (SELECT 2))",
            "INSERT INTO t (a, b) VALUES (1, 2)",
        )
        for sql in cases:
            with self.subTest(sql=sql):
                self.assertEqual(_unwrap_parenthesized_insert_query(sql), sql)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
