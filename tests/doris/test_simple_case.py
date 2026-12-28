"""简单 CASE（`CASE vc WHEN 1 THEN ...`）跨类型 WHEN 值转换测试。

Doris 4.1.5 把简单 CASE 编译为逐 WHEN 的搜索式比较（EXPLAIN：
`CASE vc WHEN 1 THEN ...` -> `if(CAST(vc AS decimalv3(38,6)) = 1.000000, ...)`），
与 `=` 用同一套转换规则。兼容层把需要转换的简单 CASE 改写为搜索式 CASE。
全部期望值以真实 Doris 4.1.5 实测为准（r2 矩阵 /tmp/doris_truth/r2）。
"""
from __future__ import annotations

import sqlite3
import unittest

from server.doris.session import DorisError, DorisSession
from tests.mysql.helper import QueryError

_KEY = "DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1"
_KEY_UNIQUE = "UNIQUE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1"

_VARIANTS = ["1", "01", "+1", " 1", "1.0", "1e0", "1.5", ".5", "1abc", "",
             "abc", "0x10", "9007199254740993", "-0", "2024-01-02",
             "2024-1-2", "A", "a", "ABC", "中文"]
_T_STR_ROWS = ", ".join(
    f"({i}, '{value}')" for i, value in enumerate(_VARIANTS, start=1))
_T_NUM_ROWS = ", ".join([
    "(1, 1, 1, 1, 1.0, 1.0, 1.00, 1, '2024-01-01', '2024-01-01 00:00:00', '1')",
    "(2, 2, 0, 2, 2.5, 2.5, 2.50, 2, '2024-01-02', '2024-01-02 03:04:05', '2')",
    "(3, 1, 0, 1, 1.0, 1.0, 1.00, 1, '2024-01-01', '2024-01-01 12:00:00', '01')",
    "(4, 0, 1, 0, 0.0, 0.0, 0.00, 0, '2024-01-01', '2024-01-01 00:00:00', '0')",
    "(5, 1, 0, 1, 1.5, 1.5, 1.50, 1, '2024-01-01', '2024-01-01 00:00:00', '1.5')",
    "(6, 1, 1, 1, 9007199254740993.0, 1.0, NULL, 9007199254740993, "
    "'2024-01-01', '2024-01-01 00:00:00', '9007199254740993')",
    "(7, 1, 0, 1, 1.0, 1.0, 1.00, 1, '2024-01-01', '2024-01-01 00:00:00', '1.00')",
    "(8, 1, 1, 1, 1.0, 1.0, 1.00, 170141183460469231731687303715884105727, "
    "'2024-01-01', '2024-01-01 00:00:00', '1e0')",
    "(9, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL)",
    "(10, -1, 0, -1, -1.5, -1.5, -1.50, -1, '2024-01-01', '2024-01-01 00:00:00', '-1')",
])
_T_DATE_ROWS = ", ".join([
    "(1, '2024-01-01', '2024-01-01 00:00:00', '2024-01-01 03:04:05.500')",
    "(2, '2024-01-02', '2024-01-02 03:04:05', '2024-01-02 03:04:05.500')",
    "(3, '2024-01-02', '2024-01-02 23:59:59', '2024-01-02 03:04:05.499')",
    "(4, '2024-12-31', '2024-12-31 12:00:00', '2024-12-31 00:00:00.000')",
    "(5, '2025-05-06', '2025-05-06 07:08:09', '2025-05-06 07:08:09.500')",
    "(6, '2024-1-3', '2024-1-3 03:04:05', '2024-1-3 03:04:05.5')",
    "(7, NULL, NULL, NULL)",
])
_T_UNIQ_ROWS = ("(1, '1', 1, '2024-01-01'), (2, '01', 1, '2024-01-02'), "
                "(3, 'abc', 3, '2024-01-03')")


class SimpleCaseTest(unittest.TestCase):
    """简单 CASE 的 WHEN 值跨类型转换（r2 矩阵 scase_* 17 条 + 混合 WHEN）。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.conn = sqlite3.connect(":memory:", isolation_level=None)
        cls.session = DorisSession(cls.conn)
        session = cls.session
        session.execute("CREATE DATABASE truth")
        session.execute("USE truth")
        session.execute(
            f"CREATE TABLE sc_t_str (id INT NOT NULL, vc VARCHAR(20)) {_KEY}")
        session.execute(f"INSERT INTO sc_t_str VALUES {_T_STR_ROWS}")
        session.execute(
            "CREATE TABLE sc_t_num (id INT NOT NULL, ti TINYINT, b BOOLEAN, "
            "bi BIGINT, dbl DOUBLE, flt FLOAT, dec DECIMAL(10,2), li LARGEINT, "
            f"dt DATE, dtt DATETIME, vc VARCHAR(20)) {_KEY}")
        session.execute(f"INSERT INTO sc_t_num VALUES {_T_NUM_ROWS}")
        session.execute(
            f"CREATE TABLE sc_t_date (id INT NOT NULL, dt DATE, "
            f"dtt DATETIME, dtt3 DATETIME(3)) {_KEY}")
        session.execute(f"INSERT INTO sc_t_date VALUES {_T_DATE_ROWS}")
        session.execute(
            f"CREATE TABLE sc_t_uniq (id INT NOT NULL, vc VARCHAR(20), "
            f"bi BIGINT, dt DATE) {_KEY_UNIQUE}")
        session.execute(f"INSERT INTO sc_t_uniq VALUES {_T_UNIQ_ROWS}")
        session.execute(
            f"CREATE TABLE sc_ins (id INT NOT NULL, v INT) {_KEY}")
        # 表达式 WHEN 值场景用的表（含 '2' 行）
        session.execute(
            f"CREATE TABLE sc_cb (id INT NOT NULL, vc VARCHAR(20)) {_KEY}")
        session.execute(
            "INSERT INTO sc_cb VALUES (1, '1'), (2, '2'), (3, '01'), (4, 'abc')")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.conn.close()

    def ids(self, sql: str, params=None) -> list:
        return [row[0] for row in
                self.session.execute(sql, parameters=params).rows]

    # ------------------------------------------------ 行注释与改写产物
    def test_scase_when_value_line_comment(self) -> None:
        # 真实 Doris：WHEN 值后的 `--` 行注释不改变简单 CASE 数值转换语义
        # （1→hit、'01'→hit、'abc'→miss）。
        rows = self.session.execute(
            "SELECT id, CASE vc WHEN 1 -- 行注释\n"
            "THEN 'hit' ELSE 'miss' END AS c "
            "FROM sc_t_str WHERE id IN (1, 2, 11) ORDER BY id").rows
        self.assertEqual(rows, [(1, "hit"), (2, "hit"), (11, "miss")])

    def test_scase_then_result_line_comment(self) -> None:
        # 真实 Doris：THEN 结果后的行注释同样保留换行语义。
        rows = self.session.execute(
            "SELECT id, CASE vc WHEN 1 THEN 'hit' -- 命中\n"
            "ELSE 'miss' END AS c "
            "FROM sc_t_str WHERE id IN (1, 2, 11) ORDER BY id").rows
        self.assertEqual(rows, [(1, "hit"), (2, "hit"), (11, "miss")])

    def test_scase_before_else_line_comment(self) -> None:
        # 真实 Doris：ELSE 前的行注释（THEN 分支多 WHEN 形态）。
        rows = self.session.execute(
            "SELECT id, CASE vc WHEN 1 THEN 'a' WHEN 2 THEN 'b' -- 两枝\n"
            "ELSE 'c' END AS c "
            "FROM sc_t_str WHERE id IN (1, 2, 11) ORDER BY id").rows
        # '01' 按文本->decimal 命中 WHEN 1（同 '1'）。
        self.assertEqual(rows, [(1, "a"), (2, "a"), (11, "c")])

    def test_scase_block_comment_control(self) -> None:
        # 对照（不受影响）：`/* */` 块注释。
        rows = self.session.execute(
            "SELECT id, CASE vc WHEN 1 /* 块注释 */ THEN 'hit' ELSE 'miss' "
            "END AS c FROM sc_t_str WHERE id IN (1, 2, 11) ORDER BY id").rows
        self.assertEqual(rows, [(1, "hit"), (2, "hit"), (11, "miss")])

    def test_scase_string_literal_with_dashes_control(self) -> None:
        # 对照（不受影响）：字符串字面量内部的 `--` 不是注释。
        rows = self.session.execute(
            "SELECT id, CASE vc WHEN 1 THEN 'a--b' ELSE 'c' END AS c "
            "FROM sc_t_str WHERE id <= 2 ORDER BY id").rows
        self.assertEqual(rows, [(1, "a--b"), (2, "a--b")])

    def test_scase_line_comment_with_bound_parameter(self) -> None:
        # 行注释 + `?` 参数：WHEN ? 的参数次序不变。
        rows = self.session.execute(
            "SELECT id, CASE vc WHEN ? -- 参数\n"
            "THEN 'hit' ELSE 'miss' END AS c "
            "FROM sc_t_str WHERE id IN (1, 2, 11) ORDER BY id",
            parameters=["1"]).rows
        # 字符串参数保持文本比较：仅 '1' 行命中，'01' 不命中。
        self.assertEqual(rows, [(1, "hit"), (2, "miss"), (11, "miss")])

    def test_scase_comment_between_case_and_operand(self) -> None:
        # 对照：CASE 与操作数之间的行注释（注释后同行还有内容）。
        rows = self.session.execute(
            "SELECT id, CASE vc -- 注释\n"
            "WHEN 1 THEN 'hit' ELSE 'miss' END AS c "
            "FROM sc_t_str WHERE id IN (1, 2, 11) ORDER BY id").rows
        self.assertEqual(rows, [(1, "hit"), (2, "hit"), (11, "miss")])

    # ------------------------------------------------ r2: scase_text（5 条）
    def test_scase_text_when_numeric_literals(self) -> None:
        # 实测 Doris 4.1.5：WHEN 1/1.0/1e0 均按文本->decimalv3(38,6) 转换，
        # 命中 '1','01','+1',' 1','1.0','1e0'；vc 为 NULL 的行（不存在于
        # sc_t_str，NULL 语义由 test_scase_null_falls_to_else 覆盖）落 ELSE。
        for when_value in ("1", "1.0", "1e0"):
            self.assertEqual(self.ids(
                "SELECT id FROM sc_t_str WHERE CASE vc WHEN "
                f"{when_value} THEN id ELSE 0 END = id ORDER BY id"),
                [1, 2, 3, 4, 5, 6], when_value)
        # 投影形态（矩阵原形态）
        for when_value in ("1", "1.0", "1e0"):
            rows = self.session.execute(
                "SELECT id, CASE vc WHEN "
                f"{when_value} THEN 'hit' ELSE 'miss' END AS c "
                "FROM sc_t_str ORDER BY id").rows
            self.assertEqual([row[0] for row in rows if row[1] == "hit"],
                             [1, 2, 3, 4, 5, 6], when_value)
            self.assertEqual([row[0] for row in rows if row[1] == "miss"],
                             [7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18,
                              19, 20], when_value)

    def test_scase_text_when_bound_parameters(self) -> None:
        # 实测 Doris 4.1.5：WHEN 值为 ?（int/float）时数值化命中。
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_str WHERE CASE vc WHEN ? THEN id "
            "ELSE 0 END = id ORDER BY id", [1]), [1, 2, 3, 4, 5, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_str WHERE CASE vc WHEN ? THEN id "
            "ELSE 0 END = id ORDER BY id", [1.0]), [1, 2, 3, 4, 5, 6])
        rows = self.session.execute(
            "SELECT id, CASE vc WHEN ? THEN 'hit' ELSE 'miss' END AS c "
            "FROM sc_t_str ORDER BY id", parameters=[1]).rows
        self.assertEqual([row[0] for row in rows if row[1] == "hit"],
                         [1, 2, 3, 4, 5, 6])
        rows = self.session.execute(
            "SELECT id, CASE vc WHEN ? THEN 'hit' ELSE 'miss' END AS c "
            "FROM sc_t_str ORDER BY id", parameters=[1.0]).rows
        self.assertEqual([row[0] for row in rows if row[1] == "hit"],
                         [1, 2, 3, 4, 5, 6])

    # ------------------------------------------------ r2: scase_date（6 条）
    def test_scase_date_when_integer_and_strings(self) -> None:
        # 实测 Doris 4.1.5：DATE 列 x 紧凑整数/宽松字符串/带时间字符串。
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_date WHERE CASE dt WHEN 20240102 THEN id "
            "ELSE 0 END = id ORDER BY id"), [2, 3])
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_date WHERE CASE dt WHEN '2024-1-2' THEN id "
            "ELSE 0 END = id ORDER BY id"), [2, 3])
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_date WHERE CASE dt WHEN '2024-01-02 00:00:00' "
            "THEN id ELSE 0 END = id ORDER BY id"), [2, 3])
        rows = self.session.execute(
            "SELECT id, CASE dt WHEN 20240102 THEN 'hit' ELSE 'miss' END AS c "
            "FROM sc_t_date ORDER BY id").rows
        self.assertEqual([row[0] for row in rows if row[1] == "hit"], [2, 3])

    def test_scase_datetime_when_integer_and_iso(self) -> None:
        # 实测 Doris 4.1.5：DATETIME 列 x 紧凑整数 / T 分隔字符串。
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_date WHERE CASE dtt WHEN 20240102030405 THEN id "
            "ELSE 0 END = id ORDER BY id"), [2])
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_date WHERE CASE dtt WHEN '2024-01-02T03:04:05' "
            "THEN id ELSE 0 END = id ORDER BY id"), [2])

    def test_scase_date_column_vs_datetime_column(self) -> None:
        # 实测 Doris 4.1.5：CASE a.dt WHEN b.dtt（DATE 列 x DATETIME 列，
        # DATE 提升当天零点后比较；b.id = a.id 关联行）。
        self.assertEqual(self.session.execute(
            "SELECT a.id, CASE a.dt WHEN b.dtt THEN 'hit' ELSE 'miss' END AS c "
            "FROM sc_t_date a JOIN sc_t_date b ON b.id = a.id "
            "ORDER BY a.id").rows,
            [(1, "hit"), (2, "miss"), (3, "miss"), (4, "miss"), (5, "miss"),
             (6, "miss"), (7, "miss")])

    # ------------------------------------------------ r2: scase_bool（3 条）
    def test_scase_boolean_when_string_words(self) -> None:
        # 实测 Doris 4.1.5：BOOLEAN 列 x 'true'/'TRUE'/'false' 词表转换。
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_num WHERE CASE b WHEN 'true' THEN id "
            "ELSE 0 END = id ORDER BY id"), [1, 4, 6, 8])
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_num WHERE CASE b WHEN 'TRUE' THEN id "
            "ELSE 0 END = id ORDER BY id"), [1, 4, 6, 8])
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_num WHERE CASE b WHEN 'false' THEN id "
            "ELSE 0 END = id ORDER BY id"), [2, 3, 5, 7, 10])
        rows = self.session.execute(
            "SELECT id, CASE b WHEN 'true' THEN 'hit' ELSE 'miss' END AS c "
            "FROM sc_t_num ORDER BY id").rows
        self.assertEqual([row[0] for row in rows if row[1] == "hit"],
                         [1, 4, 6, 8])

    # ------------------------------------------------ r2: scase_num（1 条）
    def test_scase_largeint_when_numeric_string(self) -> None:
        # 实测 Doris 4.1.5：LARGEINT 列 x '1.0' 双方 cast decimalv3(38,6)，
        # 命中 li=1 的行（'1.000000' = 1.000000）。
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_num WHERE CASE li WHEN '1.0' THEN id "
            "ELSE 0 END = id ORDER BY id"), [1, 3, 5, 7])
        rows = self.session.execute(
            "SELECT id, CASE li WHEN '1.0' THEN 'hit' ELSE 'miss' END AS c "
            "FROM sc_t_num ORDER BY id").rows
        self.assertEqual([row[0] for row in rows if row[1] == "hit"],
                         [1, 3, 5, 7])

    # ------------------------------------------------ r2: 混合 WHEN
    def test_scase_mixed_when_values_are_independent(self) -> None:
        # 实测 Doris 4.1.5：混合 WHEN 逐对独立转换（r2 unify_case_mixed_when）：
        # '01' 行文本 WHEN '1' 不命中，数值 WHEN 1 命中 -> 'b'。
        rows = self.session.execute(
            "SELECT id, CASE vc WHEN '1' THEN 'a' WHEN 1 THEN 'b' ELSE 'c' END "
            "AS c FROM sc_t_str ORDER BY id").rows
        expected = [(1, "a"), (2, "b"), (3, "b"), (4, "b"), (5, "b"), (6, "b")]
        expected += [(index, "c") for index in
                     (7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20)]
        self.assertEqual(rows, expected)

    # ------------------------------------------------ NULL 语义
    def test_scase_null_falls_to_else(self) -> None:
        # 实测 Doris 4.1.5：操作数为 NULL 的行落 ELSE（与搜索式一致）。
        self.session.execute("DROP TABLE IF EXISTS sc_null")
        self.session.execute(
            f"CREATE TABLE sc_null (id INT NOT NULL, vc VARCHAR(20)) {_KEY}")
        self.session.execute(
            "INSERT INTO sc_null VALUES (1, '1'), (2, NULL)")
        self.assertEqual(self.session.execute(
            "SELECT id, CASE vc WHEN 1 THEN 'hit' ELSE 'miss' END "
            "FROM sc_null ORDER BY id").rows, [(1, "hit"), (2, "miss")])
        self.assertEqual(self.ids(
            "SELECT id FROM sc_null WHERE CASE vc WHEN 1 THEN id "
            "ELSE 0 END = id ORDER BY id"), [1])
        # WHEN NULL 永不命中
        self.assertEqual(self.session.execute(
            "SELECT id, CASE vc WHEN NULL THEN 'n' ELSE 'e' END "
            "FROM sc_null ORDER BY id").rows, [(1, "e"), (2, "e")])
        self.session.execute("DROP TABLE sc_null")

    # ------------------------------------------------ 回归（75 条 same 代表）
    def test_scase_text_when_text_unchanged(self) -> None:
        # WHEN '1'（文本 x 文本）保持 HEAD 行为：只命中 '1' 行，'01' 不命中。
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_str WHERE CASE vc WHEN '1' THEN id "
            "ELSE 0 END = id ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_str WHERE CASE vc WHEN '01' THEN id "
            "ELSE 0 END = id ORDER BY id"), [2])

    def test_scase_numeric_operand_unchanged(self) -> None:
        # CASE bi WHEN 1（整数 x 整数）保持原行为。
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_num WHERE CASE bi WHEN 1 THEN id "
            "ELSE 0 END = id ORDER BY id"), [1, 3, 5, 6, 7, 8])
        # bi=2 行（row2）不命中
        self.assertNotIn(2, self.ids(
            "SELECT id FROM sc_t_num WHERE CASE bi WHEN 1 THEN id "
            "ELSE 0 END = id ORDER BY id"))

    def test_scase_expression_operand_not_rewritten(self) -> None:
        # 操作数为表达式（vc + 0）：简单 CASE 本身不改写，但 D-b C 后
        # vc + 0 按运行时严格解析（'1abc' -> NULL 不再命中 row9）。
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_str WHERE CASE vc + 0 WHEN 1 THEN id "
            "ELSE 0 END = id ORDER BY id"), [1, 2, 3, 4, 5, 6])

    def test_scase_expression_when_values_are_skipped(self) -> None:
        # P1：WHEN 值为表达式（如 1+1）时该 CASE 不改写（结构不可解析，
        # 跳过整个 CASE），保持 SQLite 语义且不崩溃；同一语句里表达式
        # 出现在首位/中间/最后一位结果一致（实测 Doris 4.1.5 逐 WHEN
        # 独立：'1'->b、'2'->a、'01'->b、'abc'->c）。
        expected = [(1, "b"), (2, "a"), (3, "c"), (4, "c")]
        self.assertEqual(self.session.execute(
            "SELECT id, CASE vc WHEN 1+1 THEN 'a' WHEN 1 THEN 'b' ELSE 'c' END "
            "FROM sc_cb ORDER BY id").rows, expected)
        self.assertEqual(self.session.execute(
            "SELECT id, CASE vc WHEN 1 THEN 'b' WHEN 1+1 THEN 'a' "
            "WHEN '2' THEN 'z' ELSE 'c' END FROM sc_cb ORDER BY id").rows, expected)
        self.assertEqual(self.session.execute(
            "SELECT id, CASE vc WHEN 1+1 THEN 'a' ELSE 'c' END "
            "FROM sc_cb ORDER BY id").rows,
            [(1, "c"), (2, "a"), (3, "c"), (4, "c")])

    def test_scase_expression_when_value_with_parameter(self) -> None:
        # P1：表达式 WHEN 值含 ?（WHEN 1+?）不改写；? 数量与次序不变。
        self.assertEqual(self.session.execute(
            "SELECT id, CASE vc WHEN 1+? THEN 'a' WHEN 1 THEN 'b' ELSE 'c' END "
            "FROM sc_cb ORDER BY id", parameters=[1]).rows,
            [(1, "b"), (2, "a"), (3, "c"), (4, "c")])

    def test_scase_parameter_operand_not_rewritten(self) -> None:
        # 操作数为 ? 时不改写（搜索式会重复参数），行为与 HEAD 一致。
        self.assertEqual(self.session.execute(
            "SELECT CASE ? WHEN 1 THEN 'y' ELSE 'n' END",
            parameters=[1]).rows, [("y",)])
        self.assertEqual(self.session.execute(
            "SELECT CASE ? WHEN 1 THEN 'y' ELSE 'n' END",
            parameters=["1"]).rows, [("n",)])

    # ------------------------------------------------ 形态
    def test_scase_no_else_returns_null(self) -> None:
        rows = self.session.execute(
            "SELECT id, CASE vc WHEN 1 THEN 'hit' END FROM sc_t_str "
            "ORDER BY id").rows
        self.assertEqual([(row[0], row[1]) for row in rows],
                         [(1, "hit"), (2, "hit"), (3, "hit"), (4, "hit"),
                          (5, "hit"), (6, "hit")] + [(index, None) for index in
                                                     range(7, 21)])

    def test_scase_nested_simple_in_searched(self) -> None:
        # 搜索套简单：外层搜索式 WHEN/THEN 里的简单 CASE 也被转换。
        # 实测：外层搜索 WHEN b = 1 先判，b=0 的行不进内层。
        rows = self.session.execute(
            "SELECT id, CASE WHEN b = 1 THEN CASE vc WHEN 1 THEN 'i' "
            "ELSE 'o' END ELSE 'x' END AS c FROM sc_t_num ORDER BY id").rows
        self.assertEqual(rows, [(1, "i"), (2, "x"), (3, "x"), (4, "o"),
                                (5, "x"), (6, "o"), (7, "x"), (8, "i"),
                                (9, "x"), (10, "x")])

    def test_scase_nested_searched_in_simple(self) -> None:
        # 简单套搜索：THEN 里的搜索式 CASE 原样保留（无需转换）。
        # 实测：vc=1 数值转换命中 '1','01','1.00','1e0' 行，内层按 b 分支。
        rows = self.session.execute(
            "SELECT id, CASE vc WHEN 1 THEN CASE WHEN b = 'true' THEN 'bt' "
            "ELSE 'bf' END ELSE 'x' END AS c FROM sc_t_num ORDER BY id").rows
        self.assertEqual(rows, [(1, "bt"), (2, "x"), (3, "bf"), (4, "x"),
                                (5, "x"), (6, "x"), (7, "bf"), (8, "bt"),
                                (9, "x"), (10, "x")])

    def test_scase_multiple_when_and_else(self) -> None:
        rows = self.session.execute(
            "SELECT id, CASE vc WHEN '1' THEN 'a' WHEN 1 THEN 'b' "
            "WHEN '01' THEN 'c' ELSE 'd' END AS c FROM sc_t_str ORDER BY id").rows
        # 实测 Doris 4.1.5：WHEN 逐个顺序求值，'01' 行命中第二个
        # 数值 WHEN -> 'b'（先于 WHEN '01'）
        self.assertEqual(rows[:6],
                         [(1, "a"), (2, "b"), (3, "b"), (4, "b"), (5, "b"),
                          (6, "b")])
        self.assertEqual([row[1] for row in rows[6:]], ["d"] * 14)

    # ------------------------------------------------ 位置
    def test_scase_in_where(self) -> None:
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_str WHERE CASE vc WHEN 1 THEN 1 ELSE 0 END = 1 "
            "ORDER BY id"), [1, 2, 3, 4, 5, 6])

    def test_scase_in_order_by(self) -> None:
        rows = self.session.execute(
            "SELECT id, CASE vc WHEN 1 THEN 1 ELSE 2 END AS k FROM sc_t_str "
            "ORDER BY k, id").rows
        self.assertEqual([row[1] for row in rows], [1] * 6 + [2] * 14)
        self.assertEqual([row[0] for row in rows[:6]], [1, 2, 3, 4, 5, 6])

    def test_scase_in_group_by_and_having(self) -> None:
        self.assertEqual(self.session.execute(
            "SELECT CASE vc WHEN 1 THEN 'hit' ELSE 'miss' END AS g, "
            "COUNT(*) AS n FROM sc_t_str GROUP BY g ORDER BY g").rows,
            [("hit", 6), ("miss", 14)])
        self.assertEqual(self.session.execute(
            "SELECT vc FROM sc_t_str GROUP BY vc "
            "HAVING CASE vc WHEN 1 THEN 1 ELSE 0 END = 1 ORDER BY vc").rows,
            [(" 1",), ("+1",), ("01",), ("1",), ("1.0",), ("1e0",)])

    def test_scase_in_aggregate(self) -> None:
        self.assertEqual(self.session.execute(
            "SELECT SUM(CASE vc WHEN 1 THEN 1 ELSE 0 END) FROM sc_t_str").rows,
            [(6,)])

    def test_scase_in_join_on(self) -> None:
        self.assertEqual(self.session.execute(
            "SELECT a.id FROM sc_t_date a JOIN sc_t_date b ON b.id = 1 "
            "AND CASE a.dt WHEN 20240102 THEN 1 ELSE 0 END = 1 "
            "ORDER BY a.id").rows, [(2,), (3,)])

    def test_scase_in_window_partition(self) -> None:
        rows = self.session.execute(
            "SELECT id, ROW_NUMBER() OVER (PARTITION BY CASE vc WHEN 1 THEN 1 "
            "ELSE 0 END ORDER BY id) AS rn FROM sc_t_str ORDER BY id").rows
        self.assertEqual([row[1] for row in rows], [1, 2, 3, 4, 5, 6]
                         + list(range(1, 15)))

    def test_scase_in_update_set_and_where(self) -> None:
        # SET 表达式内：vc=1 数值转换命中 '1'/'01' 行 -> bi=9，其余 -> 7
        self.session.execute("DELETE FROM sc_t_uniq WHERE id > 0")
        self.session.execute(f"INSERT INTO sc_t_uniq VALUES {_T_UNIQ_ROWS}")
        self.session.execute(
            "UPDATE sc_t_uniq SET bi = CASE vc WHEN 1 THEN 9 ELSE 7 END")
        self.assertEqual(self.session.execute(
            "SELECT id, bi FROM sc_t_uniq ORDER BY id").rows,
            [(1, 9), (2, 9), (3, 7)])
        # WHERE 内（r2 scase_form_update_where，实测 Doris row1 bi=9）
        self.session.execute("DELETE FROM sc_t_uniq WHERE id > 0")
        self.session.execute(f"INSERT INTO sc_t_uniq VALUES {_T_UNIQ_ROWS}")
        self.session.execute(
            "UPDATE sc_t_uniq SET bi = 9 "
            "WHERE CASE dt WHEN 20240101 THEN 1 ELSE 0 END = 1")
        self.assertEqual(self.session.execute(
            "SELECT id, vc, bi, dt FROM sc_t_uniq ORDER BY id").rows,
            [(1, "1", 9, "2024-01-01"), (2, "01", 1, "2024-01-02"),
             (3, "abc", 3, "2024-01-03")])

    def test_scase_in_delete(self) -> None:
        self.session.execute("DELETE FROM sc_t_uniq WHERE id > 0")
        self.session.execute(f"INSERT INTO sc_t_uniq VALUES {_T_UNIQ_ROWS}")
        self.session.execute(
            "DELETE FROM sc_t_uniq "
            "WHERE CASE vc WHEN 1 THEN 1 ELSE 0 END = 1")
        self.assertEqual(self.session.execute(
            "SELECT id FROM sc_t_uniq ORDER BY id").rows, [(3,)])

    def test_scase_in_insert_select_and_ctas(self) -> None:
        self.session.execute("DELETE FROM sc_ins WHERE id > 0")
        self.session.execute(
            "INSERT INTO sc_ins SELECT id, CASE vc WHEN 1 THEN 1 ELSE 0 END "
            "FROM sc_t_str")
        self.assertEqual(self.session.execute(
            "SELECT COUNT(*), SUM(v) FROM sc_ins").rows, [(20, 6)])
        self.session.execute("DROP TABLE IF EXISTS sc_ct")
        self.session.execute(
            "CREATE TABLE sc_ct AS SELECT id, CASE vc WHEN 1 THEN 1 ELSE 0 END "
            "AS v FROM sc_t_str")
        self.assertEqual(self.session.execute(
            "SELECT COUNT(*), SUM(v) FROM sc_ct").rows, [(20, 6)])
        self.session.execute("DROP TABLE sc_ct")

    def test_scase_with_qualified_columns(self) -> None:
        self.assertEqual(self.session.execute(
            "SELECT a.id, CASE a.dt WHEN 20240102 THEN 'hit' ELSE 'miss' END "
            "AS c FROM sc_t_date a JOIN sc_t_date b ON b.id = a.id "
            "ORDER BY a.id").rows,
            [(1, "miss"), (2, "hit"), (3, "hit"), (4, "miss"), (5, "miss"),
             (6, "miss"), (7, "miss")])

    # ------------------------------------------------ 列名与误改写防护
    def test_scase_projection_label_is_original_text(self) -> None:
        # P1-2 同规则：投影里被改写的简单 CASE 列名 = 改写前原文（HEAD/真实
        # Doris 一致）。
        self.assertEqual(self.session.execute(
            "SELECT CASE vc WHEN 1 THEN 'hit' ELSE 'miss' END FROM sc_t_str "
            "LIMIT 1").columns,
            ["CASE vc WHEN 1 THEN 'hit' ELSE 'miss' END"])
        self.assertEqual(self.session.execute(
            "SELECT CASE vc WHEN 1 THEN 'hit' ELSE 'miss' END AS c "
            "FROM sc_t_str LIMIT 1").columns, ["c"])

    def test_scase_keywords_in_strings_are_ignored(self) -> None:
        self.assertEqual(self.session.execute(
            "SELECT id, 'CASE vc WHEN 1 THEN x END' AS s FROM sc_t_str "
            "WHERE id = 1").rows, [(1, "CASE vc WHEN 1 THEN x END")])
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_str /* CASE vc WHEN 1 */ "
            "WHERE vc = '1' ORDER BY id"), [1])

    def test_scase_backtick_column_is_rewritten_correctly(self) -> None:
        self.assertEqual(self.ids(
            "SELECT id FROM sc_t_str WHERE CASE `vc` WHEN 1 THEN id "
            "ELSE 0 END = id ORDER BY id"), [1, 2, 3, 4, 5, 6])

    def test_scase_parameter_order_is_preserved(self) -> None:
        rows = self.session.execute(
            "SELECT id, CASE vc WHEN ? THEN 'hit' ELSE 'miss' END AS c "
            "FROM sc_t_str WHERE vc = ? ORDER BY id",
            parameters=[1, "1"]).rows
        self.assertEqual(rows, [(1, "hit")])


class SimpleCaseProtocolTest(unittest.TestCase):
    """协议级：COM_STMT_PREPARE + COM_STMT_EXECUTE 的 WHEN ? 参数类型与列名。"""

    def setUp(self) -> None:
        from tests.doris.helper import DorisServer
        self.server = DorisServer()
        client = self.server.connect()
        client.query("CREATE DATABASE truth")
        client.init_db("truth")
        client.query(
            f"CREATE TABLE sc_t_str (id INT NOT NULL, vc VARCHAR(20)) {_KEY}")
        client.query(f"INSERT INTO sc_t_str VALUES {_T_STR_ROWS}")
        self.client = client

    def tearDown(self) -> None:
        self.client.close()
        self.server.stop()

    def test_prepared_when_parameter_types_match_doris(self) -> None:
        # 实测 Doris 4.1.5：WHEN ? 按 int/float 数值化命中，str 文本比较，
        # None 落 ELSE。
        statement_id, count = self.client.prepare(
            "SELECT id, CASE vc WHEN ? THEN 'hit' ELSE 'miss' END AS c "
            "FROM sc_t_str ORDER BY id")
        self.assertEqual(count, 1)
        rows = self.client.execute(statement_id, [1]).rows
        self.assertEqual([row[0] for row in rows if row[1] == "hit"],
                         [1, 2, 3, 4, 5, 6])
        rows = self.client.execute(statement_id, [1.0]).rows
        self.assertEqual([row[0] for row in rows if row[1] == "hit"],
                         [1, 2, 3, 4, 5, 6])
        rows = self.client.execute(statement_id, ["1"]).rows
        self.assertEqual([row[0] for row in rows if row[1] == "hit"], [1])
        rows = self.client.execute(statement_id, [None]).rows
        self.assertEqual([row[1] for row in rows],
                         ["miss"] * 20)

    def test_prepared_expression_when_value_does_not_kill_connection(self) -> None:
        # P1 回归：表达式 WHEN 值（WHEN 1+1）的简单 CASE 在 COM_QUERY 与
        # COM_STMT_PREPARE/EXECUTE 两条路径都返回正常结果，连接保持可用
        # （修复前 IndexError 杀死协议线程，客户端收到连接关闭）。
        client = self.client
        # sc_t_str 无 '2' 行：WHEN 1+1 不命中，仅 WHEN 1 数值命中 '1' 行
        expected = [["1", "b"]] + [[str(index), "c"] for index in range(2, 21)]
        query_result = client.query(
            "SELECT id, CASE vc WHEN 1+1 THEN 'a' WHEN 1 THEN 'b' ELSE 'c' END "
            "FROM sc_t_str ORDER BY id")
        self.assertEqual(query_result.rows, expected)
        statement_id, count = client.prepare(
            "SELECT id, CASE vc WHEN 1+1 THEN 'a' WHEN 1 THEN 'b' ELSE 'c' END "
            "FROM sc_t_str ORDER BY id")
        self.assertEqual(count, 0)
        # prepared（二进制）id 按 INT 编码；文本协议输出字符串
        self.assertEqual(client.execute(statement_id, []).rows,
                         [[1, "b"]] + [[index, "c"] for index in range(2, 21)])
        # 连接仍可用（后续查询正常应答）
        self.assertEqual(client.query("SELECT 1").rows, [["1"]])

    def test_prepared_projection_label_is_original_case_text(self) -> None:
        statement_id, _count = self.client.prepare(
            "SELECT CASE vc WHEN ? THEN 'hit' ELSE 'miss' END FROM sc_t_str "
            "ORDER BY id")
        self.assertEqual([name for name, _kind
                          in self.client.prepared_result_metadata],
                         ["CASE vc WHEN ? THEN 'hit' ELSE 'miss' END"])
        result = self.client.execute(statement_id, [1])
        self.assertEqual(result.columns,
                         ["CASE vc WHEN ? THEN 'hit' ELSE 'miss' END"])
        text_result = self.client.query(
            "SELECT CASE vc WHEN 1 THEN 'hit' ELSE 'miss' END FROM sc_t_str "
            "ORDER BY id")
        self.assertEqual(text_result.columns,
                         ["CASE vc WHEN 1 THEN 'hit' ELSE 'miss' END"])


class CommandLoopFallbackTest(unittest.TestCase):
    """协议层兜底：未预期的服务端异常返回 1105 错误包，连接保持可用。"""

    def setUp(self) -> None:
        from tests.doris.helper import DorisServer
        self.server = DorisServer()
        self.client = self.server.connect()
        self.client.query("CREATE DATABASE truth")
        self.client.init_db("truth")
        self.client.query(
            f"CREATE TABLE t (id INT NOT NULL, vc VARCHAR(20)) {_KEY}")
        self.client.query("INSERT INTO t VALUES (1, '1'), (2, '01')")

    def tearDown(self) -> None:
        self.client.close()
        self.server.stop()

    def test_unexpected_error_in_query_returns_error_packet(self) -> None:
        # P1 回归：COM_QUERY 路径未预期异常（RuntimeError）被命令循环兜底
        # 转为 1105 错误包（而非连接断开），并记录错误日志；同一连接上的
        # 下一条查询正常返回。
        from server.doris.session import DorisSession
        from unittest import mock
        with mock.patch.object(DorisSession, "execute",
                               side_effect=RuntimeError("boom")), \
                mock.patch("server.doris.core.log") as mocked_log:
            with self.assertRaises(QueryError) as raised:
                self.client.query("SELECT id FROM t")
        self.assertEqual(raised.exception.code, 1105)
        self.assertEqual(raised.exception.sqlstate, "HY000")
        self.assertEqual(raised.exception.message, "内部错误：服务端异常")
        self.assertTrue(any(
            "ERROR" in str(call.args[0])
            and "[doris] 命令异常" in str(call.args[1])
            and "boom" in str(call.args[1])
            for call in mocked_log.call_args_list), mocked_log.call_args_list)
        # 同一连接上的下一条查询正常返回
        self.assertEqual(self.client.query(
            "SELECT id, vc FROM t ORDER BY id").rows, [["1", "1"], ["2", "01"]])

    def test_unexpected_error_in_prepare_returns_error_packet(self) -> None:
        # COM_STMT_PREPARE 路径：未预期异常同样被兜底，连接保持可用，
        # 后续 prepare/execute 正常。
        from unittest import mock
        with mock.patch("server.doris.core.describe_select",
                        side_effect=RuntimeError("boom")):
            with self.assertRaises(QueryError) as raised:
                self.client.prepare("SELECT id, vc FROM t WHERE vc = ?")
        self.assertEqual(raised.exception.code, 1105)
        self.assertEqual(raised.exception.message, "内部错误：服务端异常")
        statement_id, count = self.client.prepare(
            "SELECT id, vc FROM t WHERE vc = ?")
        self.assertEqual(count, 1)
        self.assertEqual(self.client.execute(statement_id, ["1"]).rows,
                         [[1, "1"]])


if __name__ == "__main__":
    unittest.main()
