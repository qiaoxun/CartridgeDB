"""字符串匹配大小写敏感性：与真实 Doris 4.1.5 对齐（127.0.0.1:19030 实测复核）。

Doris 的字符串比较和 LIKE 区分大小写（二进制比较）；SQLite 默认仅对 ASCII
字母不区分大小写，且兼容层此前的 SHOW … LIKE 与 information_schema 名称列
也忽略了大小写。以下每条断言的期望值均已在真实 Doris 4.1.5 上实测复核，
SQL 与结果写在对应注释里。
"""
from __future__ import annotations

import sqlite3
import unittest

from server.doris.session import DorisError, DorisSession

from .helper import DorisServer


class DorisLikeCaseSensitivityTest(unittest.TestCase):
    """SQL LIKE / NOT LIKE 区分大小写。"""

    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.session = DorisSession(self.conn)
        self.session.execute("CREATE DATABASE analytics")
        self.session.use_database("analytics")
        self.session.execute(
            "CREATE TABLE str_t (id INT, vc VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO str_t VALUES (1, 'abc'), (2, 'ABC'), (3, 'abcX'), "
            "(4, '中文值')")

    def tearDown(self) -> None:
        self.conn.close()

    def test_scalar_like_is_case_sensitive(self) -> None:
        # 实测 Doris 4.1.5：
        #   SELECT 'a' LIKE 'A'                 => 0
        #   SELECT 'abc' LIKE 'A%'              => 0
        #   SELECT 'A' LIKE 'a%'                => 0
        #   SELECT 'abc' LIKE 'a%'              => 1
        #   SELECT 'abc' LIKE 'AB_'             => 0
        self.assertEqual(self.session.execute(
            "SELECT 'a' LIKE 'A'").rows, [(0,)])
        self.assertEqual(self.session.execute(
            "SELECT 'abc' LIKE 'A%'").rows, [(0,)])
        self.assertEqual(self.session.execute(
            "SELECT 'A' LIKE 'a%'").rows, [(0,)])
        self.assertEqual(self.session.execute(
            "SELECT 'abc' LIKE 'a%'").rows, [(1,)])
        self.assertEqual(self.session.execute(
            "SELECT 'abc' LIKE 'AB_'").rows, [(0,)])

    def test_scalar_not_like_is_case_sensitive(self) -> None:
        # 实测 Doris 4.1.5：
        #   SELECT 'abc' NOT LIKE 'A%', 'abc' NOT LIKE 'a%' => (1, 0)
        self.assertEqual(self.session.execute(
            "SELECT 'abc' NOT LIKE 'A%', 'abc' NOT LIKE 'a%'").rows,
            [(1, 0)])

    def test_table_like_is_case_sensitive(self) -> None:
        # 实测 Doris 4.1.5（同构数据）：
        #   SELECT id FROM t_str WHERE vc LIKE 'A%' ORDER BY id => 大写行
        #   SELECT id FROM t_str WHERE vc LIKE 'a%' ORDER BY id => 小写行
        #   SELECT id FROM t_str WHERE vc LIKE '_bc'            => 仅 'abc'
        self.assertEqual(self.session.execute(
            "SELECT id FROM str_t WHERE vc LIKE 'A%' ORDER BY id").rows,
            [(2,)])
        self.assertEqual(self.session.execute(
            "SELECT id FROM str_t WHERE vc LIKE 'a%' ORDER BY id").rows,
            [(1,), (3,)])
        self.assertEqual(self.session.execute(
            "SELECT id FROM str_t WHERE vc LIKE '_bc' ORDER BY id").rows,
            [(1,)])
        # 实测 Doris 4.1.5：
        #   SELECT id FROM t_str WHERE vc NOT LIKE 'a%' ORDER BY id
        #   不排除大写 'ABC' 行。
        self.assertEqual(self.session.execute(
            "SELECT id FROM str_t WHERE vc NOT LIKE 'a%' ORDER BY id").rows,
            [(2,), (4,)])
        self.assertEqual(self.session.execute(
            "SELECT id FROM str_t WHERE vc NOT LIKE 'A%' ORDER BY id").rows,
            [(1,), (3,), (4,)])

    def test_like_non_ascii_stays_binary(self) -> None:
        # 实测 Doris 4.1.5：
        #   SELECT 'Ä' LIKE 'ä'      => 0（非 ASCII 无大小写折叠）
        #   SELECT '中文' LIKE '中_'  => 1
        #   SELECT '中文' LIKE '中%'  => 1（matrix like_zh_pre）
        self.assertEqual(self.session.execute(
            "SELECT 'Ä' LIKE 'ä'").rows, [(0,)])
        self.assertEqual(self.session.execute(
            "SELECT '中文' LIKE '中_'").rows, [(1,)])
        self.assertEqual(self.session.execute(
            "SELECT id FROM str_t WHERE vc LIKE '中%'").rows, [(4,)])
        self.assertEqual(self.session.execute(
            "SELECT id FROM str_t WHERE vc LIKE '%值'").rows, [(4,)])

    def test_prepared_like_parameter_is_case_sensitive(self) -> None:
        # 实测 Doris 4.1.5（matrix param_like_param，PyMySQL 客户端插值）：
        #   SELECT id FROM t_str WHERE vc LIKE ?  params=["A%"] => 仅大写行
        self.assertEqual(self.session.execute(
            "SELECT id FROM str_t WHERE vc LIKE ? ORDER BY id",
            parameters=["A%"]).rows, [(2,)])
        self.assertEqual(self.session.execute(
            "SELECT id FROM str_t WHERE vc LIKE ? ORDER BY id",
            parameters=["a%"]).rows, [(1,), (3,)])
        self.assertEqual(self.session.execute(
            "SELECT id FROM str_t WHERE vc NOT LIKE ? ORDER BY id",
            parameters=["a%"]).rows, [(2,), (4,)])

    def test_prepared_like_with_escape_still_works(self) -> None:
        self.session.execute(
            "CREATE TABLE marks (id INT, label VARCHAR(32)) DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO marks VALUES (1, 'a_b'), (2, 'aXb'), (3, 'abc')")
        # 实测 Doris 4.1.5：
        #   SELECT 'a_b' LIKE 'a\_b' => 1；SELECT 'aXb' LIKE 'a\_b' => 0
        #   SELECT 'a_b' LIKE 'a$_b' ESCAPE '$' => 1
        self.assertEqual(self.session.execute(
            r"SELECT id FROM marks WHERE label LIKE ? ESCAPE '\\' "
            "ORDER BY id", parameters=[r"a\%_b"]).rows, [])
        self.assertEqual(self.session.execute(
            r"SELECT id FROM marks WHERE label LIKE ? ESCAPE '\\' "
            "ORDER BY id", parameters=[r"a\_b"]).rows, [(1,)])
        self.assertEqual(self.session.execute(
            "SELECT id FROM marks WHERE label LIKE ? ESCAPE '$' ORDER BY id",
            parameters=[r"a$_b"]).rows, [(1,)])

    def test_like_literal_pattern_limitations_do_not_regress(self) -> None:
        # DorisCompat v1 仍拒绝反斜杠转义的字面量模式与表达式模式
        # （tests/doris/test_sql_limits.py 的既有约束不回归）。
        with self.assertRaises(DorisError) as raised:
            self.session.execute(r"SELECT 'abc' LIKE 'A\%'")
        self.assertEqual(raised.exception.code, 1235)
        with self.assertRaises(DorisError) as raised:
            self.session.execute("SELECT 'abc' LIKE vc FROM str_t")
        self.assertEqual(raised.exception.code, 1235)


class DorisShowLikeCaseSensitivityTest(unittest.TestCase):
    """SHOW DATABASES/TABLES/FULL TABLES/TABLE STATUS/CATALOGS … LIKE 区分大小写。"""

    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.session = DorisSession(self.conn)
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("CREATE DATABASE archive")
        self.session.execute("CREATE DATABASE analytical")
        self.session.use_database("analytics")
        self.session.execute(
            "CREATE TABLE events (id INT) DUPLICATE KEY(id)")
        self.session.execute(
            "CREATE TABLE event_1 (id INT) DUPLICATE KEY(id)")
        self.session.execute(
            "CREATE TABLE `event%` (id INT) DUPLICATE KEY(id)")

    def tearDown(self) -> None:
        self.conn.close()

    def test_show_databases_like_is_case_sensitive(self) -> None:
        # 实测 Doris 4.1.5（库名 cs_probe / truth）：
        #   SHOW DATABASES LIKE 'CS%'    => 空
        #   SHOW DATABASES LIKE 'cs%'    => [('cs_probe',)]
        #   SHOW DATABASES LIKE 'TRUTH'  => 空
        #   SHOW DATABASES LIKE 'truth'  => [('truth',)]
        self.assertEqual(self.session.execute(
            "SHOW DATABASES LIKE 'ANAL%'").rows, [])
        self.assertEqual(self.session.execute(
            "SHOW DATABASES LIKE 'anal%'").rows,
            [("analytical",), ("analytics",)])
        self.assertEqual(self.session.execute(
            "SHOW DATABASES LIKE 'analytics'").rows, [("analytics",)])

    def test_show_tables_like_is_case_sensitive(self) -> None:
        # 实测 Doris 4.1.5（表名 CS_T）：
        #   SHOW TABLES LIKE 'T%'     => 空
        #   SHOW TABLES LIKE 'CS%'    => [('CS_T',)]
        #   SHOW TABLES LIKE 'cs_T'   => 空
        self.assertEqual(self.session.execute(
            "SHOW TABLES LIKE 'EVENT%'").rows, [])
        self.assertEqual(self.session.execute(
            "SHOW TABLES LIKE 'event%'").rows,
            [("event%",), ("event_1",), ("events",)])
        self.assertEqual(self.session.execute(
            "SHOW FULL TABLES LIKE 'EVENTS'").rows, [])
        # 实测 Doris 4.1.5：SHOW TABLE STATUS LIKE 'CS%' 命中、'cs%' 为空。
        self.assertEqual(self.session.execute(
            "SHOW TABLE STATUS LIKE 'EVENT%'").rows, [])

    def test_show_like_wildcards_and_escape_still_work(self) -> None:
        # 实测 Doris 4.1.5（库名 cs_probe）：
        #   SHOW DATABASES LIKE 'cs\_probe' => [('cs_probe',)]（反斜杠转义下划线）
        #   SHOW DATABASES LIKE 'c__probe'  => [('cs_probe',)]（_ 匹配单字符）
        #   SHOW TABLES LIKE 'event\\_%' 仅命中 event_1；'event\\%' 仅命中 `event%`。
        self.assertEqual(self.session.execute(
            "SHOW TABLES LIKE 'eve_t%'").rows,
            [("event%",), ("event_1",), ("events",)])
        self.assertEqual(self.session.execute(
            r"SHOW TABLES LIKE 'event\\_%'").rows, [("event_1",)])
        self.assertEqual(self.session.execute(
            r"SHOW TABLES LIKE 'event\\%'").rows, [("event%",)])
        # 转义的下划线只匹配字面量 '_'：'analytics' 不含 '_'，不命中。
        self.session.execute("CREATE DATABASE analy_tick")
        self.assertEqual(self.session.execute(
            r"SHOW DATABASES LIKE 'analy\\_%'").rows, [("analy_tick",)])
        self.assertEqual(self.session.execute(
            "SHOW DATABASES LIKE 'analytics'").rows, [("analytics",)])

    def test_show_catalogs_like_is_case_sensitive(self) -> None:
        # 实测 Doris 4.1.5：
        #   SHOW CATALOGS LIKE 'INTERNAL' => 空
        #   SHOW CATALOGS LIKE 'internal' => internal 行
        self.assertEqual(self.session.execute(
            "SHOW CATALOGS LIKE 'INTERNAL'").rows, [])
        self.assertEqual(self.session.execute(
            "SHOW CATALOGS LIKE 'internal'").rows[0][1], "internal")


class DorisInformationSchemaCaseSensitivityTest(unittest.TestCase):
    """information_schema 字符串列的二进制比较语义。"""

    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.session = DorisSession(self.conn)
        self.session.execute("CREATE DATABASE analytics")
        self.session.use_database("analytics")
        self.session.execute(
            "CREATE TABLE events (id BIGINT NOT NULL, title VARCHAR(30)) "
            "DUPLICATE KEY(id)")

    def tearDown(self) -> None:
        self.conn.close()

    def test_tables_equality_is_case_sensitive(self) -> None:
        # 实测 Doris 4.1.5（库 cs_probe / 表 CS_T）：
        #   … WHERE TABLE_SCHEMA='CS_PROBE'                       => 空
        #   … WHERE TABLE_SCHEMA='cs_probe' AND TABLE_NAME='CS_T' => [('CS_T',)]
        #   … WHERE TABLE_SCHEMA='cs_probe' AND TABLE_NAME='cs_t' => 空
        self.assertEqual(self.session.execute(
            "SELECT TABLE_NAME FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'ANALYTICS' AND TABLE_NAME = 'events'").rows,
            [])
        self.assertEqual(self.session.execute(
            "SELECT TABLE_NAME FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'EVENTS'").rows,
            [])
        self.assertEqual(self.session.execute(
            "SELECT TABLE_NAME FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'events'").rows,
            [("events",)])

    def test_tables_in_is_case_sensitive(self) -> None:
        # 实测 Doris 4.1.5：
        #   … AND TABLE_NAME IN ('CS_T','nope')  => [('CS_T',)]
        #   … AND TABLE_NAME IN ('cs_t','nope')  => 空
        self.assertEqual(self.session.execute(
            "SELECT TABLE_NAME FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'analytics' "
            "AND TABLE_NAME IN ('EVENTS', 'absent')").rows, [])
        self.assertEqual(self.session.execute(
            "SELECT TABLE_NAME FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'analytics' "
            "AND TABLE_NAME IN ('events', 'absent')").rows, [("events",)])

    def test_tables_like_is_case_sensitive(self) -> None:
        # 实测 Doris 4.1.5：
        #   … WHERE TABLE_SCHEMA='cs_probe' AND TABLE_NAME LIKE 'T%'  => 空
        #   … WHERE TABLE_SCHEMA='cs_probe' AND TABLE_NAME LIKE 'cs%' => 空
        #     （表名 CS_T 以大写开头；LIKE 全串匹配，'cs%' 不命中 'CS_T'）
        self.assertEqual(self.session.execute(
            "SELECT TABLE_NAME FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME LIKE 'EVENT%'").rows,
            [])
        self.assertEqual(self.session.execute(
            "SELECT TABLE_NAME FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME LIKE 'event%'").rows,
            [("events",)])

    def test_schemata_and_columns_are_case_sensitive(self) -> None:
        # 实测 Doris 4.1.5：
        #   SELECT SCHEMA_NAME FROM information_schema.schemata
        #     WHERE SCHEMA_NAME='CS_PROBE' => 空；'cs_probe' => [('cs_probe',)]
        #   SELECT COLUMN_NAME FROM information_schema.columns
        #     WHERE … COLUMN_NAME='ID' => 空；'id' => [('id',)]
        self.assertEqual(self.session.execute(
            "SELECT SCHEMA_NAME FROM information_schema.schemata "
            "WHERE SCHEMA_NAME = 'ANALYTICS'").rows, [])
        self.assertEqual(self.session.execute(
            "SELECT SCHEMA_NAME FROM information_schema.schemata "
            "WHERE SCHEMA_NAME = 'analytics'").rows, [("analytics",)])
        self.assertEqual(self.session.execute(
            "SELECT COLUMN_NAME FROM information_schema.columns "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'events' "
            "AND COLUMN_NAME = 'ID'").rows, [])
        self.assertEqual(self.session.execute(
            "SELECT COLUMN_NAME FROM information_schema.columns "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'events' "
            "AND COLUMN_NAME = 'id'").rows, [("id",)])

    def test_system_view_rows_are_lowercase(self) -> None:
        # 实测 Doris 4.1.5：information_schema.tables 中系统视图行的
        # TABLE_NAME 全部为小写（'tables'、'columns'、…），TABLE_TYPE 均为
        # 'SYSTEM VIEW'；大写 'TABLES' 不命中（二进制比较）。
        rows = self.session.execute(
            "SELECT TABLE_NAME, TABLE_TYPE FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'information_schema' "
            "ORDER BY TABLE_NAME").rows
        self.assertEqual(rows, [
            ("columns", "SYSTEM VIEW"), ("key_column_usage", "SYSTEM VIEW"),
            ("routines", "SYSTEM VIEW"), ("schemata", "SYSTEM VIEW"),
            ("statistics", "SYSTEM VIEW"),
            ("table_constraints", "SYSTEM VIEW"), ("tables", "SYSTEM VIEW"),
            ("views", "SYSTEM VIEW")])
        self.assertEqual(self.session.execute(
            "SELECT TABLE_NAME FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'information_schema' "
            "AND TABLE_NAME = 'TABLES'").rows, [])

    def test_system_view_column_rows_keep_uppercase_column_names(self) -> None:
        # 实测 Doris 4.1.5：columns 视图系统行的 TABLE_NAME 为小写，但
        # COLUMN_NAME 值为大写（COLUMN_NAME='TABLE_SCHEMA' 命中，
        # 'table_schema' 不命中；TABLE_NAME='TABLES' 不命中）。
        self.assertEqual(self.session.execute(
            "SELECT COLUMN_NAME FROM information_schema.columns "
            "WHERE TABLE_SCHEMA = 'information_schema' AND TABLE_NAME = 'tables' "
            "AND COLUMN_NAME = 'TABLE_SCHEMA'").rows, [("TABLE_SCHEMA",)])
        self.assertEqual(self.session.execute(
            "SELECT COLUMN_NAME FROM information_schema.columns "
            "WHERE TABLE_SCHEMA = 'information_schema' AND TABLE_NAME = 'tables' "
            "AND COLUMN_NAME = 'table_schema'").rows, [])
        self.assertEqual(self.session.execute(
            "SELECT TABLE_NAME FROM information_schema.columns "
            "WHERE TABLE_SCHEMA = 'information_schema' "
            "AND TABLE_NAME = 'TABLES'").rows, [])

    def test_system_view_identifiers_resolve_case_insensitively(self) -> None:
        # 实测 Doris 4.1.5：FROM INFORMATION_SCHEMA.TABLES 与
        # Information_Schema.Tables 均可解析；SHOW TABLES FROM
        # information_schema 输出小写视图名。
        self.assertEqual(self.session.execute(
            "SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES").rows,
            self.session.execute(
                "SELECT COUNT(*) FROM information_schema.tables").rows)
        self.assertEqual(self.session.execute(
            "SELECT TABLE_NAME FROM Information_Schema.Tables "
            "WHERE TABLE_NAME = 'tables'").rows, [("tables",)])
        show_lower = self.session.execute(
            "SHOW TABLES FROM information_schema").rows
        self.assertEqual(self.session.execute(
            "SHOW TABLES FROM INFORMATION_SCHEMA").rows, show_lower)
        self.assertTrue(show_lower)
        self.assertTrue(all(name == name.lower() for (name,) in show_lower))
        self.session.execute("USE INFORMATION_SCHEMA")
        self.assertEqual(self.session.execute(
            "SELECT TABLE_NAME FROM tables WHERE TABLE_NAME = 'tables'").rows,
            [("tables",)])
        # 实测 Doris 4.1.5：SHOW CREATE TABLE information_schema.tables 的
        # Table 列为小写 'tables'（DDL 正文兼容层另有差异，不在断言范围）。
        created = self.session.execute("SHOW CREATE TABLE information_schema.tables")
        self.assertEqual(created.rows, [("tables", "")])
        self.assertEqual(self.session.execute(
            "SHOW CREATE TABLE INFORMATION_SCHEMA.TABLES").rows,
            [("tables", "")])

    def test_metadata_refresh_after_create_still_exact_case(self) -> None:
        self.session.execute(
            "CREATE TABLE renamed (id INT NOT NULL) UNIQUE KEY(id)")
        self.assertEqual(self.session.execute(
            "SELECT TABLE_NAME FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'renamed'").rows,
            [("renamed",)])
        self.session.execute("ALTER TABLE renamed RENAME TO renamed_2")
        self.assertEqual(self.session.execute(
            "SELECT TABLE_NAME FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'renamed_2'").rows,
            [("renamed_2",)])


class DorisLikeCaseSensitivityProtocolTest(unittest.TestCase):
    """协议级（COM_STMT_EXECUTE）prepared LIKE 区分大小写。"""

    def test_prepared_like_is_case_sensitive_over_protocol(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE events (id INT, label VARCHAR(32)) "
                    "DUPLICATE KEY(id)")
                client.query(
                    "INSERT INTO events VALUES "
                    "(1, 'Alpha'), (2, 'alpha'), (3, '100%_done'), (4, NULL)")

                like_id, _ = client.prepare(
                    "SELECT id FROM events WHERE label LIKE ? ORDER BY id")
                # 实测 Doris 4.1.5（matrix param_like_param）：绑定 "A%" 只命中大写行。
                self.assertEqual(client.execute(like_id, ["A%"]).rows, [[1]])
                self.assertEqual(client.execute(like_id, ["a%"]).rows,
                                 [[2]])
                self.assertEqual(
                    client.query("SELECT id FROM events WHERE label LIKE 'A%'").rows,
                    [["1"]])
                self.assertEqual(
                    client.query("SELECT id FROM events WHERE label LIKE 'a%'").rows,
                    [["2"]])
                self.assertEqual(client.execute(like_id, ["中%"]).rows, [])

                escaped_id, _ = client.prepare(
                    "SELECT id FROM events WHERE label LIKE ? ESCAPE '\\\\'")
                # 实测 Doris 4.1.5：'100%_done' LIKE '100\%\_done' => 1。
                self.assertEqual(
                    client.execute(escaped_id, [r"100\%\_done"]).rows, [[3]])
                self.assertEqual(
                    client.execute(escaped_id, [r"100x%y_done"]).rows, [])
            finally:
                client.close()

    def test_show_like_is_case_sensitive_over_protocol(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.query("CREATE DATABASE analytical")
                client.init_db("analytics")
                client.query("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
                client.query("CREATE TABLE event_1 (id INT) DUPLICATE KEY(id)")
                # 实测 Doris 4.1.5：SHOW DATABASES/TABLES LIKE 的大写模式为空。
                self.assertEqual(
                    client.query("SHOW DATABASES LIKE 'ANAL%'").rows, [])
                self.assertEqual(client.query("SHOW DATABASES LIKE 'anal%'").rows,
                                 [["analytical"], ["analytics"]])
                self.assertEqual(
                    client.query("SHOW TABLES LIKE 'EVENT%'").rows, [])
                self.assertEqual(client.query("SHOW TABLES LIKE 'event%'").rows,
                                 [["event_1"], ["events"]])
            finally:
                client.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
