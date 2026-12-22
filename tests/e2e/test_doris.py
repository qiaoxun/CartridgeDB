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
