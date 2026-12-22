from __future__ import annotations

import sqlite3
import unittest

from server.doris.session import DorisSession


class DorisStringFunctionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.session = DorisSession(self.conn)

    def tearDown(self) -> None:
        self.session.close()

    def test_existing_sqlite_functions_used_by_usl(self) -> None:
        result = self.session.execute(
            "SELECT LOWER('ABC'), CAST(12 AS CHAR), COALESCE(NULL, 'x'), "
            "NULLIF(1, 1), HEX('é'), TRIM('  x  '), LENGTH('é'), "
            "FLOOR(-1.2), CASE WHEN 1 THEN 'yes' ELSE 'no' END, "
            "LOWER('ÄBC')")
        self.assertEqual(result.rows, [
            ("abc", "12", "x", None, "C3A9", "x", 2, -2.0, "yes", "Äbc")])

    def test_left_right_support_unicode_bytes_null_and_length_edges(self) -> None:
        result = self.session.execute(
            "SELECT LEFT('Aé🙂Z', 2), RIGHT('Aé🙂Z', 2), "
            "LEFT('abc', 0), RIGHT('abc', -1), "
            "LEFT(NULL, 2), RIGHT('abc', NULL), "
            "LEFT(x'c3a9ff', 2), RIGHT(x'c3a9ff', 1)")
        self.assertEqual(result.rows, [
            ("Aé", "🙂Z", "", "", None, None, b"\xc3\xa9", b"\xff")])

    def test_length_counts_utf8_bytes_and_embedded_nuls(self) -> None:
        self.assertEqual(self.session.execute(
            "SELECT LENGTH('é🙂'), LENGTH('a' || char(0) || 'b'), "
            "LENGTH(x'c3a9ff'), LENGTH(NULL)").rows,
            [(6, 3, 3, None)])

    def test_murmur_hash3_64_official_vectors_and_chained_seed(self) -> None:
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE hash_inputs (value VARCHAR(20)) DUPLICATE KEY(value)")
        self.session.execute("INSERT INTO hash_inputs VALUES ('hello')")
        self.assertEqual(self.session.execute(
            "SELECT MURMUR_HASH3_64(CAST(value AS VARCHAR)) FROM hash_inputs"
        ).rows, [(-3215607508166160593,)])
        self.assertEqual(self.session.execute(
            "SELECT MURMUR_HASH3_64('hello'), "
            "MURMUR_HASH3_64('hello', 'world'), "
            "MURMUR_HASH3_64('hello', 'world', '!'), "
            "MURMUR_HASH3_64(NULL)").rows,
            [(-3215607508166160593, 3583109472027628045,
              1887828212617890932, None)])
        self.assertEqual(self.session.execute(
            "SELECT MURMUR_HASH3_64('abcdefgh'), "
            "MURMUR_HASH3_64('abcdefghijklmnop')").rows,
            [(4861647679510858779, -8098606257746930513)])

    def test_murmur_hash3_64_propagates_null_arguments(self) -> None:
        self.assertEqual(self.session.execute(
            "SELECT MURMUR_HASH3_64('hello', NULL), "
            "MURMUR_HASH3_64(NULL, 'world')").rows,
            [(None, None)])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
