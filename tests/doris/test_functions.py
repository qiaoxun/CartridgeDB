from __future__ import annotations

import sqlite3
import unittest
from unittest import mock

from server.doris.session import DorisSession
from server.doris.sql import DorisError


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
        # D-b I：`||` 改为逻辑或后，嵌入 NUL 的字节数统计改用 CONCAT
        # （真实 Doris 的 `||` 不做字符串拼接）。
        self.assertEqual(self.session.execute(
            "SELECT LENGTH('é🙂'), LENGTH(CONCAT('a', char(0), 'b')), "
            "LENGTH(x'c3a9ff'), LENGTH(NULL)").rows,
            [(6, 3, 3, None)])
        # `||` 逻辑或：非布尔词两侧为 NULL。
        self.assertEqual(self.session.execute(
            "SELECT 'a' || char(0) || 'b'").rows, [(None,)])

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

    def test_bitmap_agg_serializes_sorted_unique_signed_64_bit_ids(self) -> None:
        result = self.session.execute(
            "SELECT BITMAP_AGG(id) AS bm FROM "
            "(SELECT 3 AS id UNION ALL SELECT 1 UNION ALL SELECT 3)")
        bitmap = result.rows[0][0]
        self.assertIsInstance(bitmap, bytes)
        self.assertEqual(bitmap, b"SABM1\x00\x00\x00\x02" + (1).to_bytes(8, "big")
                         + (3).to_bytes(8, "big"))
        self.assertEqual(self.session.execute(
            "SELECT BITMAP_CONTAINS(?, 1), BITMAP_CONTAINS(?, 2), "
            "BITMAP_CONTAINS(?, NULL)", parameters=(bitmap, bitmap, bitmap)).rows,
            [(1, 0, None)])

    def test_bitmap_aggregate_enforces_entry_limit(self) -> None:
        from server.doris import functions

        with mock.patch.object(functions, "_BITMAP_AGGREGATE_MAX_ENTRIES", 2), self.assertRaisesRegex(
                Exception, "无效的本地 BITMAP"):
            self.session.execute(
                "SELECT BITMAP_AGG(id) FROM "
                "(SELECT 1 AS id UNION ALL SELECT 2 UNION ALL SELECT 3)")

    def test_bitmap_contains_rejects_canonical_bitmap_over_local_entry_limit(self) -> None:
        from server.doris.functions import _BITMAP_AGGREGATE_MAX_ENTRIES

        count = _BITMAP_AGGREGATE_MAX_ENTRIES + 1
        bitmap = b"SABM1" + count.to_bytes(4, "big") + b"".join(
            value.to_bytes(8, "big") for value in range(count))

        with self.assertRaises(DorisError) as raised:
            self.session.execute("SELECT BITMAP_CONTAINS(?, 0)", parameters=(bitmap,))

        self.assertEqual(raised.exception.code, 1105)
        self.assertIn("无效的本地 BITMAP 序列化", str(raised.exception))

    def test_bitmap_aggregate_and_contains_null_invalid_and_corrupt_values(self) -> None:
        self.assertEqual(self.session.execute(
            "SELECT BITMAP_AGG(id) FROM (SELECT NULL AS id UNION ALL SELECT NULL)").rows,
            [(None,)])
        self.assertEqual(self.session.execute(
            "SELECT BITMAP_CONTAINS(NULL, 1)").rows, [(None,)])
        for statement in (
                "SELECT BITMAP_AGG(-1)", "SELECT BITMAP_AGG(1.5)",
                "SELECT BITMAP_CONTAINS(x'5341424d3100000001', 1)",
                "SELECT BITMAP_CONTAINS(x'00', 1)",
                "SELECT BITMAP_CONTAINS(x'5341424d3100000000', -1)"):
            with self.subTest(statement=statement), self.assertRaisesRegex(
                    Exception, "无效的本地 BITMAP"):
                self.session.execute(statement)

    def test_bitmap_contains_accepts_ascii_integer_strings_and_rejects_non_integers(self) -> None:
        self.assertEqual(
            self.session.execute(
                "SELECT BITMAP_CONTAINS(BITMAP_AGG(id), '2'), "
                "BITMAP_CONTAINS(BITMAP_AGG(id), '9') "
                "FROM (SELECT 1 AS id UNION ALL SELECT 2)").rows,
            [(1, 0)])
        for bad in ("'1.5'", "'-1'", "' 1'", "'abc'", "'١'"):
            with self.subTest(bad=bad), self.assertRaisesRegex(
                    Exception, "无效的本地 BITMAP"):
                self.session.execute(
                    f"SELECT BITMAP_CONTAINS(x'5341424d3100000000', {bad})")

    def test_greatest_handles_types_null_propagation_and_single_arg(self) -> None:
        result = self.session.execute(
            "SELECT GREATEST(1, 5, 3), GREATEST(1.5, 2.7, 0.2), "
            "GREATEST('apple', 'pear', 'banana'), GREATEST(1, 2.5), "
            "GREATEST(5, 2.5), GREATEST(42), GREATEST(1, NULL, 3), "
            "GREATEST(NULL), GREATEST(10, '2'), GREATEST('a', 1)")
        row = result.rows[0]
        self.assertEqual(row, (5, 2.7, "pear", 2.5, 5, 42, None, None, 10, "a"))
        self.assertIs(type(row[3]), float)
        self.assertIs(type(row[4]), int)
        self.assertIs(type(row[8]), int)
        self.assertIs(type(row[9]), str)
        self.assertEqual(self.session.execute("SELECT GREATEST()").rows, [(None,)])

    def test_aggregate_steps_never_raise_for_stored_values(self) -> None:
        """D-b5 G（硬性不变量 3）：聚合 step/finish 对任意已存储值
        （文本、字节串、inf/nan 词、超大整数、NULL）不抛异常——解析失败
        按 NULL 跳过（与真实 Doris 的 cast 失败行为一致）。"""
        from server.doris.session import _DecimalSum

        self.conn.execute("CREATE TABLE v (x)")
        for value in ("'abc'", "NULL", "'NaN'", "'1e400'", "x''",
                      "12345", "'9007199254740993'"):
            self.conn.execute(f"INSERT INTO v VALUES ({value})")
        for function in ("DORIS_DBL_SUM", "DORIS_DBL_AVG", "DORIS_DBL_MIN",
                         "DORIS_DBL_MAX", "DORIS_WRAP_SUM",
                         "DORIS_INT_SUM", "DORIS_DECIMAL_SUM",
                         "DORIS_DECIMAL_AVG", "SUM", "AVG", "MIN", "MAX",
                         "COUNT"):
            # 任何聚合对任意已存储值都必须返回（不抛异常）。
            result = self.conn.execute(
                f"SELECT {function}(x) FROM v").fetchone()
            self.assertIsNotNone(result)
        # 类级直测：_DecimalSum 的 step 对任意值不抛异常。
        aggregate = _DecimalSum()
        for value in ("abc", b"abc", "", " 7 ", "1e400", "NaN", "Infinity",
                      10 ** 40, -(10 ** 40), None, True, False):
            aggregate.step(value)
            aggregate.finalize()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
