from __future__ import annotations

import sqlite3
import unittest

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

    def test_unknown_and_unrepresentable_numeric_types_are_rejected(self) -> None:
        for type_name in ("MADEUP", "LARGEINT", "BIGINT UNSIGNED"):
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

    def test_bitmap_and_hll_columns_are_rejected(self) -> None:
        for type_name in ("BITMAP", "HLL"):
            with self.subTest(type_name=type_name):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(
                        f"CREATE TABLE unsupported (id INT, state {type_name}) "
                        "DUPLICATE KEY(id)")
                self.assertEqual(raised.exception.code, 1235)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
