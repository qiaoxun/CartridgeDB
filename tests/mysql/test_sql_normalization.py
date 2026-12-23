from __future__ import annotations

import sqlite3
import unittest

from server.mysql.sql import (
    MySQLError,
    Session,
    normalize_statement,
    param_count,
    translate,
)


class StatementNormalizationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.session = Session(
            self.conn, database="demo", user="root", server_version="8.0",
            connection_id=1,
        )

    def tearDown(self) -> None:
        self.conn.close()

    def test_leading_comments_are_removed_before_all_statement_parsers(self) -> None:
        self.session.execute("\n-- create\n# still create\n/* create */\nCREATE TABLE t(id INT)")
        self.session.execute("/* insert */ INSERT INTO t VALUES (1)")
        self.session.execute("-- alter\nALTER TABLE t ADD COLUMN value INT")
        self.session.execute("# set\nSET autocommit=1")
        self.assertEqual(self.session.execute("/* show */ SHOW TABLES").rows, [["t"]])

    def test_leading_comments_do_not_change_prepared_parameter_order(self) -> None:
        sql = "-- ? ignored\n/* ? ignored */ INSERT INTO t VALUES (?, '?', ?)-- ? ignored"
        self.assertEqual(param_count(sql), 2)
        self.assertEqual(normalize_statement(sql), "INSERT INTO t VALUES (?, '?', ?)-- ? ignored")

    def test_dash_dash_without_a_whitespace_follower_is_sql_not_a_comment(self) -> None:
        self.assertEqual(self.session.execute("SELECT 1--2").rows, [(3,)])
        with self.assertRaises(MySQLError) as raised:
            self.session.execute("--not-a-comment\nSELECT 1")
        self.assertEqual(raised.exception.code, 1064)

    def test_version_comments_respect_an_optional_version_gate(self) -> None:
        self.assertEqual(normalize_statement("/*!40101 SELECT ? */", 50700),
                         "/*!40101 SELECT ? */")
        self.assertEqual(param_count("/*!40101 SELECT '?' */", 50700), 0)
        self.assertEqual(translate("/*!40101 SELECT '?' */", self.session),
                         "SELECT '?'")
        self.assertEqual(param_count("/*!40101 SELECT ? */", 50700), 1)
        self.assertEqual(normalize_statement("/*!99999 SELECT ? */", 80000), "")
        self.assertEqual(param_count("/*!99999 SELECT ? */", 80000), 0)
        self.assertEqual(param_count("SELECT /*!99999 ? */ ?", 80000), 1)
        self.assertEqual(self.session.execute("SELECT /*!99999 8 */ 1").rows, [(1,)])
        for sql in ("/*!40101 SELECT 1", "SELECT 1 /*!40101",
                    "/*!40101 SELECT /* nested */"):
            with self.subTest(sql=sql), self.assertRaisesRegex(
                    MySQLError, "unterminated block comment"):
                normalize_statement(sql, 80000)

    def test_double_quoted_backslash_escapes_protect_parameters(self) -> None:
        sql = 'SELECT "escaped \\"?" AS literal, ? AS bound'
        self.assertEqual(param_count(sql), 1)
        self.assertEqual(translate(sql, self.session),
                         'SELECT "escaped \\"?" AS literal, ? AS bound')

    def test_cr_and_crlf_terminate_leading_line_comments(self) -> None:
        self.assertEqual(normalize_statement("-- comment\rSELECT ?"), "SELECT ?")
        self.assertEqual(normalize_statement("# comment\r\nSELECT ?"), "SELECT ?")
        self.assertEqual(param_count("-- ?\rSELECT ?"), 1)
        self.assertEqual(param_count("# ?\r\nSELECT ?"), 1)

    def test_dash_runs_are_lexicalized_as_operators(self) -> None:
        self.assertEqual(self.session.execute("SELECT 1---2").rows, [(-1,)])
        self.assertEqual(self.session.execute("SELECT 1----2").rows, [(3,)])

    def test_unterminated_and_comment_only_sql_are_rejected_or_empty(self) -> None:
        with self.assertRaisesRegex(MySQLError, "unterminated block comment"):
            normalize_statement("/* never closes")
        self.assertEqual(normalize_statement(" -- only\n # only\n /* only */ \t"), "")
        self.assertEqual(self.session.execute(" -- only\n /* only */ ").rows, [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
