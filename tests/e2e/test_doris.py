from __future__ import annotations

import shutil
import subprocess
import unittest

from tests.e2e.harness import SingleServeCase

try:
    import pymysql
except ImportError:  # pragma: no cover - optional client dependency
    pymysql = None


@unittest.skipIf(pymysql is None, "未安装 PyMySQL")
class DorisPyMySQLEndToEndTest(SingleServeCase):
    KIND = "doris"

    def test_database_duplicate_table_and_analytics_query(self) -> None:
        connection = pymysql.connect(
            host="127.0.0.1", port=self.port, user="root", password="",
            charset="utf8mb4", autocommit=True, connect_timeout=5)
        try:
            cursor = connection.cursor()
            cursor.execute("CREATE DATABASE analytics")
            cursor.execute("USE analytics")
            cursor.execute(
                "CREATE TABLE events (event_id BIGINT, category VARCHAR(32), amount DOUBLE) "
                "DUPLICATE KEY(event_id) DISTRIBUTED BY HASH(event_id) BUCKETS 2")
            cursor.executemany(
                "INSERT INTO events VALUES (%s, %s, %s)",
                [(7, "gamma", 1.5), (7, "alpha", 2.5), (8, "alpha", 3.0)])
            cursor.execute(
                "SELECT category, COUNT(*), SUM(amount) FROM events "
                "GROUP BY category ORDER BY category")
            self.assertEqual(cursor.fetchall(), (("alpha", 2, 5.5), ("gamma", 1, 1.5)))
        finally:
            connection.close()

    def test_pymysql_default_autocommit_commit_and_unique_key_rollback(self) -> None:
        writer = pymysql.connect(
            host="127.0.0.1", port=self.port, user="root", password="",
            charset="utf8mb4", connect_timeout=5)
        observer = pymysql.connect(
            host="127.0.0.1", port=self.port, user="root", password="",
            charset="utf8mb4", autocommit=True, connect_timeout=5)
        try:
            self.assertFalse(writer.get_autocommit())
            with writer.cursor() as cursor:
                cursor.execute("CREATE DATABASE pymysql_transactions")
                cursor.execute("USE pymysql_transactions")
                cursor.execute(
                    "CREATE TABLE settings (id INT NOT NULL, value VARCHAR(20)) "
                    "UNIQUE KEY(id)")
            writer.commit()
            with observer.cursor() as cursor:
                cursor.execute("USE pymysql_transactions")
            with writer.cursor() as cursor:
                cursor.execute("INSERT INTO settings VALUES (1, 'old')")
            with observer.cursor() as cursor:
                cursor.execute("SELECT id, value FROM settings")
                self.assertEqual(cursor.fetchall(), ())
            writer.commit()
            with observer.cursor() as cursor:
                cursor.execute("SELECT id, value FROM settings")
                self.assertEqual(cursor.fetchall(), ((1, "old"),))
            with writer.cursor() as cursor:
                cursor.execute("INSERT INTO settings VALUES (1, 'new')")
            writer.rollback()
            with observer.cursor() as cursor:
                cursor.execute("SELECT id, value FROM settings")
                self.assertEqual(cursor.fetchall(), ((1, "old"),))
        finally:
            writer.close()
            observer.close()

    def test_pymysql_disconnect_rolls_back_default_transaction(self) -> None:
        setup = pymysql.connect(
            host="127.0.0.1", port=self.port, user="root", password="",
            charset="utf8mb4", autocommit=True, connect_timeout=5)
        try:
            with setup.cursor() as cursor:
                cursor.execute("CREATE DATABASE pymysql_disconnect")
                cursor.execute("USE pymysql_disconnect")
                cursor.execute("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
        finally:
            setup.close()

        writer = pymysql.connect(
            host="127.0.0.1", port=self.port, user="root", password="",
            database="pymysql_disconnect", charset="utf8mb4", connect_timeout=5)
        with writer.cursor() as cursor:
            cursor.execute("INSERT INTO events VALUES (1)")
        writer.close()

        observer = pymysql.connect(
            host="127.0.0.1", port=self.port, user="root", password="",
            database="pymysql_disconnect", charset="utf8mb4", autocommit=True,
            connect_timeout=5)
        try:
            with observer.cursor() as cursor:
                cursor.execute("SELECT id FROM events")
                self.assertEqual(cursor.fetchall(), ())
        finally:
            observer.close()

    @unittest.skipUnless(shutil.which("mysql"), "未安装 mysql CLI")
    def test_mysql_cli_text_protocol(self) -> None:
        def run(sql: str, database: str | None = None) -> str:
            command = [shutil.which("mysql"), "--protocol=TCP", "-h", "127.0.0.1",
                       "-P", str(self.port), "-u", "root", "--skip-password",
                       "--batch", "--skip-column-names"]
            if database:
                command.extend(["-D", database])
            command.extend(["-e", sql])
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=10, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        run("CREATE DATABASE cli_doris")
        run("CREATE TABLE items (id INT, label VARCHAR(20)) DUPLICATE KEY(id)",
            "cli_doris")
        run("INSERT INTO items VALUES (1, 'one'), (1, 'two')", "cli_doris")
        self.assertEqual(run("SELECT COUNT(*) FROM items", "cli_doris"), "2")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
