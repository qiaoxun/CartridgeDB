"""COM_STMT_PREPARE / EXECUTE 的二进制协议。"""
from __future__ import annotations

import unittest

from tests.mysql.helper import MyServer, QueryError


class PreparedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.server = MyServer(version="8.0")
        self.client = self.server.connect(database="demo")

    def tearDown(self) -> None:
        self.client.close()
        self.server.stop()

    def test_prepare_select_expressions(self) -> None:
        statement_id, params = self.client.prepare("SELECT ? + ?")
        self.assertEqual(params, 2)
        result = self.client.execute(statement_id, [2, 3])
        self.assertEqual(result.rows, [[5]])

    def test_prepare_insert_and_select(self) -> None:
        self.client.query(
            "CREATE TABLE t(id INT AUTO_INCREMENT PRIMARY KEY, name VARCHAR(32))")
        statement_id, params = self.client.prepare(
            "INSERT INTO t(name) VALUES (?)")
        self.assertEqual(params, 1)
        result = self.client.execute(statement_id, ["alice"])
        self.assertEqual(result.affected, 1)
        select_id, select_params = self.client.prepare(
            "SELECT id, name FROM t WHERE name = ?")
        self.assertEqual(select_params, 1)
        rows = self.client.execute(select_id, ["alice"]).rows
        self.assertEqual(rows, [[1, "alice"]])

    def test_comment_prefixed_prepare_preserves_parameter_count_and_order(self) -> None:
        self.client.query("-- schema\nCREATE TABLE t(value INT, label VARCHAR(16))")
        statement_id, params = self.client.prepare(
            "/* ignored ? */ INSERT INTO t VALUES (?, ?) -- ignored ?")
        self.assertEqual(params, 2)
        self.client.execute(statement_id, [7, "kept"])
        self.assertEqual(self.client.query("SELECT value, label FROM t").rows,
                         [["7", "kept"]])

    def test_prepare_null_parameter(self) -> None:
        statement_id, _ = self.client.prepare("SELECT ?")
        result = self.client.execute(statement_id, [None])
        self.assertEqual(result.rows, [[None]])

    def test_prepare_float_parameter(self) -> None:
        statement_id, _ = self.client.prepare("SELECT ? * 2")
        result = self.client.execute(statement_id, [1.5])
        self.assertEqual(result.rows, [[3.0]])

    def test_unknown_statement(self) -> None:
        with self.assertRaises(QueryError) as caught:
            self.client.execute(9999, [])
        self.assertEqual(caught.exception.code, 1243)

    def test_dash_dash_without_a_whitespace_follower_is_not_stripped(self) -> None:
        statement_id, params = self.client.prepare("SELECT 1--2")
        self.assertEqual(params, 0)
        self.assertEqual(self.client.execute(statement_id, []).rows, [[3]])
        invalid_id, invalid_params = self.client.prepare("--not-a-comment\nSELECT 1")
        self.assertEqual(invalid_params, 0)
        with self.assertRaises(QueryError) as raised:
            self.client.execute(invalid_id, [])
        self.assertEqual(raised.exception.code, 1064)

    def test_version_comment_prepared_statement_lexes_quoted_parameters(self) -> None:
        statement_id, params = self.client.prepare("/*!40101 SELECT '?' */")
        self.assertEqual(params, 0)
        self.assertEqual(self.client.execute(statement_id, []).rows, [["?"]])

    def test_version_comment_prepared_statement_counts_and_binds_parameter(self) -> None:
        statement_id, params = self.client.prepare("/*!40101 SELECT ? */")
        self.assertEqual(params, 1)
        self.assertEqual(self.client.execute(statement_id, [7]).rows, [[7]])

    def test_close_statement(self) -> None:
        statement_id, _ = self.client.prepare("SELECT 1")
        self.client.io.reset()
        self.client.io.write_packet(b"\x19" + statement_id.to_bytes(4, "little"))
        with self.assertRaises(QueryError):
            self.client.execute(statement_id, [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
