from __future__ import annotations

import unittest
import uuid
from typing import ClassVar

from tests.realenv.harness import ParityCase

try:
    import pymysql
except ImportError:  # pragma: no cover - optional client dependency
    pymysql = None


@unittest.skipIf(pymysql is None, "未安装 PyMySQL")
class DorisParityTest(ParityCase):
    KINDS: ClassVar[list[str]] = ["doris"]

    def test_duplicate_key_multirow_insert_and_group_query(self) -> None:
        database = "parity_doris_" + uuid.uuid4().hex[:10]
        conn = pymysql.connect(
            host=self.host(), port=self.port(), user="root", password="",
            charset="utf8mb4", autocommit=True, connect_timeout=8)
        try:
            with conn.cursor() as cursor:
                cursor.execute(f"CREATE DATABASE `{database}`")
                cursor.execute(f"USE `{database}`")
                cursor.execute(
                    "CREATE TABLE events (event_id BIGINT, category VARCHAR(32), amount DOUBLE) "
                    "ENGINE=OLAP DUPLICATE KEY(event_id) "
                    "DISTRIBUTED BY HASH(event_id) BUCKETS 1 "
                    "PROPERTIES ('replication_num'='1')")
                cursor.executemany(
                    "INSERT INTO events VALUES (%s, %s, %s)",
                    [(1, "detector", 1.5), (1, "detector", 2.0),
                     (2, "analysis", 4.5)])
                cursor.execute("SELECT COUNT(*) FROM events")
                self.assertEqual(cursor.fetchone(), (3,))
                cursor.execute(
                    "SELECT category, COUNT(*) AS rows FROM events "
                    "GROUP BY category ORDER BY category")
                self.assertEqual(cursor.fetchall(), (("analysis", 1), ("detector", 2)))
                cursor.execute("SHOW TABLES")
                self.assertEqual(cursor.fetchall(), (("events",),))
        finally:
            try:
                with conn.cursor() as cursor:
                    cursor.execute(f"DROP DATABASE IF EXISTS `{database}`")
            finally:
                conn.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
