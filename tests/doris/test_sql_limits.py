from __future__ import annotations

import sqlite3
import tracemalloc
import unittest
from unittest import mock

from server.doris.session import MAX_SQLITE_VALUE_BYTES, DorisError, DorisSession
from server.doris.sql import (
    MAX_SQL_NESTING,
    MAX_SQL_TOKENS,
    _fetch_rows,
    _rewrite_decimal_comparison_literals,
    _tokens,
    _value_size,
)


class _SliceTrackingString(str):
    def __new__(cls, value: str):
        text = super().__new__(cls, value)
        text.max_slice = 0
        return text

    def __getitem__(self, key):
        result = super().__getitem__(key)
        if isinstance(key, slice):
            self.max_slice = max(self.max_slice, len(result))
        return result


class _IndexTrackingString(str):
    def __new__(cls, value: str):
        text = super().__new__(cls, value)
        text.index_reads = 0
        return text

    def __getitem__(self, key):
        if isinstance(key, int):
            self.index_reads += 1
        return super().__getitem__(key)


class _IncrementalCursor:
    def __init__(self, rows: list[tuple]) -> None:
        self.rows = iter(rows)
        self.fetched = 0

    def fetchone(self):
        row = next(self.rows, None)
        if row is not None:
            self.fetched += 1
        return row

    def fetchmany(self, _size: int):
        raise AssertionError("bounded result reads must not fetch batches")


class DorisSQLLimitTest(unittest.TestCase):
    def test_excessive_sql_nesting_is_rejected(self) -> None:
        connection = sqlite3.connect(":memory:", isolation_level=None)
        session = DorisSession(connection)
        depth = MAX_SQL_NESTING + 1
        try:
            allowed = session.execute(
                "SELECT " + "(" * MAX_SQL_NESTING + "1" + ")" * MAX_SQL_NESTING,
                timeout=None)
            self.assertEqual(allowed.rows, [(1,)])
            query = "SELECT " + "SUM(" * depth + "1" + ")" * depth
            with self.assertRaises(DorisError) as raised:
                session.execute(query, timeout=None)
            self.assertEqual(raised.exception.code, 1235)

            untrusted = _IndexTrackingString("(" * 1_000_000)
            with self.assertRaises(DorisError):
                _tokens(untrusted)
            self.assertEqual(untrusted.index_reads, MAX_SQL_NESTING + 1)

            token_heavy = _IndexTrackingString("," * (MAX_SQL_TOKENS + 100))
            with self.assertRaises(DorisError):
                _tokens(token_heavy)
            self.assertEqual(token_heavy.index_reads, MAX_SQL_TOKENS + 1)
        finally:
            session.close()

    def test_large_unicode_literal_lexing_has_bounded_peak_memory(self) -> None:
        literal = "'" + "界" * 300_000 + "'"
        tracemalloc.start()
        try:
            tokens = _tokens(literal)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(tokens[0].value, literal[1:-1])
        self.assertLess(peak, len(literal.encode("utf-8")) * 16)

        escaped_literal = "'" + r"\n" * 100_000 + "'"
        tracemalloc.start()
        try:
            escaped_tokens = _tokens(escaped_literal)
            _, escaped_peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(escaped_tokens[0].value, "\n" * 100_000)
        self.assertLess(escaped_peak, len(escaped_literal) * 4)

    def test_mysql_string_escapes_do_not_unescape_identifiers(self) -> None:
        string = _tokens(r"'a\nb\tc\r\0\Z\\\'\"\%\_ \q'")[0]
        self.assertEqual(string.value, "a\nb\tc\r\0\x1a\\'\"%_ q")
        backtick_identifier = _tokens(r"`a\nb`")[0]
        double_quote_identifier = _tokens(r'"a\nb"')[0]
        self.assertEqual(backtick_identifier.value, r"a\nb")
        self.assertEqual(double_quote_identifier.value, r"a\nb")

        connection = sqlite3.connect(":memory:", isolation_level=None)
        session = DorisSession(connection)
        try:
            result = session.execute(r"SELECT 'a\nb' AS escaped", timeout=None)
            self.assertEqual(result.rows, [("a\nb",)])
            multiple = session.execute(
                r"SELECT 'a\n' AS first, 'b\t' AS second", timeout=None)
            self.assertEqual(multiple.rows, [("a\n", "b\t")])
            session.execute("CREATE DATABASE literal_test")
            session.use_database("literal_test")
            session.execute(
                "CREATE TABLE literal_values (payload VARCHAR(20)) "
                "DUPLICATE KEY(payload)")
            session.execute(r"INSERT INTO literal_values VALUES ('c\t\0d')")
            session.execute(r"INSERT INTO literal_values VALUES ('tail\\')")
            stored = session.execute(
                "SELECT payload FROM literal_values ORDER BY payload", timeout=None)
            self.assertEqual(stored.rows, [("c\t\0d",), ("tail\\",)])
            for pattern in (r"a\%b", r"a\\%b", r"a\_b", r"a\\_b"):
                with self.subTest(pattern=pattern), self.assertRaises(DorisError):
                    session.execute(
                        f"SELECT 'a%b' LIKE '{pattern}'", timeout=None)
            with self.assertRaises(DorisError):
                session.execute(
                    r"SELECT 'a%b' LIKE LOWER('a\\%b')", timeout=None)
            with self.assertRaises(DorisError):
                session.execute(
                    "SELECT payload LIKE payload FROM literal_values", timeout=None)
            session.execute(
                r"CREATE TABLE quoted_names (`ends\` VARCHAR(10), id INT) "
                "DUPLICATE KEY(id)")
            record = session.table_record("literal_test", "quoted_names")
            self.assertEqual([column["name"] for column in record["columns"]],
                             ["ends\\", "id"])
        finally:
            session.close()

    def test_decimal_rewrite_bounds_repeated_suffix_scans(self) -> None:
        connection = sqlite3.connect(":memory:", isolation_level=None)
        session = DorisSession(connection)
        try:
            session.execute("CREATE DATABASE scan_budget")
            session.use_database("scan_budget")
            session.execute(
                "CREATE TABLE amount_values (amount DECIMAL(10,2)) "
                "DUPLICATE KEY(amount)")
            query = ("SELECT " + ", ".join(["SUM(amount) = 1"] * 20)
                     + " " * 500_000 + " FROM amount_values")
            self.assertLess(len(query), 1024 * 1024)
            with self.assertRaises(DorisError) as raised:
                session.execute(query, timeout=None)
            self.assertEqual(raised.exception.code, 1235)

            left_result = session.execute(
                "SELECT " + " " * 80_000 + "100 < SUM(amount) FROM amount_values",
                timeout=None)
            self.assertEqual(left_result.rows, [(None,)])
        finally:
            session.close()

    def test_decimal_rewrite_work_budget_boundary(self) -> None:
        statement = (
            "SELECT DORIS_DECIMAL_SUM(amount) COLLATE DORIS_DECIMAL > 1" + " " * 8)
        work = len(statement) - statement.index("1", statement.index(">"))
        with mock.patch("server.doris.sql.MAX_DECIMAL_REWRITE_WORK_CHARS", work):
            rewritten = _rewrite_decimal_comparison_literals(statement)
        self.assertIn("> '1'", rewritten)
        with mock.patch("server.doris.sql.MAX_DECIMAL_REWRITE_WORK_CHARS", work - 1), \
                self.assertRaises(DorisError) as raised:
            _rewrite_decimal_comparison_literals(statement)
        self.assertEqual(raised.exception.code, 1235)

    def test_small_result_budget_does_not_limit_sql_intermediates(self) -> None:
        connection = sqlite3.connect(":memory:", isolation_level=None)
        session = DorisSession(connection)
        try:
            result = session.execute(
                "SELECT substr(hex(randomblob(1024)), 1, 1)",
                max_bytes=1024, timeout=None)
            self.assertEqual(len(result.rows), 1)
            self.assertEqual(len(result.rows[0][0]), 1)
        finally:
            session.close()

    def test_computed_projection_column_budget_is_four(self) -> None:
        connection = sqlite3.connect(":memory:", isolation_level=None)
        session = DorisSession(connection)
        try:
            allowed = session.execute(
                "SELECT abs(1), abs(2), abs(3), abs(4)",
                max_bytes=1024, timeout=None)
            self.assertEqual(allowed.rows, [(1, 2, 3, 4)])
            with self.assertRaises(DorisError) as raised:
                session.execute(
                    "SELECT abs(1), abs(2), abs(3), abs(4), abs(5)",
                    max_bytes=1024, timeout=None)
            self.assertEqual(raised.exception.code, 1235)
            with self.assertRaises(DorisError) as raised:
                session.execute(
                    "SELECT TRUE, FALSE, CURRENT_DATE, CURRENT_TIME, CURRENT_TIMESTAMP",
                    max_bytes=1024, timeout=None)
            self.assertEqual(raised.exception.code, 1235)
        finally:
            session.close()

    def test_wide_computed_projection_is_rejected_before_evaluation(self) -> None:
        connection = sqlite3.connect(":memory:", isolation_level=None)
        session = DorisSession(connection)
        calls = 0

        def large_value() -> bytes:
            nonlocal calls
            calls += 1
            return bytes(65_536)

        connection.create_function("large_value", 0, large_value)
        query = "SELECT " + ", ".join(["large_value()"] * 9)
        try:
            with self.assertRaises(DorisError) as raised:
                session.execute(query, max_bytes=1024, timeout=None)
            self.assertEqual(raised.exception.code, 1235)
            self.assertEqual(calls, 0)
        finally:
            session.close()

    def test_moderate_projected_cells_fit_the_response_budget(self) -> None:
        connection = sqlite3.connect(":memory:", isolation_level=None)
        session = DorisSession(connection)
        try:
            session.execute("CREATE DATABASE budget")
            session.execute("USE budget")
            left_value = "a" * 500
            right_value = "b" * 10
            session.execute(
                "CREATE TABLE moderate_values (left_value VARCHAR(500), "
                "right_value VARCHAR(500)) DUPLICATE KEY(left_value)")
            session.execute(
                f"INSERT INTO moderate_values VALUES ('{left_value}', '{right_value}')")
            result = session.execute(
                "SELECT left_value, right_value FROM moderate_values",
                max_bytes=1024, timeout=None)
            self.assertEqual(result.rows, [(left_value, right_value)])
            self.assertFalse(result.truncated)
        finally:
            session.close()

    def test_wide_direct_projection_keeps_uneven_rows_that_fit(self) -> None:
        connection = sqlite3.connect(":memory:", isolation_level=None)
        session = DorisSession(connection)
        try:
            session.execute("CREATE DATABASE budget")
            session.execute("USE budget")
            columns = ", ".join(f"_c{index} VARCHAR(500)" for index in range(9))
            session.execute(
                f"CREATE TABLE wide_values ({columns}) DUPLICATE KEY(_c0)")
            values = ["a" * 500, "b" * 10, *([None] * 7)]
            literals = ", ".join(
                "NULL" if value is None else f"'{value}'" for value in values)
            session.execute(f"INSERT INTO wide_values VALUES ({literals})")

            result = session.execute(
                "SELECT * FROM wide_values", max_bytes=1024, timeout=None)

            self.assertEqual(result.rows, [tuple(values)])
            self.assertFalse(result.truncated)
            selected = session.execute(
                "SELECT _c0, _c1, _c2, _c3, _c4 FROM wide_values",
                max_bytes=1024, timeout=None)
            self.assertEqual(selected.rows, [tuple(values[:5])])
        finally:
            session.close()

    def test_small_projection_can_filter_on_a_larger_value(self) -> None:
        connection = sqlite3.connect(":memory:", isolation_level=None)
        session = DorisSession(connection)
        try:
            session.execute("CREATE DATABASE filtering")
            session.execute("USE filtering")
            session.execute(
                "CREATE TABLE filter_values (id INT, payload VARCHAR(5000)) "
                "DUPLICATE KEY(id)")
            payload = "x" * 2048
            session.execute(f"INSERT INTO filter_values VALUES (1, '{payload}')")
            result = session.execute(
                f"SELECT id FROM filter_values WHERE payload = '{payload}'",
                max_bytes=1024, timeout=None)
            self.assertEqual(result.rows, [(1,)])
        finally:
            session.close()

    def test_response_budget_truncates_wide_direct_rows(self) -> None:
        connection = sqlite3.connect(":memory:", isolation_level=None)
        session = DorisSession(connection)
        try:
            session.execute("CREATE DATABASE budget")
            session.execute("USE budget")
            session.execute(
                "CREATE TABLE wide_values (left_value VARCHAR(70000), "
                "right_value VARCHAR(70000), third_value VARCHAR(1)) "
                "DUPLICATE KEY(left_value)")
            payload = "x" * 65_536
            session.execute(
                f"INSERT INTO wide_values VALUES ('{payload}', '{payload}', 'z')")
            result = session.execute(
                "SELECT left_value, right_value FROM wide_values",
                max_bytes=1024, timeout=None)
            self.assertEqual(result.rows, [])
            self.assertTrue(result.truncated)
            repeated = "SELECT " + ", ".join(["left_value"] * 5)
            with self.assertRaises(DorisError) as raised:
                session.execute(
                    repeated + " FROM wide_values",
                    max_bytes=1024, timeout=None)
            self.assertEqual(raised.exception.code, 1235)
            mixed_qualification = (
                "SELECT left_value, source.left_value, "
                "right_value, source.right_value, "
                "third_value, source.third_value FROM wide_values AS source")
            with self.assertRaises(DorisError) as raised:
                session.execute(mixed_qualification, max_bytes=1024, timeout=None)
            self.assertEqual(raised.exception.code, 1235)
            self.assertEqual(
                connection.getlimit(sqlite3.SQLITE_LIMIT_LENGTH),
                MAX_SQLITE_VALUE_BYTES)
            self.assertEqual(
                session.execute("SELECT 1", max_bytes=1024, timeout=None).rows,
                [(1,)])
        finally:
            session.close()

    def test_utf8_byte_count_uses_bounded_temporary_chunks(self) -> None:
        value = _SliceTrackingString("界" * 10_000)

        self.assertEqual(_value_size(value), 30_009)
        self.assertGreater(value.max_slice, 0)
        self.assertLessEqual(value.max_slice, 8192)

    def test_bounded_nested_results_keep_row_byte_and_deadline_limits(self) -> None:
        connection = sqlite3.connect(":memory:", isolation_level=None)
        session = DorisSession(connection)
        try:
            session.execute("CREATE DATABASE nested_budget")
            session.execute("USE nested_budget")
            session.execute("CREATE TABLE values_table (id INT) DUPLICATE KEY(id)")
            session.execute("INSERT INTO values_table VALUES (1), (2), (3)")
            query = (
                "SELECT derived.id FROM "
                "(SELECT id FROM values_table ORDER BY id) AS derived")

            by_rows = session.execute(query, max_rows=1, timeout=None)
            self.assertEqual(by_rows.rows, [(1,)])
            self.assertTrue(by_rows.truncated)

            by_bytes = session.execute(query, max_bytes=10, timeout=None)
            self.assertEqual(by_bytes.rows, [(1,)])
            self.assertTrue(by_bytes.truncated)

            compound = (
                "SELECT id FROM values_table UNION ALL "
                "SELECT id FROM values_table ORDER BY id")
            compound_by_rows = session.execute(
                compound, max_rows=1, timeout=None)
            self.assertEqual(compound_by_rows.rows, [(1,)])
            self.assertTrue(compound_by_rows.truncated)
            compound_by_bytes = session.execute(
                compound, max_bytes=10, timeout=None)
            self.assertEqual(compound_by_bytes.rows, [(1,)])
            self.assertTrue(compound_by_bytes.truncated)

            session.execute(
                "CREATE TABLE slow_values (id INT) DUPLICATE KEY(id)")
            physical = session.catalog.table("nested_budget", "slow_values")["physical"]
            connection.executemany(
                f'INSERT INTO "{physical}" VALUES (?)',
                ((value,) for value in range(1000)))
            expensive = (
                "SELECT left_side.id FROM slow_values AS left_side "
                "CROSS JOIN slow_values AS right_side UNION SELECT -1")
            with self.assertRaises(DorisError) as timed_out:
                session.execute(expensive, timeout=0.0)
            self.assertEqual(timed_out.exception.code, 3024)
        finally:
            session.close()

    def test_byte_limit_stops_after_the_first_oversized_row(self) -> None:
        cursor = _IncrementalCursor([("large value",), ("not fetched",)])

        rows, truncated = _fetch_rows(cursor, max_rows=10, max_bytes=4)

        self.assertEqual(rows, [])
        self.assertTrue(truncated)
        self.assertEqual(cursor.fetched, 1)

    def test_byte_limit_truncates_after_already_read_rows(self) -> None:
        cursor = _IncrementalCursor([("first",), ("a much longer second row",)])

        rows, truncated = _fetch_rows(cursor, max_rows=10, max_bytes=20)

        self.assertEqual(rows, [("first",)])
        self.assertTrue(truncated)

    def test_row_limit_fetches_only_one_row_ahead_to_detect_truncation(self) -> None:
        cursor = _IncrementalCursor([("first",), ("second",), ("third",)])

        rows, truncated = _fetch_rows(cursor, max_rows=1, max_bytes=100)

        self.assertEqual(rows, [("first",)])
        self.assertTrue(truncated)
        self.assertEqual(cursor.fetched, 2)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
