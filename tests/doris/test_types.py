from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from server.doris.session import DorisError, DorisSession
from server.doris.sql import _rewrite_decimal_comparison_literals


class DorisTypeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.session = DorisSession(self.conn)
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE typed_values ("
            "id BIGINT, values_array ARRAY<INT>, attributes MAP<STRING, INT>, "
            "profile STRUCT<name: STRING, age: INT>, document JSON) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO typed_values VALUES "
            "(1, '[10,20]', '{\"x\":3}', '{\"name\":\"beam\",\"age\":14}', "
            "'{\"score\":9,\"items\":[5,6]}')")

    def tearDown(self) -> None:
        self.conn.close()

    def test_complex_values_round_trip_as_json_text(self) -> None:
        result = self.session.execute(
            "SELECT values_array, attributes, profile, document FROM typed_values")
        self.assertEqual(result.rows, [
            ("[10,20]", '{"x":3}', '{"name":"beam","age":14}',
             '{"score":9,"items":[5,6]}')])

    def test_array_indexing_contains_and_size(self) -> None:
        result = self.session.execute(
            "SELECT values_array[1], values_array[0], "
            "array_contains(values_array, 20), size(values_array) FROM typed_values")
        self.assertEqual(result.rows, [(10, None, 1, 2)])

    def test_array_index_rejects_non_ascii_and_overlong_digits(self) -> None:
        for index in ("²", "9" * 1000, "not_an_index"):
            with self.subTest(index=index[:12]):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(
                        f"SELECT values_array[{index}] FROM typed_values")
                self.assertEqual(raised.exception.code, 1235)

    def test_map_and_struct_field_access(self) -> None:
        result = self.session.execute(
            "SELECT attributes['x'], profile.name, profile.age FROM typed_values")
        self.assertEqual(result.rows, [(3, "beam", 14)])
        qualified = self.session.execute(
            "SELECT typed_values.values_array[1], typed_values.profile.name "
            "FROM typed_values")
        self.assertEqual(qualified.rows, [(10, "beam")])
        fully_qualified = self.session.execute(
            "SELECT analytics.typed_values.id, "
            "analytics.typed_values.values_array[1], "
            "analytics.typed_values.profile.name "
            "FROM analytics.typed_values")
        self.assertEqual(fully_qualified.rows, [(1, 10, "beam")])
        self.session.execute(
            "CREATE TABLE keyed_attributes (id INT, attributes MAP<STRING, INT>) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO keyed_attributes VALUES (1, '{\"x-y\":11}')")
        keyed = self.session.execute(
            "SELECT attributes['x-y'] FROM keyed_attributes")
        self.assertEqual(keyed.rows, [(11,)])
        self.session.execute(
            "INSERT INTO keyed_attributes VALUES (2, '{\"a]b\":12}')")
        bracket_key = self.session.execute(
            "SELECT attributes['a]b'] FROM keyed_attributes WHERE id = 2")
        self.assertEqual(bracket_key.rows, [(12,)])
        self.session.execute(
            'CREATE TABLE quoted_complex (id INT, `profile"x` '
            'STRUCT<name: STRING>) DUPLICATE KEY(id)')
        self.session.execute(
            "INSERT INTO quoted_complex VALUES (1, '{\"name\":\"safe\"}')")
        quoted = self.session.execute(
            'SELECT q.`profile"x`.name FROM quoted_complex AS q')
        self.assertEqual(quoted.rows, [("safe",)])

    def test_json_field_and_zero_based_array_access(self) -> None:
        result = self.session.execute(
            "SELECT json_extract(document, '$.score'), "
            "json_extract(document, '$.items[0]') FROM typed_values")
        self.assertEqual(result.rows, [(9, 5)])

    def test_decimal_values_and_aggregates_preserve_precision(self) -> None:
        self.session.execute(
            "CREATE TABLE precise (id INT, amount DECIMAL(38,20)) DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO precise VALUES "
            "(1, 0.10000000000000000001), (2, 0.20000000000000000001)")
        aggregates = self.session.execute(
            "SELECT SUM(amount), AVG(amount) FROM precise").rows[0]
        self.assertEqual(aggregates,
                         ("0.30000000000000000002", "0.15000000000000000001"))
        filtered = self.session.execute(
            "SELECT id FROM precise WHERE amount > 0.15 ORDER BY amount")
        self.assertEqual(filtered.rows, [(2,)])

    def test_decimal_declarations_outside_precision_limit_are_rejected(self) -> None:
        for type_name in ("DECIMAL(39,0)", "DECIMAL(9,10)"):
            with self.subTest(type_name=type_name):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(
                        f"CREATE TABLE unsupported (id INT, amount {type_name}) "
                        "DUPLICATE KEY(id)")
                self.assertEqual(raised.exception.code, 1235)

    def test_decimal_aggregates_keep_full_38_digit_precision(self) -> None:
        self.session.execute(
            "CREATE TABLE high_precision (id INT, amount DECIMAL(38,20)) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO high_precision VALUES "
            "(1, 123456789012345678.12345678901234567890)")
        result = self.session.execute(
            "SELECT SUM(amount), AVG(amount) FROM high_precision")
        self.assertEqual(result.rows, [(
            "123456789012345678.12345678901234567890",
            "123456789012345678.12345678901234567890")])

    def test_decimal_aggregate_comparisons_are_symmetric(self) -> None:
        self.session.execute(
            "CREATE TABLE comparison_amounts (id INT, amount DECIMAL(12,2)) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO comparison_amounts VALUES (1, 150.00)")
        result = self.session.execute(
            "SELECT 100 < SUM(amount), SUM(amount) > 100, "
            "200 < SUM(amount), SUM(amount) < 200, "
            "(200) < SUM(amount), SUM(amount) < (200), "
            "SUM(amount) <> 150, 150 <> SUM(amount), "
            "SUM(amount) != 150, 150 != SUM(amount), "
            "SUM(amount) <= 150, 150 >= SUM(amount), "
            "SUM(amount) >= 150, 150 <= SUM(amount), "
            "200 < (SUM(amount)), (SUM(amount)) < 200, "
            "200 /* note */ < SUM(amount), "
            "SUM(amount) < /* note */ 200 "
            "FROM comparison_amounts")
        self.assertEqual(
            result.rows,
            [(1, 1, 0, 1, 0, 1, 0, 0, 0, 0, 1, 1, 1, 1, 0, 1, 0, 1)])
        after_comma = self.session.execute(
            "SELECT 1, 200 < SUM(amount) FROM comparison_amounts")
        self.assertEqual(after_comma.rows, [(1, 0)])
        string_literals = self.session.execute(
            "SELECT SUM(amount) > '100.00', '100.00' < SUM(amount) "
            "FROM comparison_amounts")
        self.assertEqual(string_literals.rows, [(1, 1)])
        spaced_right = self.session.execute(
            "SELECT SUM(amount) > - 1, SUM(amount) < + 200 FROM comparison_amounts")
        self.assertEqual(spaced_right.rows, [(1, 1)])
        for query in (
                "SELECT 300 + 0 > SUM(amount) FROM comparison_amounts",
                "SELECT SUM(amount) < 200 + 0 FROM comparison_amounts"):
            with self.subTest(query=query):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(query)
                self.assertEqual(raised.exception.code, 1235)
        for query in (
                "SELECT ABS(SUM(amount)) > 100 FROM comparison_amounts",
                "SELECT 100 < ABS(SUM(amount)) FROM comparison_amounts"):
            with self.subTest(query=query):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(query)
                self.assertEqual(raised.exception.code, 1235)

        self.session.execute(
            "CREATE TABLE spaced_negative (amount DECIMAL(12,2)) "
            "DUPLICATE KEY(amount)")
        self.session.execute("INSERT INTO spaced_negative VALUES (-5.00)")
        spaced_sign = self.session.execute(
            "SELECT - 1 < SUM(amount) FROM spaced_negative")
        self.assertEqual(spaced_sign.rows, [(0,)])

    def test_decimal_aggregate_alias_does_not_shadow_source_column(self) -> None:
        self.session.execute(
            "CREATE TABLE alias_collision (category VARCHAR(12), "
            "amount DECIMAL(12,2), total DECIMAL(12,2)) DUPLICATE KEY(category)")
        self.session.execute(
            "INSERT INTO alias_collision VALUES "
            "('small_sum', 9.00, 100.00), ('large_sum', 20.00, 1.00)")
        result = self.session.execute(
            "SELECT category, SUM(amount) AS total FROM alias_collision "
            "GROUP BY category, total HAVING total > 10 ORDER BY category")
        self.assertEqual(result.rows, [("small_sum", "9.00")])

    def test_decimal_literal_rewrite_rejects_function_operand(self) -> None:
        statement = (
            "SELECT json_array(1, 200) < "
            "DORIS_DECIMAL_SUM(amount) COLLATE DORIS_DECIMAL")
        with self.assertRaises(DorisError) as raised:
            _rewrite_decimal_comparison_literals(statement)
        self.assertEqual(raised.exception.code, 1235)

    def test_decimal_aggregate_having_and_order_are_numeric(self) -> None:
        self.session.execute(
            "CREATE TABLE grouped_amounts (id INT, category VARCHAR(12), "
            "amount DECIMAL(30,2)) DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO grouped_amounts VALUES "
            "(1, 'small', 9.00), (2, 'large', 100.00), (3, 'middle', 20.00)")
        result = self.session.execute(
            "SELECT category, SUM(amount) AS total FROM grouped_amounts "
            "GROUP BY category HAVING SUM(amount) > 10 ORDER BY total DESC")
        self.assertEqual(result.rows, [("large", "100.00"), ("middle", "20.00")])
        alias_filtered = self.session.execute(
            "SELECT category, SUM(amount) AS total FROM grouped_amounts "
            "GROUP BY category HAVING total > 10 ORDER BY total DESC")
        self.assertEqual(
            alias_filtered.rows,
            [("large", "100.00"), ("middle", "20.00")])
        bare_alias_filtered = self.session.execute(
            "SELECT category, SUM(amount) total FROM grouped_amounts "
            "GROUP BY category HAVING total > 10 ORDER BY total DESC")
        self.assertEqual(
            bare_alias_filtered.rows,
            [("large", "100.00"), ("middle", "20.00")])
        with self.assertRaises(DorisError) as wrapped_alias:
            self.session.execute(
                "SELECT category, COALESCE(SUM(amount), 0) AS total "
                "FROM grouped_amounts GROUP BY category HAVING total > 10")
        self.assertEqual(wrapped_alias.exception.code, 1235)
        with self.assertRaises(DorisError) as wrapped_order:
            self.session.execute(
                "SELECT category, COALESCE(SUM(amount), 0) AS total "
                "FROM grouped_amounts GROUP BY category ORDER BY total DESC")
        self.assertEqual(wrapped_order.exception.code, 1235)

    def test_wider_type_declarations_preserve_metadata_across_reopen_and_alter(self) -> None:
        declarations = (
            "wide LARGEINT NOT NULL, payload JSONB, address4 IPV4, address6 IPV6, "
            "dynamic VARIANT, clock TIMEV2(6), d32 DECIMAL32(9,2), "
            "d64 DECIMAL64(18,4), d128 DECIMAL128(38,8), "
            "d256 DECIMAL256(70,10)")
        expected_types = [
            "LARGEINT", "JSONB", "IPV4", "IPV6", "VARIANT", "TIMEV2(6)",
            "DECIMAL32(9,2)", "DECIMAL64(18,4)", "DECIMAL128(38,8)",
            "DECIMAL256(76,10)"]
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "types.db"
            session = DorisSession(sqlite3.connect(database_path, isolation_level=None))
            session.execute("CREATE DATABASE analytics")
            session.execute("USE analytics")
            session.execute(
                f"CREATE TABLE declarations (id INT, {declarations}) "
                "DUPLICATE KEY(id)")
            session.execute(
                "ALTER TABLE declarations MODIFY COLUMN d256 DECIMAL256(76,10)")
            session.close()

            reopened = DorisSession(sqlite3.connect(database_path, isolation_level=None))
            reopened.execute("USE analytics")
            record = reopened.catalog.table("analytics", "declarations")
            self.assertIsNotNone(record)
            assert record is not None
            self.assertEqual([column["type"] for column in record["columns"][1:]],
                             [*expected_types[:-1], "DECIMAL256(76,10)"])
            self.assertFalse(record["columns"][1]["nullable"])
            self.assertEqual(
                [row[1] for row in reopened.execute("DESC declarations").rows[1:]],
                [*expected_types[:-1], "DECIMAL256(76,10)"])
            self.assertEqual(
                reopened.execute(
                    "SELECT COLUMN_TYPE, IS_NULLABLE FROM information_schema.columns "
                    "WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='declarations' "
                    "AND COLUMN_NAME='wide'").rows,
                [("LARGEINT", "NO")])
            reopened.execute(
                "INSERT INTO declarations (id, wide) VALUES "
                "(1, 170141183460469231731687303715884105727)")
            self.assertEqual(reopened.execute(
                "SELECT wide FROM declarations ORDER BY wide").rows,
                [("170141183460469231731687303715884105727",)])
            with self.assertRaises(DorisError):
                reopened.execute(
                    "INSERT INTO declarations (id, wide) VALUES "
                    "(2, '170141183460469231731687303715884105728')")
            reopened.execute("ALTER TABLE declarations ADD COLUMN extra IPV6")
            extra = reopened.catalog.table("analytics", "declarations")["columns"][-1]
            self.assertEqual(extra["type"], "IPV6")
            self.assertTrue(extra["nullable"])
            reopened.close()

    def test_wider_types_use_explicit_text_affinity_and_decimal_precision_limits(self) -> None:
        self.session.execute(
            "CREATE TABLE wider (id INT, large LARGEINT, jsonb JSONB, address IPV6, "
            "variant VARIANT, clock TIMEV2(3), small DECIMAL32(9,2), "
            "wide DECIMAL256(76,2)) DUPLICATE KEY(id)")
        record = self.session.catalog.table("analytics", "wider")
        assert record is not None
        actual = self.conn.execute(
            f"PRAGMA table_info(\"{record['physical']}\")").fetchall()
        self.assertEqual([row[2] for row in actual[1:]], ["TEXT"] * 7)
        physical_sql = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
            (record["physical"],)).fetchone()[0]
        self.assertEqual(physical_sql.count("COLLATE DORIS_DECIMAL"), 2)

        precise = "12345678901234567890123456789012345678901234567890123456789012345678901234.56"
        self.session.execute(
            "INSERT INTO wider (id, large, jsonb, address, variant, clock, small, wide) "
            "VALUES (1, '170141183460469231731687303715884105727', '{\"x\":1}', "
            "'2001:db8::1', '{\"a\":[1,2]}', '12:34:56.123', '9999999.99', "
            f"{precise})")
        self.assertEqual(self.session.execute(
            "SELECT large, jsonb, address, variant, clock, wide FROM wider").rows,
            [("170141183460469231731687303715884105727", '{"x":1}', "2001:db8::1",
              '{"a":[1,2]}', "12:34:56.123", precise)])
        self.assertEqual(self.session.execute("SELECT SUM(wide) FROM wider").rows,
                         [(precise,)])

        for declaration in (
                "DECIMAL32(10,2)", "DECIMAL64(19,2)", "DECIMAL128(39,2)",
                "DECIMAL256(77,2)", "DECIMAL32(9,10)", "TIMEV2(7)",
                f"DECIMAL256({'9' * 5000},0)", f"TIMEV2({'9' * 5000})"):
            with self.subTest(declaration=declaration):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(
                        f"CREATE TABLE invalid_type (id INT, value {declaration}) "
                        "DUPLICATE KEY(id)")
                self.assertEqual(raised.exception.code, 1235)

    def test_largeint_numeric_literals_are_preserved_and_range_checked(self) -> None:
        self.session.execute(
            "CREATE TABLE large_values (id INT, value LARGEINT) DUPLICATE KEY(id)")
        maximum = "170141183460469231731687303715884105727"
        minimum = "-170141183460469231731687303715884105728"
        self.session.execute(
            f"INSERT INTO large_values VALUES (1, {maximum}), (8, {minimum})")
        self.assertEqual(self.session.execute(
            "SELECT value FROM large_values WHERE id IN (1, 8) ORDER BY value").rows,
            [(minimum,), (maximum,)])
        self.session.execute("DELETE FROM large_values WHERE id = 8")
        self.assertEqual(self.session.execute(
            "SELECT value FROM large_values").rows, [(maximum,)])
        self.session.execute("INSERT INTO large_values VALUES (2, 2), (3, 10)")
        self.assertEqual(self.session.execute(
            "SELECT value FROM large_values ORDER BY value").rows,
            [("2",), ("10",), (maximum,)])
        self.assertEqual(self.session.execute(
            "SELECT value FROM large_values WHERE value > 2 ORDER BY value").rows,
            [("10",), (maximum,)])
        inserted_select = "170141183460469231731687303715884105726"
        self.session.execute(
            f"INSERT INTO large_values SELECT 4, {inserted_select}")
        updated = "170141183460469231731687303715884105725"
        self.session.execute(
            f"UPDATE large_values SET value = {updated} WHERE id = 2")
        self.assertEqual(self.session.execute(
            "SELECT value FROM large_values WHERE id IN (2, 4) ORDER BY value").rows,
            [(updated,), (inserted_select,)])

        invalid = "170141183460469231731687303715884105728"
        # 实测 19030（D-b5 g13 写入侧全口径）：字符串形式的越界 LARGEINT
        # 写入不报错、存 NULL；数值字面量越界是 FE 字面量错误（1105，
        # Can not create LargeIntLiteral by value）。
        self.session.execute(
            f"INSERT INTO large_values VALUES (40, '{invalid}')")
        self.session.execute(
            "INSERT INTO large_values VALUES (60, ?)", parameters=(invalid,))
        self.assertEqual(self.session.execute(
            "SELECT value FROM large_values WHERE id IN (40, 60) ORDER BY id").rows,
            [(None,), (None,)])
        with self.assertRaises(DorisError) as raised:
            self.session.execute(
                f"INSERT INTO large_values SELECT 5, {invalid}")
        self.assertEqual(raised.exception.code, 1105)
        with self.assertRaises(DorisError) as raised:
            self.session.execute(
                f"INSERT INTO large_values VALUES (7, {invalid})")
        self.assertEqual(raised.exception.code, 1105)
        # UPDATE 语句 compat 继续执行（真实 Doris 对 DUPLICATE KEY 表拒绝
        # UPDATE，登记例外 f）：越界字符串经写入侧强制存 NULL。
        self.session.execute(
            f"UPDATE large_values SET value = '{invalid}' WHERE id = 2")
        self.assertEqual(self.session.execute(
            "SELECT value FROM large_values WHERE id = 2").rows, [(None,)])

    def test_wider_type_prepared_result_inference(self) -> None:
        self.session.execute(
            "CREATE TABLE inferred (id INT, large LARGEINT, jsonb JSONB, "
            "clock TIMEV2(6), amount DECIMAL256(76,8)) DUPLICATE KEY(id)")
        from server.doris.sql import describe_select
        described = describe_select(
            self.session, "SELECT large, jsonb, clock, amount FROM inferred", 0)
        self.assertEqual(described.column_types,
                         ["LARGEINT", "JSONB", "TIMEV2(6)", "DECIMAL256(76,8)"])

    def test_exact_numeric_arithmetic_is_rejected_instead_of_rounded(self) -> None:
        self.session.execute(
            "CREATE TABLE exact_values (id INT, large_value LARGEINT, "
            "decimal_value DECIMAL256(76,20)) DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO exact_values VALUES "
            "(1, 170141183460469231731687303715884105727, "
            "123456789012345678901234567890.12345678901234567890)")
        for statement in (
            "SELECT decimal_value + 0 FROM exact_values WHERE id = 1",
            ("SELECT (analytics.exact_values.decimal_value) + 0 "
             "FROM analytics.exact_values WHERE id = 1"),
        ):
            with self.subTest(statement=statement):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(statement)
                self.assertEqual(raised.exception.code, 1235)
        # D-b2 实测（19030 协议原始文本）：LARGEINT 列与数值的 + - * % DIV
        # 是精确 int128 语义（170141183460469231731687303715884105727 + 1
        # -> …728 原样，超 int64 以文本返回），不再拒绝；仅 `/` 走 DOUBLE。
        with self.subTest(statement="SELECT large_value + 1 … (accepted)"):
            self.assertEqual(
                self.session.execute(
                    "SELECT large_value + 1 FROM exact_values WHERE id = 1").rows,
                [("170141183460469231731687303715884105728",)])
        with self.subTest(statement="SELECT large_value / 2 … (double)"):
            self.assertEqual(
                self.session.execute(
                    "SELECT large_value / 2 FROM exact_values WHERE id = 1").rows,
                [(8.507059173023462e+37,)])

    def test_unknown_and_unrepresentable_numeric_types_are_rejected(self) -> None:
        for type_name in ("MADEUP", "BIGINT UNSIGNED"):
            with self.subTest(type_name=type_name):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(
                        f"CREATE TABLE unsupported (id INT, value {type_name}) "
                        "DUPLICATE KEY(id)")
                self.assertEqual(raised.exception.code, 1235)

    def test_complex_types_cannot_be_duplicate_key_columns(self) -> None:
        with self.assertRaises(DorisError) as raised:
            self.session.execute(
                "CREATE TABLE invalid_key (id INT, values_array ARRAY<INT>) "
                "DUPLICATE KEY(values_array)")
        self.assertEqual(raised.exception.code, 1235)

    def test_bitmap_hll_and_quantile_state_columns_are_rejected(self) -> None:
        for type_name in ("HLL", "QUANTILE_STATE"):
            with self.subTest(type_name=type_name):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(
                        f"CREATE TABLE unsupported (id INT, state {type_name}) "
                        "DUPLICATE KEY(id)")
                self.assertEqual(raised.exception.code, 1235)

    def test_bitmap_columns_use_local_blob_storage_and_preserve_metadata(self) -> None:
        self.session.execute(
            "CREATE TABLE bitmap_values (id INT, members BITMAP) DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO bitmap_values SELECT 1, BITMAP_AGG(7)")
        self.assertEqual(self.session.execute("DESC bitmap_values").rows[1][1], "BITMAP")
        from server.doris.sql import describe_select
        self.assertEqual(describe_select(
            self.session, "SELECT members FROM bitmap_values", 0).column_types,
            ["BITMAP"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
