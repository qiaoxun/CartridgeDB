"""算术与相关表达式的隐式转换测试（D-b，A–K 分组）。

期望值以真实 Doris 4.1.5 协议原始文本实测为准（/tmp/doris_truth/d_b_brief.md，
会话 +08:00）。要点：
- A 整数相除得 DOUBLE（1/2 -> 0.5、除零 NULL）；DOUBLE 列参与不变（对照）；
- B DIV/%/MOD（向零截断整除、符号跟被除数、小数保留、除零 NULL）；
- C 文本列/参数参与算术：严格整串解析，失败 NULL，结果 DOUBLE；
- D 字符串字面量直接参与算术（FE 常量折叠）：+ - * % 与 MOD() 遇不可解析
  字面量报 1105；/ 与 DIV 与函数返回 NULL；字面量不允许前后空白；
- E 日期/时间与数值的 + - * / 是紧凑整数运算（不是日期推进）；INTERVAL 不变；
- F 数值函数的文本列参数 -> DOUBLE / DECIMAL；TRUNCATE 注册；
- G 字符串字面量/字符串参数 × 数值字面量的比较（同文本列×数值规则）；
- I `||` 是逻辑或（三值逻辑），不是字符串拼接；
- J CHAR(0)/VARCHAR(0) -> 空串。
"""
from __future__ import annotations

import sqlite3
import unittest

import math

from server.doris.session import DorisError, DorisSession
from tests.mysql.helper import QueryError

_KEY = "DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1"
_KEY_UNIQUE = "UNIQUE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1"

_VARIANTS = ["1", "01", "+1", " 1", "1.0", "1e2", "1.5", ".5", "1abc", "",
             "abc", "0x10", "9007199254740993", "-0", "2024-01-02",
             "2024-1-2", "A", "a", "ABC", "中文", " 1 ", "1.2.3", "1,000",
             "inf", "-inf", "nan", "１"]
_T_NUM_ROWS = ", ".join([
    "(1, 1, 2, 5, 3, 1.25, 2.5, 1.50, '2', '2024-01-31', "
    "'2024-01-31 10:20:31', '2024-01-31 10:20:31.500')",
    "(2, -1, -3, -5, -3, -1.25, -2.5, -1.50, '1abc', '2024-01-01', "
    "'2024-01-01 00:00:00', '2024-01-01 00:00:00.000')",
    "(3, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL)",
])


class ArithmeticTest(unittest.TestCase):
    """算术与相关表达式的隐式转换（D-b A–K）。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.conn = sqlite3.connect(":memory:", isolation_level=None)
        cls.session = DorisSession(cls.conn)
        session = cls.session
        session.execute("CREATE DATABASE truth")
        session.execute("USE truth")
        session.execute(
            f"CREATE TABLE tp (id INT NOT NULL, ti TINYINT, i INT, "
            f"bi BIGINT, li LARGEINT, flt FLOAT, dbl DOUBLE, "
            f"dec DECIMAL(10,2), vc VARCHAR(20), dt DATE, dtt DATETIME, "
            f"dtt3 DATETIME(3)) {_KEY}")
        session.execute(f"INSERT INTO tp VALUES {_T_NUM_ROWS}")
        session.execute(
            f"CREATE TABLE t_str (id INT NOT NULL, vc VARCHAR(20)) {_KEY}")
        session.execute(
            "INSERT INTO t_str VALUES " + ", ".join(
                f"({i}, '{v}')" for i, v in enumerate(_VARIANTS, start=1)))
        session.execute(
            f"CREATE TABLE t_uni (id INT NOT NULL, v INT, vc VARCHAR(20)) "
            f"{_KEY_UNIQUE}")
        session.execute(
            "INSERT INTO t_uni VALUES (1, 1, 'x'), (2, 2, 'y')")
        # D-b2 Z1-Z5 专用夹具（值取自 d_b2_brief 的 t_n / t_s 组合）。
        session.execute(
            f"CREATE TABLE t_z (id INT NOT NULL, bi BIGINT, li LARGEINT, "
            f"vc VARCHAR(40)) {_KEY}")
        session.execute(
            "INSERT INTO t_z VALUES "
            "(1, 9223372036854775807, '9007199254740993', '1'), "
            "(2, -9007199254740993, '-123456789012345678901234567890', "
            "'1e2'), (3, NULL, NULL, 'nan'), (4, NULL, NULL, '-1.5'), "
            "(5, NULL, NULL, 'inf'), (6, NULL, NULL, '1'), "
            "(7, NULL, NULL, '1.5'), (8, NULL, NULL, "
            "'1.00000000000000000001')")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.conn.close()

    def one(self, sql: str, params=None):
        return self.session.execute(sql, parameters=params).rows[0][0]

    def ids(self, sql: str, params=None) -> list:
        return [row[0] for row in
                self.session.execute(sql, parameters=params).rows]

    # ------------------------------------------------ A: 整数相除 -> DOUBLE
    def test_a_int_division_is_double(self) -> None:
        cases = [("SELECT 1 / 2", 0.5), ("SELECT 7 / 2", 3.5),
                 ("SELECT -7 / 2", -3.5), ("SELECT 4 / 2", 2.0),
                 ("SELECT 10 / 4", 2.5),
                 ("SELECT 1 / 3", 1 / 3), ("SELECT 2 / 3", 2 / 3)]
        for sql, expected in cases:
            value = self.one(sql)
            self.assertEqual(value, expected, sql)
        # 除零 NULL。
        for sql in ("SELECT 1 / 0", "SELECT 0 / 0", "SELECT -1 / 0"):
            self.assertIsNone(self.one(sql), sql)
        # 结果声明为 DOUBLE（协议文本 0.5 而非 0）。
        self.assertEqual(self.session.execute(
            "SELECT 7 / 2").column_types, ["DOUBLE"])
        # 列：BIGINT / 2。
        self.assertEqual(self.one(
            "SELECT bi / 2 FROM tp WHERE id = 1"), 2.5)
        self.assertEqual(self.one(
            "SELECT bi / 2 FROM tp WHERE id = 2"), -2.5)
        self.assertEqual(self.one(
            "SELECT bi / bi FROM tp WHERE id = 1"), 1.0)
        self.assertEqual(self.one(
            "SELECT i / bi FROM tp WHERE id = 1"), 0.4)
        # 对照：DOUBLE 列参与除法（不变）。
        self.assertEqual(self.one(
            "SELECT dbl / 2 FROM tp WHERE id = 1"), 1.25)
        self.assertEqual(self.one(
            "SELECT 2 / dbl FROM tp WHERE id = 1"), 0.8)
        # 对照：DECIMAL 字面量除法不回退（范围外，文本 0.75000 由真实
        # Doris DECIMAL 语义输出；compat 维持 SQLite 结果即可）。
        value = self.one("SELECT 1.5 / 2")
        self.assertEqual(value, 0.75)
        # 除零 NULL（对照）。
        self.assertIsNone(self.one("SELECT 1.0 / 0"))

    # ------------------------------------------------ B: DIV、%、MOD
    def test_b_div_truncates_toward_zero(self) -> None:
        cases = [("SELECT 5 DIV 2", 2), ("SELECT -5 DIV 2", -2),
                 ("SELECT 5 DIV -2", -2), ("SELECT 5 DIV 2.5", 2),
                 ("SELECT 5.5 DIV 2", 2), ("SELECT '2' DIV 2", 1)]
        for sql, expected in cases:
            self.assertEqual(self.one(sql), expected, sql)
        self.assertIsNone(self.one("SELECT 7 DIV 0"))
        self.assertIsNone(self.one("SELECT 'abc' DIV 2"))
        # 文本列 DIV → BIGINT（失败为 NULL）。
        self.assertEqual(self.one(
            "SELECT vc DIV 2 FROM tp WHERE id = 1"), 1)
        self.assertIsNone(self.one(
            "SELECT vc DIV 2 FROM tp WHERE id = 2"))

    def test_b_mod_follows_dividend_sign(self) -> None:
        cases = [("SELECT 7 % 3", 1), ("SELECT -7 % 3", -1),
                 ("SELECT 7 % -3", 1), ("SELECT 7.5 % 2", 1.5),
                 ("SELECT 7 % 2.5", 2.0), ("SELECT 7.9 % 2", 1.9),
                 ("SELECT MOD(7, 3)", 1), ("SELECT MOD(-7, 3)", -1),
                 ("SELECT MOD(7.5, 2)", 1.5)]
        for sql, expected in cases:
            self.assertEqual(self.one(sql), expected, sql)
        self.assertIsNone(self.one("SELECT 7 % 0"))
        self.assertIsNone(self.one("SELECT 7.5 % 0"))

    # ------------------------------------------------ C: 文本列/参数参与算术
    def test_c_text_column_arithmetic_is_double(self) -> None:
        # '2' 列：vc + 1 -> 3；'1abc' -> NULL。
        self.assertEqual(self.one(
            "SELECT vc + 1 FROM tp WHERE id = 1"), 3.0)
        self.assertEqual(self.one(
            "SELECT 1 + vc FROM tp WHERE id = 1"), 3.0)
        self.assertEqual(self.one(
            "SELECT vc - 1 FROM tp WHERE id = 1"), 1.0)
        self.assertEqual(self.one(
            "SELECT vc * 2 FROM tp WHERE id = 1"), 4.0)
        self.assertEqual(self.one(
            "SELECT vc / 2 FROM tp WHERE id = 1"), 1.0)
        self.assertEqual(self.one(
            "SELECT 2 / vc FROM tp WHERE id = 1"), 1.0)
        self.assertEqual(self.one(
            "SELECT vc % 3 FROM tp WHERE id = 1"), 2.0)
        self.assertEqual(self.one(
            "SELECT - vc FROM tp WHERE id = 1"), -2.0)
        self.assertEqual(self.one(
            "SELECT vc + vc FROM tp WHERE id = 1"), 4.0)
        self.assertEqual(self.one(
            "SELECT vc * '2' FROM tp WHERE id = 1"), 4.0)
        self.assertEqual(self.one(
            "SELECT vc / '2' FROM tp WHERE id = 1"), 1.0)
        # 失败为 NULL（'1abc' 等）。
        for sql in ("SELECT vc + 1", "SELECT 1 + vc", "SELECT vc * 2",
                    "SELECT vc / 2", "SELECT - vc"):
            self.assertIsNone(self.one(
                f"{sql} FROM tp WHERE id = 2"), sql)
        # 结果声明为 DOUBLE（协议文本 3 而非 3.0）。
        self.assertEqual(self.session.execute(
            "SELECT vc + 1 FROM tp WHERE id = 1").column_types, ["DOUBLE"])
        # DOUBLE 列 + 字符串字面量 → DOUBLE。
        self.assertEqual(self.one(
            "SELECT dbl + '1' FROM tp WHERE id = 1"), 3.5)
        self.assertEqual(self.one(
            "SELECT dbl + '1' FROM tp WHERE id = 2"), -1.5)

    def test_c_text_column_runtime_grammar(self) -> None:
        # 运行时文法与比较时的 CAST(vc AS double) 一致（r1 宽松文法）。
        # D-b4 g12 更正（修前编码了错误行为）：'nan' 列参与算术按 IEEE
        # NaN 传播（DORIS_DBL_* 文本载体 'NaN'），不再置 NULL。
        expectations = {" 1 ": 1.0, "1e2": 100.0, ".5": 0.5,
                        "01": 1.0, "+1": 1.0, "1.2.3": None, "1,000": None,
                        "inf": math.inf, "nan": "NaN", "0x10": None,
                        "１": None}
        for text, expected in expectations.items():
            value = self.one(
                "SELECT vc + 0 FROM t_str WHERE vc = ?", [text])
            if expected is None:
                self.assertIsNone(value, text)
            elif expected == math.inf:
                self.assertTrue(math.isinf(value) and value > 0, text)
            elif expected == "NaN":
                self.assertEqual(value, "NaN", text)
            else:
                self.assertEqual(value, expected, text)

    # ------------------------------------------------ D: 字符串字面量直接算术
    def test_d_unparseable_literals_raise(self) -> None:
        # + - * % 与 MOD()：无法解析的字面量报 1105（消息同 Doris）。
        for sql in ("SELECT 'a' + 'b'", "SELECT '' + 1",
                    "SELECT '1abc' + 1", "SELECT 1 + 'abc'",
                    "SELECT 'abc' % 2", "SELECT MOD('abc', 2)",
                    "SELECT -'abc'", "SELECT ' 1 ' + 0",
                    "SELECT '1.0 ' + 0", "SELECT '0x10' + 0",
                    "SELECT '1,000' + 0", "SELECT 'inf' + 0",
                    "SELECT 'nan' + 0", "SELECT '1_000' + 0",
                    "SELECT '- 1' + 0", "SELECT '1.2.3' + 0"):
            with self.assertRaises(DorisError, msg=sql) as context:
                self.one(sql)
            self.assertEqual(context.exception.code, 1105, sql)
            self.assertIn("cannot be cast to double",
                          context.exception.message, sql)

    def test_d_parseable_literals_follow_operand_form(self) -> None:
        # 整数字面量形式 → 整数运算；其它 → DOUBLE；溢出 → ±Infinity。
        self.assertEqual(self.one("SELECT '1' + 0"), 1)
        self.assertEqual(self.one("SELECT '01' + 0"), 1)
        self.assertEqual(self.one("SELECT '+1' + 0"), 1)
        self.assertEqual(self.one("SELECT '9007199254740993' + 0"),
                         9007199254740993)
        self.assertEqual(self.one("SELECT -'1'"), -1)
        self.assertEqual(self.one("SELECT '1' + '2'"), 3.0)
        self.assertEqual(self.one("SELECT '1.5' * '2'"), 3.0)
        self.assertEqual(self.one("SELECT '1e2' + 0"), 100.0)
        self.assertEqual(self.one("SELECT '.5' + 0"), 0.5)
        self.assertEqual(self.one("SELECT '1.' + 0"), 1.0)
        self.assertTrue(math.isinf(self.one("SELECT '1e400' + 0")))
        self.assertTrue(math.isinf(self.one("SELECT '-1e400' + 0")))
        # Unicode 数字字面量：常量折叠为 NULL（与列值 NULL 语义一致）。
        self.assertIsNone(self.one("SELECT '１' / 1"))
        # 一元正号（D-b5 g2 实测）：真实 Doris 常量折叠为数值
        #（列标签也是折叠常量；线上文本与字符串载体同为 '1'）。
        self.assertEqual(self.one("SELECT +'1'"), 1)
        # / 与 DIV、函数：无法解析 → NULL（不报错）。
        self.assertIsNone(self.one("SELECT 'abc' / 2"))
        self.assertIsNone(self.one("SELECT 'abc' DIV 2"))
        self.assertIsNone(self.one("SELECT ABS('abc')"))
        self.assertIsNone(self.one("SELECT SQRT('abc')"))
        self.assertIsNone(self.one("SELECT POW('abc', 2)"))
        self.assertIsNone(self.one("SELECT ROUND('abc')"))
        self.assertIsNone(self.one("SELECT FLOOR('abc')"))

    # ------------------------------------------------ E: 日期与数值的算术
    def test_e_date_arithmetic_is_compact_integer_math(self) -> None:
        # 2024-01-31 → 20240131 参与数值运算，不是日期推进。
        cases = [
            ("SELECT dt + 1 FROM tp WHERE id = 1", 20240132),
            ("SELECT dt - 1 FROM tp WHERE id = 1", 20240130),
            ("SELECT dt * 2 FROM tp WHERE id = 1", 40480262),
            ("SELECT dt + 1.5 FROM tp WHERE id = 1", 20240132.5),
            ("SELECT dt + 1.9 FROM tp WHERE id = 1", 20240132.9),
            ("SELECT dt + 1.0 FROM tp WHERE id = 1", 20240132.0),
            ("SELECT dt + '1' FROM tp WHERE id = 1", 20240132.0),
            ("SELECT dt / 2 FROM tp WHERE id = 1", 10120065.5),
            ("SELECT dt + 1.9 FROM tp WHERE id = 1", 20240132.9),
            ("SELECT dt + 100000000 FROM tp WHERE id = 1", 120240131),
            ("SELECT dt - dt FROM tp WHERE id = 1", 0),
            ("SELECT dt - dt FROM tp WHERE id = 2", 0),
            ("SELECT dt + NULL FROM tp WHERE id = 1", None),
            # 夹具 dtt = '2024-01-31 10:20:31' → 紧凑数 20240131102031；
            # 任务书的 …030/…031 对应其秒值不同的夹具（模型一致：紧凑数学）。
            ("SELECT dtt + 1 FROM tp WHERE id = 1", 20240131102032),
            ("SELECT dtt - 1 FROM tp WHERE id = 1", 20240131102030),
            ("SELECT dtt3 + 1 FROM tp WHERE id = 1", 20240131102032),
            ("SELECT dt - '2024-01-01' FROM tp WHERE id = 2",
             None),
        ]
        for sql, expected in cases:
            value = self.one(sql)
            if expected is None:
                self.assertIsNone(value, sql)
            else:
                self.assertEqual(value, expected, sql)
        # 负例：2024-01-01 - 2024-01-31 → -30（数值差）。
        self.assertEqual(self.one(
            "SELECT t1.dt - t2.dt FROM tp t1 JOIN tp t2 "
            "ON t1.id = 2 AND t2.id = 1"), -30)
        # WHERE 命中。
        self.assertEqual(self.ids(
            "SELECT id FROM tp WHERE dt + 0 = 20240131"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM tp WHERE dtt + 0 = 20240101000000"), [2])
        # D-b2 E2：INTERVAL 形式已支持（真实 Doris 语义：DATE 输入 + DAY
        # 及以上为 DATE 文本；+ SECOND 提升为 DATETIME）。
        self.assertEqual(self.one(
            "SELECT dt + INTERVAL 1 DAY FROM tp WHERE id = 1"), "2024-02-01")
        self.assertEqual(self.one(
            "SELECT dtt + INTERVAL 1 SECOND FROM tp WHERE id = 2"),
            "2024-01-01 00:00:01")
        self.assertEqual(self.one(
            "SELECT dt + INTERVAL 1 SECOND FROM tp WHERE id = 2"),
            "2024-01-01 00:00:01")

    # ------------------------------------------------ F: 数值函数参数
    def test_f_text_column_function_args(self) -> None:
        # '2' 列：ABS → 2；SQRT → 1.414…；POW(vc, 2) → 4；MOD → 2.0；
        # ROUND(vc, 2) → 2.00（DECIMAL 尾零）；ROUND(vc) → 2；FLOOR → 2；
        # CEIL → 2；'1abc' 一律 NULL。
        self.assertEqual(self.one(
            "SELECT ABS(vc) FROM tp WHERE id = 1"), 2.0)
        self.assertEqual(self.one(
            "SELECT SQRT(vc) FROM tp WHERE id = 1"), 2.0 ** 0.5)
        self.assertEqual(self.one(
            "SELECT POW(vc, 2) FROM tp WHERE id = 1"), 4.0)
        self.assertEqual(self.one(
            "SELECT MOD(vc, 3) FROM tp WHERE id = 1"), 2.0)
        self.assertEqual(self.one(
            "SELECT ROUND(vc, 2) FROM tp WHERE id = 1"), "2.00")
        self.assertEqual(self.one(
            "SELECT ROUND(vc) FROM tp WHERE id = 1"), 2)
        self.assertEqual(self.one(
            "SELECT FLOOR(vc) FROM tp WHERE id = 1"), 2)
        self.assertEqual(self.one(
            "SELECT CEIL(vc) FROM tp WHERE id = 1"), 2)
        for sql in ("SELECT ABS(vc)", "SELECT SQRT(vc)", "SELECT POW(vc, 2)",
                    "SELECT ROUND(vc)", "SELECT FLOOR(vc)", "SELECT CEIL(vc)"):
            self.assertIsNone(self.one(
                f"{sql} FROM tp WHERE id = 2"), sql)

    def test_f_numeric_round_floor_ceil_truncate(self) -> None:
        cases = [
            ("SELECT ROUND(2.5)", 3), ("SELECT ROUND(-2.5)", -3),
            ("SELECT ROUND(2.4)", 2), ("SELECT ROUND(2.5, 0)", 3),
            ("SELECT ROUND(2.345, 2)", "2.35"),
            ("SELECT ROUND(2.3449, 2)", "2.34"),
            ("SELECT ROUND(-0.5)", -1),
            ("SELECT ROUND(123.456, -1)", 120),
            ("SELECT FLOOR(1.5)", 1), ("SELECT FLOOR(-1.5)", -2),
            ("SELECT CEIL(-1.5)", -1), ("SELECT CEILING(1.1)", 2),
            ("SELECT TRUNCATE(1.29, 1)", "1.2"),
            ("SELECT TRUNCATE(-1.29, 1)", -1.2),
            ("SELECT TRUNCATE(1e0, 1)", 1),
            ("SELECT TRUNCATE(1.29)", 1),
        ]
        for sql, expected in cases:
            value = self.one(sql)
            # D-b4 P2-3：浮点输入返回浮点载体（协议文本一致）；整值/文本
            # 期望按数值比较（'2.35' 文本载体保留 str 语义）。
            if isinstance(expected, str):
                self.assertEqual(str(value), expected, sql)
            elif isinstance(value, str):
                # 浮点/文本载体：按 DOUBLE 文本数值比较（协议一致）。
                self.assertEqual(float(value), float(expected), sql)
            else:
                self.assertEqual(value, expected, sql)

    def test_f_numeric_math_functions(self) -> None:
        cases = [
            ("SELECT ABS(-2)", 2), ("SELECT ABS(-2.5)", 2.5),
            ("SELECT SIGN(-2)", -1), ("SELECT SIGN(0)", 0),
            ("SELECT SIGN(-0.5)", -1),
            ("SELECT SQRT(16)", 4.0), ("SELECT POW(2, 10)", 1024.0),
            ("SELECT POWER(2, 0.5)", 2 ** 0.5),
            ("SELECT MOD(7, 3)", 1), ("SELECT MOD(7.5, 2)", 1.5),
            ("SELECT LN(1)", 0.0),
            ("SELECT LOG(2, 8)", 3.0), ("SELECT LOG2(8)", 3.0),
            ("SELECT LOG10(1000)", 3.0),
        ]
        for sql, expected in cases:
            value = self.one(sql)
            if isinstance(expected, float):
                self.assertAlmostEqual(value, expected, places=12, msg=sql)
            else:
                self.assertEqual(value, expected, sql)
        # EXP(1) 尾数已知差异（真实 …455，compat math.exp …45）。
        self.assertAlmostEqual(self.one("SELECT EXP(1)"),
                               2.718281828459045, places=15)

    # ------------------------------------------------ G: 字面量/参数 × 数值比较
    def test_g_string_literal_vs_numeric_literal(self) -> None:
        cases = [
            ("SELECT '1' = 1", 1), ("SELECT '1' = 1.0", 1),
            ("SELECT '1.0' = 1", 1), ("SELECT '01' = 1", 1),
            ("SELECT '1 ' = 1", 1), ("SELECT '1' = '1.0'", 0),
            ("SELECT 'abc' = 1", None), ("SELECT 'abc' <> 1", None),
            ("SELECT 1 IN ('1')", 1), ("SELECT '1' IN (1)", 1),
            ("SELECT 1.0 IN ('1')", 1),
            ("SELECT '1.5' > 1", 1), ("SELECT '10' > 9", 1),
            ("SELECT 'abc' > 1", None), ("SELECT '9' < '10'", 0),
            ("SELECT 2 BETWEEN '1' AND '3'", 1),
            ("SELECT '2' BETWEEN '1' AND '3'", 1),
        ]
        for sql, expected in cases:
            value = self.one(sql)
            if expected is None:
                self.assertIsNone(value, sql)
            else:
                self.assertEqual(value, expected, sql)

    def test_g_string_parameter_vs_numeric(self) -> None:
        # 实测（19030，+08:00，G 参数说明）：字符串参数 × 数值字面量同
        # 规则（协议级对照见 impl_d_b 矩阵；param 经 NUM_CMP 绑定一次，
        # 不复制 ?）。IN 形式因参数不可复制保持 SQLite 数值亲和比较
        # （'1' IN (1, 2) -> 1，SQLite 亲和结果与真实一致）。
        self.assertEqual(self.one("SELECT ? = 1", ["1"]), 1)
        self.assertEqual(self.one("SELECT ? = 1", ["1.0"]), 1)
        self.assertIsNone(self.one("SELECT ? = 1", ["abc"]))
        self.assertEqual(self.one("SELECT ? > 1", ["1.5"]), 1)
        self.assertEqual(self.one("SELECT ? IN (1, 2)", ["1"]), 1)
        # 对照：字符串参数 × 文本列保持文本比较（既有行为不回退）。
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc = ? ORDER BY id LIMIT 2",
            ["1"]), [1])

    # ------------------------------------------------ H: BIGINT 溢出回绕（可选）
    def test_h_bigint_overflow_wraps(self) -> None:
        # 实测（19030）：BIGINT 算术按 64 位回绕；INT 提升为 BIGINT 不回绕。
        self.assertEqual(self.one("SELECT 9223372036854775807 + 1"),
                         -9223372036854775808)
        self.assertEqual(self.one("SELECT 9223372036854775807 * 2"), -2)
        self.assertEqual(self.one("SELECT -9223372036854775808 - 1"),
                         9223372036854775807)
        self.assertEqual(self.one("SELECT 2147483647 + 1"), 2147483648)
        self.assertEqual(self.one("SELECT 2147483647 * 2"), 4294967294)

    # ------------------------------------------------ I: || 是逻辑或
    def test_i_double_pipe_is_logical_or(self) -> None:
        cases = [
            ("SELECT 'a' || 'b'", None),
            ("SELECT 'a' || 'b' || 'c'", None),
            ("SELECT 'ab' || ''", None),
            ("SELECT 1 || 0", 1), ("SELECT 0 || 0", 0),
            ("SELECT 0 || 1", 1), ("SELECT 2 || 0", 1),
            ("SELECT 2 || 3", 1), ("SELECT -1 || 0", 1),
            ("SELECT 0.5 || 0", 1), ("SELECT 1 || 1", 1),
            ("SELECT 1 || NULL", 1), ("SELECT NULL || 0", None),
            ("SELECT NULL || 1", 1), ("SELECT NULL || NULL", None),
            ("SELECT '1' || '0'", 1), ("SELECT '1' || 'abc'", 1),
            ("SELECT 'true' || 0", 1), ("SELECT '0' || '0'", 0),
            ("SELECT (1 = 1) || (1 = 0)", 1),
            ("SELECT CASE WHEN 1 = 1 THEN 'x' END || 0", None),
            ("SELECT CASE WHEN 1 = 1 THEN '1' END || 0", 1),
        ]
        for sql, expected in cases:
            value = self.one(sql)
            if expected is None:
                self.assertIsNone(value, sql)
            else:
                self.assertEqual(value, expected, sql)

    def test_i_double_pipe_in_positions(self) -> None:
        # WHERE / UPDATE SET / 参数位置。
        self.assertEqual(self.ids(
            "SELECT id FROM t_uni WHERE v = 1 || 0 ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_uni WHERE v = 0 || 0"), [])
        self.session.execute(
            "UPDATE t_uni SET v = 1 || 0 WHERE id = 2")
        self.assertEqual(self.ids(
            "SELECT v FROM t_uni WHERE id = 2"), [1])
        self.assertEqual(self.one("SELECT ? || 0", ["1"]), 1)
        self.assertIsNone(self.one("SELECT ? || 0", ["abc"]))

    # ------------------------------------------------ J: 零长度文本类型
    def test_j_char_zero_returns_empty_string(self) -> None:
        # 实测（19030）：CHAR(0)/VARCHAR(0) → 空串（D-a2 现状不截断）。
        self.assertEqual(self.one("SELECT CAST('abc' AS CHAR(0))"), "")
        self.assertEqual(self.one("SELECT CAST(12345 AS VARCHAR(0))"), "")
        self.assertEqual(self.one(
            "SELECT CAST(CONCAT('a', 'b') AS CHAR(0))"), "")
        self.assertIsNone(self.one("SELECT CAST(NULL AS CHAR(0))"))

    # ------------------------------------------------ K: 协议文本渲染衔接
    def test_k_double_rendering_for_new_arithmetic(self) -> None:
        # A/C 落地后：1 / 2、文本列参与算术在协议层渲染为 2 而非 2.0
        # （声明 DOUBLE）；DECIMAL 字面量算术不声明 DOUBLE（1.0 + 0 的
        # 文本仍是 1.0，已知范围外）。
        from tests.doris.helper import DorisServer
        with DorisServer(timezone_offset="+08:00") as server:
            client = server.connect()
            try:
                for sql, expected in [
                        ("SELECT 7 / 2", "3.5"),
                        ("SELECT 1 / 2", "0.5"),
                        ("SELECT 1 / 3", "0.3333333333333333"),
                        ("SELECT 4 / 2", "2"),
                        ("SELECT 2 / 0", None),
                        # DECIMAL 字面量算术（D-b5 五）：载体走逐对路径，
                        # SQLite REAL 文本保留 scale——与真实 Doris 一致。
                        ("SELECT 1.0 + 0", "1.0")]:
                    self.assertEqual(client.query(sql).rows, [[expected]],
                                     sql)
            finally:
                client.close()


    # ------------------------------------------------ D-b2 Z1: UDF 不抛异常
    def test_z1_special_values_never_raise(self) -> None:
        # t_s/t_z 全部坏值 × 运算符/函数：任何一行都不允许让查询失败
        # （修前：inf/nan 进 %/DIV/MOD/ROUND/FLOOR/CEIL/TRUNCATE 会抛
        # "user-defined function raised exception"）。期望值以 19030
        # 协议原始文本实测。
        cases = [
            ("SELECT 'inf' DIV 2", None), ("SELECT 'nan' DIV 2", None),
            ("SELECT FLOOR('inf')", None), ("SELECT CEIL('nan')", None),
            ("SELECT ROUND('inf', 2)", None),
            ("SELECT TRUNCATE('inf', 1)", None),
            ("SELECT SQRT(-1.5)", None), ("SELECT SQRT('nan')", "NaN"),
            ("SELECT SQRT(1e30)", 1000000000000000.0),
            ("SELECT POW('nan', 2)", "NaN"),
            ("SELECT ABS('nan')", "NaN"),
            ("SELECT SIGN('nan')", 1), ("SELECT SIGN('inf')", 1),
            ("SELECT SIGN('abc')", None),
            # 字面量形式 'inf'/'nan' 参与 % / MOD 按实测报 1105（D 组）；
            # 列形式走运行时 NaN 载体，见 test_z1_special_value_columns。
            ("SELECT ROUND(1e30)", "1000000000000000000000000000000"),
            ("SELECT FLOOR(1e30)", "1000000000000000000000000000000"),
            ("SELECT CEIL(1e30)", "1000000000000000000000000000000"),
            ("SELECT ABS(1e30)", "1000000000000000000000000000000"),
            ("SELECT ABS('inf')", float("inf")),
            ("SELECT SQRT('inf')", float("inf")),
            ("SELECT 1e308 * 10", float("inf")),
            ("SELECT 0.0 / 0.0", None),
            ("SELECT 'nan' / 2", "NaN"), ("SELECT 2 / 'nan'", "NaN"),
            ("SELECT POW(0, -1)", float("inf")),
        ]
        for sql, expected in cases:
            value = self.one(sql)
            if isinstance(expected, str):
                self.assertEqual(value, expected, sql)
            elif expected is None:
                self.assertIsNone(value, sql)
            else:
                self.assertEqual(value, expected, sql)

    def test_z1_special_value_columns(self) -> None:
        # 文本列 'inf'/'nan' 的算术与函数（19030 实测：值以 NaN/Infinity
        # 文本载体；字面量形式按 D 组报 1105，列形式不报错）。
        cases = [
            ("SELECT vc % 3 FROM t_z WHERE vc = 'inf'", "NaN"),
            ("SELECT vc % 3 FROM t_z WHERE vc = 'nan'", "NaN"),
            ("SELECT MOD(vc, 2) FROM t_z WHERE vc = 'inf'", "NaN"),
            ("SELECT MOD(vc, 2) FROM t_z WHERE vc = 'nan'", "NaN"),
            ("SELECT ABS(vc) FROM t_z WHERE vc = 'nan'", "NaN"),
            ("SELECT vc DIV 2 FROM t_z WHERE vc = 'inf'", None),
            ("SELECT SQRT(vc) FROM t_z WHERE vc = 'inf'", float("inf")),
            ("SELECT POW(vc, 2) FROM t_z WHERE vc = 'inf'", float("inf")),
            ("SELECT ABS(vc) FROM t_z WHERE vc = 'inf'", float("inf")),
        ]
        for sql, expected in cases:
            self.assertEqual(self.one(sql), expected, sql)
        with self.assertRaises(DorisError) as raised:
            self.session.execute("SELECT 'inf' % 3")
        self.assertEqual(raised.exception.code, 1105)

    def test_z1_special_value_columns_full_scan(self) -> None:
        # 全部 24 个文本值 × 每个运算符/函数逐行跑通（无任何行让查询失败；
        # 修前一行坏值让整条查询报 user-defined function raised exception）。
        expressions = ["vc + 1", "vc - 1", "vc * 2", "vc / 2", "2 / vc",
                       "vc % 3", "vc DIV 2", "- vc",
                       "ABS(vc)", "SQRT(vc)", "POW(vc, 2)", "MOD(vc, 2)",
                       "SIGN(vc)", "ROUND(vc)", "ROUND(vc, 2)",
                       "FLOOR(vc)", "CEIL(vc)", "TRUNCATE(vc, 1)"]
        for expression in expressions:
            rows = self.session.execute(
                f"SELECT id, {expression} FROM t_str ORDER BY id").rows
            self.assertEqual(len(rows), len(_VARIANTS), expression)

    def test_z1_largeint_carrier_is_text_beyond_int64(self) -> None:
        # 超过 int64 量级的结果一律以文本返回（SQLite 无法承载；修前
        # ABS(li) 直接触发 'string or blob too big' 8 MiB 限制）。
        self.assertEqual(self.one(
            "SELECT ABS(li) FROM t_z WHERE id = 1"), 9007199254740993)
        self.assertEqual(self.one(
            "SELECT ABS(li) FROM t_z WHERE id = 2"),
            "123456789012345678901234567890")
        self.assertEqual(self.one(
            "SELECT ABS(CAST('-123456789012345678901234567890' "
            "AS LARGEINT))"), "123456789012345678901234567890")
        self.assertEqual(self.one(
            "SELECT FLOOR(CAST('-123456789012345678901234567890' "
            "AS LARGEINT))"), "-123456789012345678901234567890")

    # ------------------------------------------------ D-b2 Z2: 大数值精度
    def test_z2_decimal_literals_keep_exact_digits(self) -> None:
        # SQLite 先把字面量读成 double 会丢精度（修前 FLOOR 得 …994）；
        # 实测 FLOOR(9007199254740993.7) -> 9007199254740993。
        self.assertEqual(self.one("SELECT FLOOR(9007199254740993.7)"),
                         9007199254740993)
        self.assertEqual(self.one("SELECT ROUND(9007199254740993.4)"),
                         9007199254740993)
        self.assertEqual(self.one("SELECT CEIL(9007199254740992.2)"),
                         9007199254740993)
        self.assertEqual(self.one("SELECT ROUND(12345678901234567890.5)"),
                         "12345678901234567891")
        self.assertEqual(self.one("SELECT CEIL('-9007199254740993')"),
                         -9007199254740993)
        self.assertEqual(self.one("SELECT MOD(9007199254740993, "
                                  "1000000007)"), 191690600)
        self.assertEqual(self.one(
            "SELECT ABS(CAST(-9007199254740993 AS BIGINT))"),
            9007199254740993)

    def test_z2_text_columns_use_exact_decimal(self) -> None:
        # 文本列进 ROUND/FLOOR/CEIL/TRUNCATE 按精确十进制解析（19030 实测
        # 文本含 scale 尾零：'9007199254740993' TRUNCATE 1 位 -> …993.0）。
        cases = [
            ("ROUND(vc, 2)", "1", "1.00"),
            ("ROUND(vc, 2)", "1e2", "100.00"),
            ("ROUND(vc)", "1e2", 100),
            ("FLOOR(vc)", "1e2", 100),
            ("CEIL(vc)", "1e2", 100),
            ("TRUNCATE(vc, 1)", "1e2", "100.0"),
            ("TRUNCATE(vc, 1)", "1", "1.0"),
            ("ROUND(vc, 2)", "-1.5", "-1.50"),
            ("ROUND(vc)", "-1.5", -2),
            ("FLOOR(vc)", "-1.5", -2),
            ("CEIL(vc)", "-1.5", -1),
            ("TRUNCATE(vc, 1)", "-1.5", "-1.5"),
            ("TRUNCATE(vc, 1)", "1.5", "1.5"),
            ("ROUND(vc, 2)", "1.00000000000000000001", "1.00"),
            ("FLOOR(vc)", "1.00000000000000000001", 1),
        ]
        for expression, variant, expected in cases:
            self.assertEqual(
                self.one(f"SELECT {expression} FROM t_z WHERE vc = "
                         f"'{variant}'"), expected,
                f"{expression} vc='{variant}'")

    # ------------------------------------------------ D-b2 Z3: 协议文本
    def test_z3_double_wire_text_rules(self) -> None:
        # 列除法：整值 < 1e16 按整数文本，>= 1e16 走科学计数；
        # 聚合 DOUBLE 声明；NaN/Infinity 聚合以文本返回（修前
        # SUM(CAST('nan' AS DOUBLE)) -> '0.0'、MAX('inf') -> 'inf'）。
        from tests.doris.helper import DorisServer
        with DorisServer(timezone_offset="+08:00") as server:
            client = server.connect()
            client.query("CREATE DATABASE z3")
            client.query("USE z3")
            client.query(
                "CREATE TABLE t3 (id INT, bi BIGINT, vc VARCHAR(40)) "
                "DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1")
            client.query(
                "INSERT INTO t3 VALUES (1, -9007199254740993, '1'), "
                "(2, 9223372036854775807, '2')")
            for sql, expected in [
                    ("SELECT bi / 2 FROM t3 ORDER BY id",
                     [["-4503599627370496"], ["4.611686018427388e+18"]]),
                    ("SELECT bi DIV 2 FROM t3 ORDER BY id",
                     [["-4503599627370496"], ["4611686018427387903"]]),
                    ("SELECT SUM(vc + 0) FROM t3", [["3"]]),
                    ("SELECT MAX(vc * 2) FROM t3", [["4"]]),
                    ("SELECT SUM(CAST('nan' AS DOUBLE))", [["NaN"]]),
                    ("SELECT MAX(CAST('inf' AS DOUBLE))", [["Infinity"]]),
                    ("SELECT SUM(CAST('1e400' AS DOUBLE))", [["Infinity"]]),
                    ("SELECT MIN(CAST('nan' AS DOUBLE))", [["NaN"]])]:
                self.assertEqual(client.query(sql).rows, expected, sql)
            client.close()

    # ------------------------------------------------ D-b2 Z4: 列算术回绕
    def test_z4_bigint_column_arithmetic_wraps(self) -> None:
        # Z4：BIGINT 列 + 1 / * 2 与字面量一致按 64 位回绕（修前 SQLite
        # 提升为 REAL：9.223372036854776e+18）；NULL 传播；整数参数同。
        self.assertEqual(self.one(
            "SELECT bi + 1 FROM t_z WHERE id = 1"), -9223372036854775808)
        self.assertEqual(self.one("SELECT bi * 2 FROM t_z WHERE id = 1"),
                         -2)
        self.assertEqual(self.one(
            "SELECT bi - 1 FROM t_z WHERE id = 1"), 9223372036854775806)
        self.assertIsNone(self.one("SELECT bi + 1 FROM t_z WHERE id = 3"))
        self.assertEqual(self.one("SELECT bi + ? FROM t_z WHERE id = 2",
                                  [1]), -9007199254740992)
        self.assertEqual(self.one(
            "SELECT bi - 1 FROM t_z WHERE id = 2"), -9007199254740994)

    def test_z4_sum_abs_bigint_promotes_largeint(self) -> None:
        # SUM(ABS(bi)) 之和超过 int64 时真实返回该数（BIGINT 求和提升
        # LARGEINT）；修前 compat 报 integer overflow。
        from tests.doris.helper import DorisServer
        with DorisServer(timezone_offset="+08:00") as server:
            client = server.connect()
            client.query("CREATE DATABASE z4")
            client.query("USE z4")
            client.query(
                "CREATE TABLE t4 (id INT, bi BIGINT) "
                "DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1")
            client.query(
                "INSERT INTO t4 VALUES (1, 123), "
                "(2, -9007199254740993), (3, 9223372036854775807)")
            self.assertEqual(client.query(
                "SELECT SUM(ABS(bi)) FROM t4 WHERE id IN (1, 2, 3)").rows,
                [["9232379236109516923"]])
            self.assertEqual(client.query(
                "SELECT SUM(bi) FROM t4 WHERE id IN (1, 2)").rows,
                [["-9007199254740870"]])
            client.close()

    def test_z4_largeint_column_arithmetic_is_exact(self) -> None:
        # 实测（19030）：LARGEINT 列的 + - * % DIV 是精确 int128 语义
        # （li + 1 -> 9007199254740994、30 位 * 2 原样）；仅 `/` 走 DOUBLE
        # （修前报 'DorisCompat v1 暂不支持 LARGEINT 算术表达式'）。
        self.assertEqual(self.one(
            "SELECT li / 2 FROM t_z WHERE id = 1"), 4503599627370496.0)
        self.assertEqual(self.one(
            "SELECT li + 1 FROM t_z WHERE id = 1"), 9007199254740994)
        self.assertEqual(self.one(
            "SELECT li % 3 FROM t_z WHERE id = 1"), 0)
        self.assertEqual(self.one(
            "SELECT li DIV 2 FROM t_z WHERE id = 1"), 4503599627370496)
        self.assertEqual(self.one(
            "SELECT li * 2 FROM t_z WHERE id = 1"), 18014398509481986)
        self.assertEqual(self.one(
            "SELECT li + 1 FROM t_z WHERE id = 2"),
            "-123456789012345678901234567889")
        self.assertEqual(self.one(
            "SELECT li * 2 FROM t_z WHERE id = 2"),
            "-246913578024691357802469135780")
        self.assertEqual(self.one(
            "SELECT li DIV 2 FROM t_z WHERE id = 2"),
            "-61728394506172839450617283945")

    # ------------------------------------------------ D-b2 Z5: 范围外
    def test_z5_known_differences_are_stable(self) -> None:
        # 范围外（记 docs/doris.md）：MOD(1e1, 3) 的 DECIMAL 字面量族整数
        # 文本（compat 1.0）。
        self.assertEqual(self.one("SELECT MOD(1e1, 3)"), 1.0)

    def test_g12_nan_column_arithmetic_propagates(self) -> None:
        # D-b4 g12 更正（修前编码了错误行为"NaN 不传播"）：文本列
        # vc='nan' 参与 + - * 与一元负号按 IEEE NaN 传播（19030 实测
        # vc + 1 -> NaN；DORIS_DBL_* 运行时载体）。
        self.assertEqual(self.one(
            "SELECT vc + 1 FROM t_z WHERE vc = 'nan'"), "NaN")


    # ------------------------------------------------ D-b3 Y1-Y4/W1-W3:
    # 服务端 prepared 字符串参数（19030 MyClient COM_STMT_PREPARE/EXECUTE
    # 直连实测，期望值以 db3_real_probe.py 输出为准）。
    def test_db3_binary_protocol_string_params(self) -> None:
        from tests.doris.helper import DorisServer
        with DorisServer(timezone_offset="+08:00") as server:
            client = server.connect()
            client.query("CREATE DATABASE db3t")
            client.query("USE db3t")
            client.query(
                "CREATE TABLE t_s (id INT, vc VARCHAR(40)) "
                "DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1")
            client.query(
                "INSERT INTO t_s VALUES (1, '1'), (2, '1.5'), (3, '1abc'), "
                "(4, 'inf'), (5, 'nan'), (6, ' 1 '), (7, '-1.5'), (8, '')")
            client.query(
                "CREATE TABLE ab (id INT, bi BIGINT) "
                "DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1")
            client.query(
                "INSERT INTO ab VALUES (1, 9223372036854775807), "
                "(2, -9223372036854775808)")

            def rows(sql, params):
                stmt_id, _ = client.prepare(sql)
                try:
                    result = client.execute(stmt_id, list(params))
                except QueryError as exc:
                    return (exc.code, exc.message)
                return [[str(v) for v in row] for row in result.rows]

            # ---- Y1：算术运算符走字面量规则
            y1_values = [
                ("SELECT ? + 1", ["1"], [["2"]]),
                ("SELECT ? + 1", ["+1"], [["2"]]),
                ("SELECT ? - 1", ["01"], [["0"]]),
                ("SELECT ? * 2", ["2"], [["4"]]),
                ("SELECT ? + 1", ["9007199254740993"],
                 [["9007199254740994"]]),
                ("SELECT 1 + ?", ["1"], [["2"]]),
                ("SELECT ? + ?", ["1", "2"], [["3.0"]]),
                ("SELECT ? + 1", ["1e2"], [["101.0"]]),
                ("SELECT ? + 1", [".5"], [["1.5"]]),
                ("SELECT ? + 1", ["1."], [["2.0"]]),
                ("SELECT ? + 1", ["1.00000000000000000001"], [["2.0"]]),
                ("SELECT ? + 1", ["1e400"], [["inf"]]),
                ("SELECT ? - 1", ["-1e400"], [["-inf"]]),
                ("SELECT ? + '1'", ["1"], [["2.0"]]),
                ("SELECT ? + 1", ["١"], [["None"]]),
                ("SELECT - ?", ["1"], [["-1"]]),
                ("SELECT - ?", ["1.5"], [["-1.5"]]),
                ("SELECT ? % 2", ["1"], [["1"]]),
                ("SELECT ? % 2", ["1.5"], [["1.5"]]),
                ("SELECT MOD(?, 2)", ["1"], [["1"]]),
                ("SELECT ? * 2", ["1e400"], [["inf"]]),
                ("SELECT ? / 2", ["abc"], [["None"]]),
                ("SELECT ? DIV 2", ["abc"], [["None"]]),
                ("SELECT SQRT(?)", ["abc"], [["None"]]),
                ("SELECT ROUND(?)", ["abc"], [["None"]]),
                ("SELECT ? / 2", ["1"], [["0.5"]]),
                ("SELECT ? DIV 2", ["2"], [["1"]]),
            ]
            for sql, params, expected in y1_values:
                self.assertEqual(rows(sql, params), expected, f"{sql} {params}")
            # 无法解析 -> EXECUTE 阶段 1105（消息同字面量算术）。
            for sql, params, value in [
                    ("SELECT ? + 1", [" 1 "], " 1 "),
                    ("SELECT ? + 1", ["abc"], "abc"),
                    ("SELECT ? + 1", ["1abc"], "1abc"),
                    ("SELECT ? + 1", ["inf"], "inf"),
                    ("SELECT ? + 1", ["nan"], "nan"),
                    ("SELECT ? + 1", ["0x10"], "0x10"),
                    ("SELECT ? + 1", ["1_000"], "1_000"),
                    ("SELECT - ?", [" 1 "], " 1 "),
                    ("SELECT - ?", ["abc"], "abc"),
                    ("SELECT ? % 2", [" 1 "], " 1 "),
                    ("SELECT MOD(?, 2)", [" 1 "], " 1 ")]:
                code, message = rows(sql, params)
                self.assertEqual(code, 1105, f"{sql} {params}")
                self.assertEqual(
                    message,
                    f"string literal '{value}' cannot be cast to double",
                    f"{sql} {params}")
            self.assertEqual(rows("SELECT ? + 0 = 1", [" 1 "]),
                             (1105, "string literal ' 1 ' cannot be cast "
                                    "to double"))

            # ---- Y3：函数走列值规则
            y3_values = [
                ("SELECT ABS(?)", [" 1 "], [["1.0"]]),
                ("SELECT ABS(?)", ["inf"], [["inf"]]),
                ("SELECT ABS(?)", ["abc"], [["None"]]),
                ("SELECT ABS(?)", ["1"], [["1.0"]]),
                ("SELECT ABS(?)", ["-2"], [["2.0"]]),
                ("SELECT ABS(?)", ["1abc"], [["None"]]),
                # 二进制协议两侧同为 'nan'（float 解码）；文本协议两侧
                # 同为 'NaN'（D-a X4 渲染）。
                ("SELECT ABS(?)", ["nan"], [["nan"]]),
            ]
            for sql, params, expected in y3_values:
                self.assertEqual(rows(sql, params), expected, f"{sql} {params}")

            # ---- Y2：比较（无表）
            y2_values = [
                ("SELECT ? = 1", [" 1 "], [["1"]]),
                ("SELECT ? > 0", [" 1 "], [["1"]]),
                ("SELECT ? = 1", ["abc"], [["None"]]),
                ("SELECT ? IN (1, 2)", [" 1 "], [["1"]]),
                ("SELECT ? BETWEEN '1' AND '3'", ["abc"], [["0"]]),
                ("SELECT ABS(?) = 1", [" 1 "], [["1"]]),
            ]
            for sql, params, expected in y2_values:
                self.assertEqual(rows(sql, params), expected, f"{sql} {params}")

            # ---- Y2：带表比较
            y2_table = [
                ("SELECT id FROM t_s WHERE vc = ? ORDER BY id", ["1"],
                 [["1"]]),
                ("SELECT id FROM t_s WHERE vc = ? ORDER BY id", [" 1 "],
                 [["6"]]),
                ("SELECT id FROM t_s WHERE vc = ? ORDER BY id", [1],
                 [["1"], ["6"]]),
                ("SELECT id FROM t_s WHERE vc > ? ORDER BY id", ["1"],
                 [["2"], ["3"], ["4"], ["5"]]),
                ("SELECT id FROM t_s WHERE vc + 0 > ? ORDER BY id", ["0.5"],
                 [["1"], ["2"], ["4"], ["5"], ["6"]]),
                ("SELECT id FROM t_s WHERE vc + 0 >= ? ORDER BY id",
                 [" 1 "], [["1"], ["2"], ["4"], ["5"], ["6"]]),
                ("SELECT id FROM t_s WHERE ABS(vc) = ? ORDER BY id", ["1"],
                 [["1"], ["6"]]),
                ("SELECT id FROM t_s WHERE vc * 2 IN (?, ?) ORDER BY id",
                 ["2", "3"], [["1"], ["2"], ["6"]]),
                ("SELECT id FROM t_s WHERE vc * 2 BETWEEN ? AND ? "
                 "ORDER BY id", ["1", "3"], [["1"], ["2"], ["6"]]),
                ("SELECT id FROM t_s WHERE vc + 0 = ? ORDER BY id", ["1"],
                 [["1"], ["6"]]),
            ]
            for sql, params, expected in y2_table:
                self.assertEqual(rows(sql, params), expected, f"{sql} {params}")

            # ---- Y4：DOUBLE 函数算术溢出（二进制 inf = 真实二进制 inf；
            # 文本协议两侧同为 Infinity）
            self.assertEqual(rows("SELECT POW(10, 308) * 10", []), [["inf"]])
            self.assertEqual(rows("SELECT POW(10, 308)", []), [["1e+308"]])

            # ---- W1：|| 与 AND/OR/NOT/比较 的优先级
            w1_values = [
                ("SELECT 1 || 0 AND 0 AS a, NOT 1 || 1 AS b, "
                 "2 = 1 || 2 = 2 AS c", [],
                 [["1", "1", "1"]]),
                ("SELECT 0 OR 1 || 1 AS a, 1 || 1 OR 0 AS b, "
                 "NOT 1 || NOT 0 AS c, 1 AND 0 || 0 AND 1 AS d", [],
                 [["1", "1", "1", "0"]]),
                ("SELECT (1 || 0) AND 1 AS a, NOT (1 || 0) AS b", [],
                 [["1", "0"]]),
                ("SELECT id FROM ab WHERE id = 1 || id = 2 ORDER BY id", [],
                 [["1"], ["2"]]),
                ("SELECT id FROM ab WHERE id = 2 || id = 3 ORDER BY id", [],
                 [["2"]]),
                ("SELECT id FROM ab WHERE NOT id = 1 || id = 2 ORDER BY id",
                 [], [["2"]]),
                ("SELECT id, CASE WHEN id = 1 || id = 2 THEN 'y' ELSE 'n' "
                 "END AS r FROM ab ORDER BY id", [],
                 [["1", "y"], ["2", "y"]]),
            ]
            for sql, params, expected in w1_values:
                self.assertEqual(rows(sql, params), expected, f"{sql} {params}")

            # ---- W2：int64 最小值
            w2_values = [
                ("SELECT id, ABS(bi) FROM ab ORDER BY id",
                 [["1", "9223372036854775807"],
                  ["2", "9223372036854775808"]]),
                ("SELECT SUM(ABS(bi)) FROM ab",
                 [["18446744073709551615"]]),
                ("SELECT MIN(ABS(bi)) FROM ab", [["9223372036854775807"]]),
                ("SELECT MAX(ABS(bi)) FROM ab", [["9223372036854775808"]]),
                ("SELECT - bi FROM ab ORDER BY id",
                 [["-9223372036854775807"], ["-9223372036854775808"]]),
                ("SELECT bi * 1 FROM ab ORDER BY id",
                 [["9223372036854775807"], ["-9223372036854775808"]]),
                ("SELECT ABS(CAST(-9223372036854775808 AS LARGEINT)) AS a",
                 [["9223372036854775808"]]),
            ]
            for sql, expected in w2_values:
                self.assertEqual(rows(sql, []), expected, sql)

            # ---- W3：小数字面量 %
            w3_values = [
                ("SELECT 2.5 % 1 AS a, -2.5 % 1 AS b, 2.5 % 0.75 AS c, "
                 "0.5 % 1 AS d",
                 [["0.5", "-0.5", "0.25", "0.5"]]),
                ("SELECT MOD(2.5, 1) AS a, MOD(-2.5, 1) AS b, 7.5 % 2 AS c",
                 [["0.5", "-0.5", "1.5"]]),
            ]
            for sql, expected in w3_values:
                self.assertEqual(rows(sql, []), expected, sql)
            client.close()


_B4_SETUP = [
    "DROP TABLE IF EXISTS m_one", "DROP TABLE IF EXISTS m_dd",
    "DROP TABLE IF EXISTS m_s", "DROP TABLE IF EXISTS m_bi",
    "DROP TABLE IF EXISTS m_u",
    "CREATE TABLE m_one (id INT) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1",
    "INSERT INTO m_one VALUES (1)",
    "CREATE TABLE m_dd (id INT, d DATE, dt DATETIME) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1",
    "INSERT INTO m_dd VALUES (1, '2024-01-31', '2024-01-31 10:20:30'), (2, '2023-12-31', '2023-12-31 23:59:59')",
    "CREATE TABLE m_s (id INT, vc VARCHAR(20)) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1",
    "INSERT INTO m_s VALUES (1, 'a'), (2, 'b'), (3, 'true')",
    "CREATE TABLE m_bi (id INT, bi BIGINT, li LARGEINT) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1",
    "INSERT INTO m_bi VALUES (1, 9223372036854775807, 123456789012345678901234567890), (2, 3, 7)",
    "CREATE TABLE m_u (id INT, n INT, bi BIGINT, vc VARCHAR(40), d DATE) UNIQUE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1",
    "INSERT INTO m_u VALUES (1, 1, 9223372036854775807, 'x', '2024-01-31'), (2, 6, 3, 'y', '2023-12-31')",
    "CREATE TABLE m_s2 (id INT, vc VARCHAR(20)) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1",
    "INSERT INTO m_s2 VALUES (1, 'nan'), (2, 'inf'), (3, '-inf'), (4, '1.5')",
    "CREATE TABLE m_dbl (id INT, dbl DOUBLE) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1",
    "INSERT INTO m_dbl VALUES (1, 'nan'), (2, 'inf'), (3, '-inf'), (4, 1.5)",
]


class DorisB4MatrixTest(unittest.TestCase):
    """D-b4：操作数形状 x 运算符、优先级、DATE/DATETIME 数值上下文、
    聚合溢出、|| 任意形状、字面量 1105、IF()、参数（期望值全部取自
    真实 Doris 4.1.5 协议原始文本，即经理验收基线的 real 字段）。"""

    @classmethod
    def setUpClass(cls) -> None:
        from tests.doris.helper import DorisServer
        cls._server = DorisServer(timezone_offset="+08:00",
                                  max_prepared_statements=4096)
        cls.client = cls._server.connect()
        cls.client.query("CREATE DATABASE b4m")
        cls.client.query("USE b4m")
        for statement in _B4_SETUP:
            cls.client.query(statement)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.close()
        cls._server.stop()

    def _check(self, cases) -> None:
        import re

        from tests.mysql.helper import QueryError

        def run(sql, params):
            try:
                if params is None:
                    result = self.client.query(sql)
                else:
                    stmt_id, _ = self.client.prepare(sql)
                    result = self.client.execute(stmt_id, list(params))
                return [tuple("NULL" if v is None else str(v)
                              for v in row) for row in result.rows]
            except QueryError as exc:
                text = exc.message
                if "detailMessage = " in text:
                    text = text.split("detailMessage = ", 1)[1]
                text = re.sub(r"^\(\d+\.\d+\.\d+\.\d+\)\[E-\d+\]", "", text)
                return "ERROR " + text.strip()

        for sql, params, expected in cases:
            with self.subTest(sql=sql, params=params):
                actual = run(sql, params)
                if isinstance(expected, list):
                    expected = [tuple(row) for row in expected]
                self.assertEqual(actual, expected, sql)



    # ------------------------------------------------

    def test_g5_precedence(self) -> None:
        """优先级与提升（g5 全量）"""
        cases = [
            ('SELECT 1 + 2 * 3, 1 * 2 + 3, 6 / 2 + 1, 1 + 6 / 2, 6 / 3 / 2, 2 * 3 / 4, 3 / 4 * 2, 7 % 3 * 2, 2 * 7 % 3, 7 DIV 3 * 2, 2 * 7 DIV 3, 7 % 3 DIV 2, 7 DIV 3 % 2 FROM m_one', None, [['7', '5', '4', '4', '1', '1.5', '1.5', '2', '2', '4', '4', '0', '0']]),
            ('SELECT id + 6 / 3, id - 6 / 3, id * 6 / 3, 6 / id + 0, 2 * -3, -2 * 3, 8 / -4, -8 / 4, 7 % -3, -7 % 3, 7 DIV -3, -7 DIV 3 FROM m_one', None, [['3', '-1', '2', '6', '-6', '-6', '-2', '-2', '1', '-1', '-2', '-2']]),
            ('SELECT ABS(id) + ABS(6) / ABS(3), (ABS(id) + ABS(6)) / ABS(3), ABS(7) / ABS(2), ABS(7) / ABS(4) FROM m_one', None, [['3', '2.3333333333333335', '3.5', '1.75']]),
            ('SELECT SUM(id) / COUNT(*), SUM(id + 1) / COUNT(*), AVG(id) / 2, COUNT(*) / 2, MAX(id) / MIN(id) FROM m_one', None, [['1', '2', '0.5', '0.5', '1']]),
            ('SELECT id + 1 / 2, (id + 1) / 2, id + 1 % 2, (id + 1) % 2, id + 1 DIV 2, (id + 1) DIV 2 FROM m_one', None, [['1.5', '1', '2', '0', '1', '1']]),
            ('SELECT (id + 1) / 2, ABS(id) / 2, MOD(id, 3) / 2, COALESCE(id, 2) / 2, IFNULL(id, 2) / 2, CAST(id AS BIGINT) / 2, CASE WHEN id = 1 THEN id ELSE 2 END / 2 FROM m_one', None, [['1', '0.5', '0.5', '0.5', '0.5', '0.5', '0.5']]),
            ('SELECT bi / 2, ABS(bi) / 2, (bi + 0) / 2, bi % 10, ABS(bi) % 10, (bi + 0) % 10, bi DIV 10, ABS(bi) DIV 10, (bi + 0) DIV 10, li DIV 7, ABS(li) DIV 7, li % 7, ABS(li) % 7 FROM m_bi WHERE id = 1', None, [['4.611686018427388e+18', '4.611686018427388e+18', '4.611686018427388e+18', '7', '7', '7', '922337203685477580', '922337203685477580', '922337203685477580', '17636684144620811271604938270', '17636684144620811271604938270', '0', '0']]),
            ('SELECT bi + 1, ABS(bi) + 1, (bi + 0) + 1, bi - 1, ABS(bi) - 1, bi * 2, ABS(bi) * 2, (bi + 0) * 2, bi + ABS(1), ABS(1) + bi FROM m_bi WHERE id = 1', None, [['-9223372036854775808', '9223372036854775808', '-9223372036854775808', '9223372036854775806', '9223372036854775806', '-2', '18446744073709551614', '-2', '-9223372036854775808', '-9223372036854775808']]),
            ('SELECT SUM(bi) / 2, SUM(bi + 1), AVG(bi), SUM(bi) + 1, SUM(bi) * 2, MAX(bi) + 1, MIN(bi) % 10, COUNT(bi) DIV 2 FROM m_bi', None, [['-4.611686018427388e+18', '-9223372036854775804', '4.611686018427388e+18', '-9223372036854775805', '4', '-9223372036854775808', '3', '1']]),
            ('SELECT id + 1 * 2, 1 * 2 + id, 1 - id * 2, id * 2 - 1, 2 * id + 1, id + 2 - 1, id - 2 + 1, id * 2 * 3, id / 2 * 3, 3 / id / 3, id + (6 / 3), (id + 6) / 3, id * 2 / 4, id / 4 * 4 FROM m_one', None, [['3', '3', '-1', '1', '3', '2', '0', '6', '1.5', '1', '3', '2.3333333333333335', '0.5', '1']]),
            ('SELECT id + 1.5, 1.5 + id, id * 1.5, id % 3 + 1, id + 1 % 3, 7 + id * 3, id * 3 + 7, 6 / 3 + id, 6 / 3 * id FROM m_one', None, [['2.5', '2.5', '1.5', '2', '2', '10', '10', '3', '2']]),
            ('SELECT ABS(id) + ABS(6) * ABS(3), ABS(id) * ABS(6) + ABS(3), ABS(7) - ABS(3) * ABS(2), ABS(7) / ABS(3) + ABS(1), ABS(1) + ABS(7) / ABS(3), ABS(7) % ABS(3) * ABS(2) FROM m_one', None, [['19', '9', '1', '3.3333333333333335', '3.3333333333333335', '2']]),
            ('SELECT SUM(id) / COUNT(*) * 2, COUNT(*) / 2 + 1, SUM(id) + COUNT(*) * 2, MAX(id) - MIN(id) / 2, SUM(id) % COUNT(*) FROM m_one', None, [['2', '1.5', '3', '0.5', '0']]),
            ('SELECT id + 6 / 3 AS a FROM m_one WHERE id = 1', None, [['3']]),
            ('SELECT id FROM m_one WHERE id + 6 / 3 = 3', None, [['1']]),
            ('SELECT id FROM m_one WHERE id + 1 * 2 = 3', None, [['1']]),
            ('SELECT id FROM m_one ORDER BY id + 6 / 3', None, [['1']]),
            ('SELECT SUM(id + 6 / 3), SUM(id + 1 * 2), SUM(id * 2 / 4) FROM m_one', None, [['3', '3', '0.5']]),
            ("SELECT CASE WHEN id + 6 / 3 = 3 THEN 'y' ELSE 'n' END FROM m_one", None, [['y']]),
            ('SELECT id + 6 / 3 FROM m_one GROUP BY id', None, [['3']]),
            ('SELECT 6 / 3 + id, 6 / 3 * id, 1 * 2 + id FROM m_one', None, [['3', '2', '3']]),
            ('SELECT 1 + 2 DIV 3, 1 DIV 2 * 3, 9 DIV 3 DIV 3, 100 DIV 7 % 3, 100 % 7 DIV 3, 2 * 3 DIV 4, 3 DIV 4 * 2 FROM m_one', None, [['1', '0', '1', '2', '0', '1', '0']]),
        ]
        self._check(cases)

    # ------------------------------------------------

    def test_g7_aggregates_overflow(self) -> None:
        """聚合与溢出（g7 全量）"""
        cases = [
            ('SELECT SUM(d), SUM(dt), AVG(d), AVG(dt), MIN(d), MAX(d), MIN(dt), MAX(dt), COUNT(d), COUNT(dt) FROM m_dd', None, [['40471362', '40471362337989', '20235681', '20235681168994.5', '2023-12-31', '2024-01-31', '2023-12-31 23:59:59', '2024-01-31 10:20:30', '2', '2']]),
            ('SELECT SUM(d + 0), SUM(dt + 0), SUM(d DIV 7), SUM(ABS(d)), SUM(ABS(dt)), SUM(-d), SUM(d % 7), AVG(d DIV 7), AVG(ABS(d)), SUM(SQRT(d)) FROM m_dd', None, [['40471362', '40471362337989', '5781622', '40471362', '40471362337989', '-40471362', '8', '2890811', '20235681', '8996.817382908623']]),
            ("SELECT SUM(CAST('2024-01-31' AS DATE)), SUM(DATE_ADD(d, INTERVAL 1 DAY)), AVG(DATE_ADD(d, INTERVAL 1 DAY)) FROM m_dd", None, [['40480262', '40480302', '20240151']]),
            ('SELECT id, SUM(d), AVG(d), SUM(dt DIV 7), SUM(ABS(d)) FROM m_dd GROUP BY id ORDER BY id', None, [['1', '20240131', '20240131', '2891447300290', '20240131'], ['2', '20231231', '20231231', '2890175890851', '20231231']]),
            ('SELECT SUM(bi), SUM(CASE WHEN id = 1 THEN bi END) + 1, SUM(bi) + 1 FROM m_bi', None, [['-9223372036854775806', '-9223372036854775808', '-9223372036854775805']]),
            ('SELECT SUM(bi), SUM(bi + 1), SUM(bi + 0), SUM(ABS(bi)), SUM(bi DIV 2), SUM(bi % 10), AVG(bi), SUM(li), SUM(li DIV 7), SUM(ABS(li)), SUM(-li), AVG(li) FROM m_bi', None, [['-9223372036854775806', '-9223372036854775804', '-9223372036854775806', '9223372036854775810', '4611686018427387904', '10', '4.611686018427388e+18', '123456789012345678901234567897', '17636684144620811271604938271', '123456789012345678901234567897', '-123456789012345678901234567897', '6.172839450617284e+28']]),
            ('SELECT SUM(ABS(bi)), MIN(ABS(bi)), MAX(ABS(bi)), AVG(ABS(bi)) FROM m_bi', None, [['9223372036854775810', '3', '9223372036854775807', '4.611686018427388e+18']]),
            ('SELECT SUM(-bi), SUM(-(bi)), SUM(CAST(bi AS LARGEINT)), SUM(CAST(bi AS BIGINT)), SUM(bi * 1), SUM(bi * 2), SUM(bi - 1) FROM m_bi', None, [['9223372036854775806', '9223372036854775806', '9223372036854775810', '-9223372036854775806', '-9223372036854775806', '4', '-9223372036854775808']]),
            ('SELECT SUM(li + 1), SUM(li * 2), SUM(-li), SUM(ABS(li)), AVG(li), MIN(li), MAX(li) FROM m_bi', None, [['123456789012345678901234567899', '246913578024691357802469135794', '-123456789012345678901234567897', '123456789012345678901234567897', '6.172839450617284e+28', '7', '123456789012345678901234567890']]),
            ('SELECT id, SUM(bi) FROM m_bi GROUP BY id ORDER BY id', None, [['1', '9223372036854775807'], ['2', '3']]),
            ('SELECT MIN(bi) + 1, MAX(bi) * 2, COUNT(bi) DIV 2, COUNT(*) % 2, MAX(bi) DIV 2, MIN(bi) % 10, AVG(bi) DIV 1 FROM m_bi', None, [['4', '-2', '1', '0', '4611686018427387903', '3', '4611686018427387904']]),
            ('SELECT SUM(d) / 2, SUM(d) DIV 2, SUM(d) % 7, -SUM(d), ABS(SUM(d)), SUM(d) + 1 FROM m_dd', None, [['20235681', '20235681', '1', '-40471362', '40471362', '40471363']]),
            ('SELECT SUM(dt) / 2, SUM(dt) DIV 7, SUM(dt) % 7, -SUM(dt), ABS(SUM(dt)) FROM m_dd', None, [['20235681168994.5', '5781623191141', '2', '-40471362337989', '40471362337989']]),
            ('SELECT SUM(id), SUM(id + 6 / 3), SUM(id * 3), SUM(ABS(id)), SUM(id) DIV 2, SUM(id) % 2 FROM m_s', None, [['6', '12', '18', '6', '3', '0']]),
            ('SELECT AVG(id) DIV 1, AVG(id) % 2, AVG(id) / 2, COUNT(*) / COUNT(*) FROM m_s', None, [['2', '0', '1', '1']]),
        ]
        self._check(cases)

    # ------------------------------------------------

    def test_g9_if(self) -> None:
        """IF()（g9 全量）"""
        cases = [
            ("SELECT IF(1 = 1, 'a', 'b'), IF(0, 'a', 'b'), IF(NULL, 'a', 'b'), IF(1, 2, 3), IF(1, 2, 3) + 1, IF(0, 2, 3) + 1, IF(NULL, 2, 3) + 1 FROM m_one", None, [['a', 'b', 'b', '2', '3', '4', '4']]),
            ("SELECT id, IF(id = 1, 'y', 'n'), IF(id = 1, 7, 0) + 1, IF(id = 1, 7, 0) / 2, IF(id = 1, 7, 0) % 3, -IF(id = 1, 7, 0), IF(id = 1, 7, 0) DIV 2 FROM m_one", None, [['1', 'y', '8', '3.5', '1', '-7', '3']]),
            ("SELECT IF(1, 'true', 'false') || 0, IF(0, 1, 0) || 0, IF(1, 'abc', 'd') + 1 FROM m_one", None, [['1', '0', 'NULL']]),
            ("SELECT IF(vc = 'true', 1, 0), IF(vc = 'true', 1, 0) + 1, IF(vc = 'true', vc, 'x') FROM m_s ORDER BY id", None, [['0', '1', 'x'], ['0', '1', 'x'], ['1', '2', 'true']]),
            ('SELECT IF(id = 1, d, NULL), IF(id = 1, d, NULL) + 0, ABS(IF(id = 1, d, NULL)), IF(1 = 1, dt, NULL) DIV 7 FROM m_dd WHERE id = 1', None, [['2024-01-31', '20240131', '20240131', '2891447300290']]),
            ("SELECT IF(1 = 1, 7, id) + 1, IF(1 = 1, 'abc', 'z') + 1, IF(id = 1, 'abc', 'z') + 1, IF(id = 1, 'abc', 'z') * 2, -IF(id = 1, '3', 'z') FROM m_one", None, [['8', 'NULL', 'NULL', 'NULL', '-3']]),
            ('SELECT id FROM m_s WHERE IF(id = 1, 1, 0) || 0 ORDER BY id', None, [['1']]),
            ('SELECT id FROM m_s WHERE IF(id = 1, 7, 0) % 3 = 1 ORDER BY id', None, [['1']]),
            ('SELECT COUNT(*) FROM m_s WHERE IF(id = 1, 1, 0) = 1', None, [['1']]),
            ("SELECT IF('abc', 1, 0), IF('true', 1, 0), IF(0.5, 1, 0), IF('', 1, 0), IF('0', 1, 0) FROM m_one", None, [['0', '1', '1', '0', '0']]),
        ]
        self._check(cases)

    # ------------------------------------------------

    def test_g2_unary(self) -> None:
        """一元负号/NOT（g2 全量）"""
        cases = [
            ('SELECT -7 FROM m_one', None, [['-7']]),
            ('SELECT -ABS(7) FROM m_one', None, [['-7']]),
            ('SELECT -(3 + 4) FROM m_one', None, [['-7']]),
            ('SELECT -((3 + 4)) FROM m_one', None, [['-7']]),
            ('SELECT -CAST(7 AS BIGINT) FROM m_one', None, [['-7']]),
            ("SELECT -CAST('7' AS INT) FROM m_one", None, [['-7']]),
            ('SELECT -CASE WHEN id = 1 THEN 7 ELSE 0 END FROM m_one', None, [['-7']]),
            ('SELECT -CASE id WHEN 1 THEN 7 ELSE 0 END FROM m_one', None, [['-7']]),
            ('SELECT -(SELECT 7) FROM m_one', None, [['-7']]),
            ('SELECT -ABS(ABS(-7)) FROM m_one', None, [['-7']]),
            ('SELECT -COALESCE(NULL, 7) FROM m_one', None, [['-7']]),
            ('SELECT -IFNULL(NULL, 7) FROM m_one', None, [['-7']]),
            ('SELECT -MOD(8, 7) FROM m_one', None, [['-1']]),
            ('SELECT -NULL FROM m_one', None, [['NULL']]),
            ('SELECT -TRUE FROM m_one', None, [['-1']]),
            ('SELECT NOT ABS(0), NOT ABS(1), NOT (0), NOT CAST(0 AS BIGINT), NOT NULL, NOT ABS(NULL), NOT COALESCE(NULL, 0) FROM m_one', None, [['1', '0', '1', '1', 'NULL', 'NULL', '1']]),
            ('SELECT -ABS(7) % 3, -(7 % 3), -7 % 3, -ABS(7) / 2, -7 / 2, -(7 / 2), -ABS(7) * 2, -ABS(7) + 1, 1 + -ABS(7), 1 - -ABS(7), 1 * -ABS(7) FROM m_one', None, [['-1', '-1', '-1', '-3.5', '-3.5', '-3.5', '-14', '-6', '-6', '8', '-7']]),
            ("SELECT +ABS(7), +(-7), +CAST(7 AS BIGINT), +'7' FROM m_one", None, [['7', '-7', '7', '7']]),
            ('SELECT -bi, -ABS(bi), -(bi + 0), -li, -ABS(li), ABS(-bi), ABS(-li), -(bi), -CAST(bi AS BIGINT), -CAST(li AS LARGEINT), -MOD(bi, 3) FROM m_bi WHERE id = 1', None, [['-9223372036854775807', '-9223372036854775807', '-9223372036854775807', '-123456789012345678901234567890', '-123456789012345678901234567890', '9223372036854775807', '123456789012345678901234567890', '-9223372036854775807', '-9223372036854775807', '-123456789012345678901234567890', '-1']]),
            ('SELECT -bi, -ABS(bi), -li, -ABS(li) FROM m_bi WHERE id = 2', None, [['-3', '-3', '-7', '-7']]),
            ('SELECT -SUM(bi), -ABS(SUM(bi)), -MAX(bi), -COUNT(*) FROM m_bi', None, [['9223372036854775806', '-9223372036854775806', '-9223372036854775807', '-2']]),
        ]
        self._check(cases)

    # ------------------------------------------------

    def test_g3_mod(self) -> None:
        """MOD()（g3 采样）"""
        cases = [
            ('SELECT MOD(7, 3) FROM m_one', None, [['1']]),
            ('SELECT MOD(7, ABS(3)) FROM m_one', None, [['1']]),
            ('SELECT MOD(7, (1 + 2)) FROM m_one', None, [['1']]),
            ('SELECT MOD(7, CAST(3 AS BIGINT)) FROM m_one', None, [['1']]),
            ('SELECT MOD(7, CASE WHEN id = 1 THEN 3 ELSE 0 END) FROM m_one', None, [['1']]),
            ('SELECT MOD(7, (SELECT 3)) FROM m_one', None, [['1']]),
            ('SELECT MOD(7, NULL) FROM m_one', None, [['NULL']]),
            ('SELECT MOD(7, 0) FROM m_one', None, [['NULL']]),
            ('SELECT MOD(ABS(7), 3) FROM m_one', None, [['1']]),
            ('SELECT MOD(ABS(7), ABS(3)) FROM m_one', None, [['1']]),
            ('SELECT MOD(ABS(7), (1 + 2)) FROM m_one', None, [['1']]),
            ('SELECT MOD(ABS(7), CAST(3 AS BIGINT)) FROM m_one', None, [['1']]),
            ('SELECT MOD(ABS(7), CASE WHEN id = 1 THEN 3 ELSE 0 END) FROM m_one', None, [['1']]),
            ('SELECT MOD(ABS(7), (SELECT 3)) FROM m_one', None, [['1']]),
            ('SELECT MOD(ABS(7), NULL) FROM m_one', None, [['NULL']]),
            ('SELECT MOD(ABS(7), 0) FROM m_one', None, [['NULL']]),
            ('SELECT MOD((3 + 4), 3) FROM m_one', None, [['1']]),
            ('SELECT MOD((3 + 4), ABS(3)) FROM m_one', None, [['1']]),
            ('SELECT MOD((3 + 4), (1 + 2)) FROM m_one', None, [['1']]),
            ('SELECT MOD((3 + 4), CAST(3 AS BIGINT)) FROM m_one', None, [['1']]),
            ('SELECT MOD((3 + 4), CASE WHEN id = 1 THEN 3 ELSE 0 END) FROM m_one', None, [['1']]),
            ('SELECT MOD((3 + 4), (SELECT 3)) FROM m_one', None, [['1']]),
            ('SELECT MOD((3 + 4), NULL) FROM m_one', None, [['NULL']]),
            ('SELECT MOD((3 + 4), 0) FROM m_one', None, [['NULL']]),
            ('SELECT MOD(((3 + 4)), 3) FROM m_one', None, [['1']]),
            ('SELECT MOD(((3 + 4)), ABS(3)) FROM m_one', None, [['1']]),
            ('SELECT MOD(((3 + 4)), (1 + 2)) FROM m_one', None, [['1']]),
            ('SELECT MOD(((3 + 4)), CAST(3 AS BIGINT)) FROM m_one', None, [['1']]),
            ('SELECT MOD(((3 + 4)), CASE WHEN id = 1 THEN 3 ELSE 0 END) FROM m_one', None, [['1']]),
            ('SELECT MOD(((3 + 4)), (SELECT 3)) FROM m_one', None, [['1']]),
            ('SELECT MOD(((3 + 4)), NULL) FROM m_one', None, [['NULL']]),
            ('SELECT MOD(((3 + 4)), 0) FROM m_one', None, [['NULL']]),
            ('SELECT MOD(CAST(7 AS BIGINT), 3) FROM m_one', None, [['1']]),
            ('SELECT MOD(CAST(7 AS BIGINT), ABS(3)) FROM m_one', None, [['1']]),
            ('SELECT MOD(CAST(7 AS BIGINT), (1 + 2)) FROM m_one', None, [['1']]),
            ('SELECT MOD(CAST(7 AS BIGINT), CAST(3 AS BIGINT)) FROM m_one', None, [['1']]),
            ('SELECT MOD(CAST(7 AS BIGINT), CASE WHEN id = 1 THEN 3 ELSE 0 END) FROM m_one', None, [['1']]),
            ('SELECT MOD(CAST(7 AS BIGINT), (SELECT 3)) FROM m_one', None, [['1']]),
            ('SELECT MOD(CAST(7 AS BIGINT), NULL) FROM m_one', None, [['NULL']]),
            ('SELECT MOD(CAST(7 AS BIGINT), 0) FROM m_one', None, [['NULL']]),
        ]
        self._check(cases)

    # ------------------------------------------------

    def test_g11_contexts(self) -> None:
        """上下文（g11 全量，含 UPDATE 序列）"""
        cases = [
            ('SELECT id FROM m_s WHERE LENGTH(vc) % 2 = 1 ORDER BY id', None, [['1'], ['2']]),
            ('SELECT id FROM m_s WHERE ABS(id) / 2 = 0.5 ORDER BY id', None, [['1']]),
            ('SELECT id FROM m_s WHERE id + 6 / 3 = 3 ORDER BY id', None, [['1']]),
            ('SELECT id FROM m_s WHERE id DIV 2 = 1 ORDER BY id', None, [['2'], ['3']]),
            ('SELECT id FROM m_s WHERE ABS(id) DIV 2 = 1 ORDER BY id', None, [['2'], ['3']]),
            ('SELECT id FROM m_s WHERE ABS(id) % 2 = 1 AND id + 1 * 2 = 3 ORDER BY id', None, [['1']]),
            ('SELECT id FROM m_s WHERE id + 1 * 2 = 3 OR ABS(3) / 2 = 1.5 ORDER BY id', None, [['1'], ['2'], ['3']]),
            ("SELECT CASE WHEN ABS(id) / 2 = 0.5 THEN 'y' ELSE 'n' END FROM m_s ORDER BY id", None, [['y'], ['n'], ['n']]),
            ('SELECT id % 2 AS bucket, COUNT(*) FROM m_s GROUP BY id % 2 ORDER BY bucket', None, [['0', '1'], ['1', '2']]),
            ('SELECT id % 2 AS bucket, COUNT(*) FROM m_s GROUP BY bucket ORDER BY bucket', None, [['0', '1'], ['1', '2']]),
            ('SELECT id DIV 2 AS q, COUNT(*) FROM m_s GROUP BY id DIV 2 ORDER BY q', None, [['0', '1'], ['1', '2']]),
            ('SELECT ABS(id) DIV 2 AS q, SUM(id) FROM m_s GROUP BY ABS(id) DIV 2 ORDER BY q', None, [['0', '1'], ['1', '5']]),
            ('SELECT id, COUNT(*) FROM m_s GROUP BY id HAVING COUNT(*) % 2 = 1 ORDER BY id', None, [['1', '1'], ['2', '1'], ['3', '1']]),
            ('SELECT id, COUNT(*) FROM m_s GROUP BY id HAVING id + 6 / 3 = 3 ORDER BY id', None, [['1', '1']]),
            ('SELECT id FROM m_s ORDER BY ABS(id) / 2 DESC, id LIMIT 2', None, [['3'], ['2']]),
            ('SELECT id FROM m_s ORDER BY id DIV 2 DESC, id LIMIT 2', None, [['2'], ['3']]),
            ('SELECT a.id, b.id FROM m_s a JOIN m_s b ON a.id = b.id + 1 AND ABS(a.id) / 2 = b.id - 0.5 ORDER BY a.id', None, [['3', '2']]),
            ('SELECT a.id, b.id FROM m_s a JOIN m_s b ON a.id DIV 2 = b.id DIV 2 AND a.id < b.id ORDER BY a.id', None, [['2', '3']]),
            ('SELECT id, SUM(id) / COUNT(*) FROM m_s GROUP BY id ORDER BY id', None, [['1', '1'], ['2', '2'], ['3', '3']]),
            ('SELECT t.id, t.q FROM (SELECT id, id DIV 2 AS q FROM m_s) t WHERE q = 1 ORDER BY id', None, [['2', '1'], ['3', '1']]),
            ('SELECT t.id FROM (SELECT id, ABS(id) / 2 AS h FROM m_s) t WHERE h = 0.5 ORDER BY id', None, [['1']]),
            ('WITH cte AS (SELECT id, ABS(id) / 2 AS h FROM m_s) SELECT id FROM cte WHERE h = 0.5 ORDER BY id', None, [['1']]),
            ('WITH cte AS (SELECT id, id + 6 / 3 AS c FROM m_s) SELECT id FROM cte WHERE c = 3 ORDER BY id', None, [['1']]),
            ('SELECT id + 6 / 3 AS calc FROM m_s ORDER BY calc', None, [['3'], ['4'], ['5']]),
            ('SELECT ABS(id) / 2 FROM m_s UNION ALL SELECT id DIV 2 FROM m_s ORDER BY 1', None, [['0'], ['0.5'], ['1'], ['1'], ['1'], ['1.5']]),
            ('SELECT (SELECT MAX(id) / 2 FROM m_s), (SELECT COUNT(*) % 2 FROM m_s), (SELECT SUM(id) DIV 2 FROM m_s)', None, [['1.5', '1', '3']]),
            ('SELECT EXISTS (SELECT 1 FROM m_s WHERE ABS(id) / 2 = 0.5)', None, [['1']]),
            ('SELECT id FROM m_s WHERE id IN (SELECT ABS(id) / 2 FROM m_s) ORDER BY id', None, [['1']]),
            ('SELECT id FROM m_s WHERE id IN (SELECT id DIV 2 FROM m_s) ORDER BY id', None, [['1']]),
            ('SELECT id, ROW_NUMBER() OVER (ORDER BY ABS(id) / 2 DESC) AS rn FROM m_s', None, [['3', '1'], ['2', '2'], ['1', '3']]),
            ('SELECT id, ROW_NUMBER() OVER (PARTITION BY id DIV 2 ORDER BY id) AS rn FROM m_s', None, [['1', '1'], ['2', '1'], ['3', '2']]),
            # 例外 (a)：v1 仅支持 ROW_NUMBER/DENSE_RANK/FIRST_VALUE 窗口函数
            ('SELECT id, SUM(id) OVER (PARTITION BY id % 2) FROM m_s', None, 'ERROR DorisCompat v1 仅支持 ROW_NUMBER()、DENSE_RANK()、FIRST_VALUE() 窗口函数'),
            ("SELECT id, IF(id % 2 = 1, 'odd', 'even') FROM m_s ORDER BY id", None, [['1', 'odd'], ['2', 'even'], ['3', 'odd']]),
            ("SELECT CASE id % 2 WHEN 1 THEN 'odd' ELSE 'even' END FROM m_s ORDER BY id", None, [['odd'], ['even'], ['odd']]),
            ("SELECT CASE ABS(id) DIV 2 WHEN 1 THEN 'one' ELSE 'other' END FROM m_s ORDER BY id", None, [['other'], ['one'], ['one']]),
            ("SELECT CONCAT('v', ABS(id) / 2) FROM m_s ORDER BY id", None, [['v0.5'], ['v1'], ['v1.5']]),
            ('SELECT CAST(ABS(id) / 2 AS STRING), CAST(id DIV 2 AS STRING) FROM m_s ORDER BY id', None, [['0.5', '0'], ['1', '1'], ['1.5', '1']]),
            ('SELECT ABS(id) / 2 = 0.5, id DIV 2 BETWEEN 1 AND 2, id % 2 IN (1), ABS(id) / 2 > 1.2 FROM m_s ORDER BY id', None, [['1', '0', '1', '0'], ['0', '1', '0', '0'], ['0', '1', '1', '1']]),
            ('SELECT COALESCE(NULLIF(id, 1) / 2, 0), IFNULL(id - 1, 0) % 3 FROM m_s ORDER BY id', None, [['0', '0'], ['1', '1'], ['1.5', '2']]),
            ('SELECT GREATEST(id, 2) / 2, LEAST(id, 2) DIV 2 FROM m_s ORDER BY id', None, [['1', '0'], ['1', '1'], ['1.5', '1']]),
            ('SELECT LENGTH(vc) DIV 2, ABS(LENGTH(vc)) % 2 FROM m_s ORDER BY id', None, [['0', '1'], ['0', '1'], ['2', '0']]),
            ('SELECT d DIV 7 AS q FROM m_dd ORDER BY q', None, [['2890175'], ['2891447']]),
            ('SELECT id FROM m_dd WHERE ABS(d) / 2 > 10000000 ORDER BY id', None, [['1'], ['2']]),
            ('SELECT * FROM (SELECT ABS(d) AS a, -d AS n, d DIV 7 AS q FROM m_dd) t WHERE a > 0 AND q > 0 ORDER BY a', None, [['20231231', '-20231231', '2890175'], ['20240131', '-20240131', '2891447']]),
            ('SELECT dt DIV 1000000000000 AS day_part FROM m_dd ORDER BY 1', None, [['20'], ['20']]),
            ('SELECT ABS(bi) + 1, ABS(bi) * 2, ABS(bi) / 2, ABS(bi) % 10 FROM m_bi WHERE id = 1', None, [['9223372036854775808', '18446744073709551614', '4.611686018427388e+18', '7']]),
            ('UPDATE m_u SET vc = CAST(ABS(n) / 2 AS STRING) WHERE id = 1', None, []),
            ('SELECT id, n, vc, d FROM m_u ORDER BY id', None, [['1', '1', '0.5', '2024-01-31'], ['2', '6', 'y', '2023-12-31']]),
            ('UPDATE m_u SET vc = CAST(n + 6 / 3 AS STRING) WHERE id = 1', None, []),
            ('SELECT id, n, vc, d FROM m_u ORDER BY id', None, [['1', '1', '3', '2024-01-31'], ['2', '6', 'y', '2023-12-31']]),
            ("UPDATE m_u SET vc = CASE WHEN n % 2 = 1 THEN 'odd' ELSE 'even' END WHERE id = 1", None, []),
            ('SELECT id, n, vc, d FROM m_u ORDER BY id', None, [['1', '1', 'odd', '2024-01-31'], ['2', '6', 'y', '2023-12-31']]),
            ('UPDATE m_u SET n = n DIV 2, vc = CAST(ABS(bi) + 1 AS STRING), d = DATE_ADD(d, INTERVAL ABS(1) DAY) WHERE id = 2', None, []),
            ('SELECT id, n, vc, d FROM m_u ORDER BY id', None, [['1', '1', 'odd', '2024-01-31'], ['2', '3', '4', '2024-01-01']]),
            ('UPDATE m_u SET vc = CAST(ABS(d DIV 7) AS STRING) WHERE id = 2', None, []),
            ('SELECT id, n, vc, d FROM m_u ORDER BY id', None, [['1', '1', 'odd', '2024-01-31'], ['2', '3', '2891443', '2024-01-01']]),
            ('UPDATE m_u SET n = ABS(bi) % 3, vc = CAST(-d AS STRING) WHERE id = 1', None, []),
            ('SELECT id, n, vc, d FROM m_u ORDER BY id', None, [['1', '1', '-20240131', '2024-01-31'], ['2', '3', '2891443', '2024-01-01']]),
            ("UPDATE m_u SET vc = 'z' WHERE ABS(n) / 2 = 0.5 OR n + 1 * 2 = 3", None, []),
            ('SELECT id, n, vc, d FROM m_u ORDER BY id', None, [['1', '1', 'z', '2024-01-31'], ['2', '3', '2891443', '2024-01-01']]),
            ("UPDATE m_u SET vc = 'q' WHERE n DIV 2 = 0 AND ABS(d) = 20240131", None, []),
            ('SELECT id, n, vc, d FROM m_u ORDER BY id', None, [['1', '1', 'q', '2024-01-31'], ['2', '3', '2891443', '2024-01-01']]),
            ('UPDATE m_u SET n = n + 6 / 3 WHERE id = 1', None, []),
            ('SELECT id, n, vc, d FROM m_u ORDER BY id', None, [['1', '3', 'q', '2024-01-31'], ['2', '3', '2891443', '2024-01-01']]),
        ]
        self._check(cases)

    # ------------------------------------------------

    def test_g8_nested_literal(self) -> None:
        """字符串字面量嵌套与 1105 范围（g8 全量）"""
        cases = [
            ("SELECT CAST('abc' AS STRING) + 2 FROM m_one", None, [['NULL']]),
            ("SELECT CAST('3' AS STRING) + 2 FROM m_one", None, [['5']]),
            ("SELECT CONCAT('a', 'b') + 2 FROM m_one", None, [['NULL']]),
            ("SELECT CONCAT('3', '') + 2 FROM m_one", None, [['5']]),
            ("SELECT TRIM(' 3 ') + 2 FROM m_one", None, [['5']]),
            ("SELECT UPPER('ABC') + 2 FROM m_one", None, [['NULL']]),
            ("SELECT REPLACE('a', 'a', '3') + 2 FROM m_one", None, [['5']]),
            ("SELECT SUBSTRING('3x', 1, 1) + 2 FROM m_one", None, [['5']]),
            ("SELECT COALESCE(NULL, 'abc') + 2 FROM m_one", None, [['NULL']]),
            ("SELECT COALESCE(NULL, '3') + 2 FROM m_one", None, [['5']]),
            ("SELECT IFNULL('abc', '3') + 2 FROM m_one", None, [['NULL']]),
            ("SELECT NULLIF('abc', 'z') + 2 FROM m_one", None, [['NULL']]),
            ("SELECT LOWER('ABC') + 2 FROM m_one", None, [['NULL']]),
            ("SELECT LTRIM('abc') + 2 FROM m_one", None, [['NULL']]),
            ("SELECT CAST('abc' AS STRING) - 2 FROM m_one", None, [['NULL']]),
            ("SELECT CAST('3' AS STRING) - 2 FROM m_one", None, [['1']]),
            ("SELECT CONCAT('a', 'b') - 2 FROM m_one", None, [['NULL']]),
            ("SELECT CONCAT('3', '') - 2 FROM m_one", None, [['1']]),
            ("SELECT TRIM(' 3 ') - 2 FROM m_one", None, [['1']]),
            ("SELECT UPPER('ABC') - 2 FROM m_one", None, [['NULL']]),
            ("SELECT REPLACE('a', 'a', '3') - 2 FROM m_one", None, [['1']]),
            ("SELECT SUBSTRING('3x', 1, 1) - 2 FROM m_one", None, [['1']]),
            ("SELECT COALESCE(NULL, 'abc') - 2 FROM m_one", None, [['NULL']]),
            ("SELECT COALESCE(NULL, '3') - 2 FROM m_one", None, [['1']]),
            ("SELECT IFNULL('abc', '3') - 2 FROM m_one", None, [['NULL']]),
            ("SELECT NULLIF('abc', 'z') - 2 FROM m_one", None, [['NULL']]),
            ("SELECT LOWER('ABC') - 2 FROM m_one", None, [['NULL']]),
            ("SELECT LTRIM('abc') - 2 FROM m_one", None, [['NULL']]),
            ("SELECT CAST('abc' AS STRING) * 2 FROM m_one", None, [['NULL']]),
            ("SELECT CAST('3' AS STRING) * 2 FROM m_one", None, [['6']]),
            ("SELECT CONCAT('a', 'b') * 2 FROM m_one", None, [['NULL']]),
            ("SELECT CONCAT('3', '') * 2 FROM m_one", None, [['6']]),
            ("SELECT TRIM(' 3 ') * 2 FROM m_one", None, [['6']]),
            ("SELECT UPPER('ABC') * 2 FROM m_one", None, [['NULL']]),
            ("SELECT REPLACE('a', 'a', '3') * 2 FROM m_one", None, [['6']]),
            ("SELECT SUBSTRING('3x', 1, 1) * 2 FROM m_one", None, [['6']]),
            ("SELECT COALESCE(NULL, 'abc') * 2 FROM m_one", None, [['NULL']]),
            ("SELECT COALESCE(NULL, '3') * 2 FROM m_one", None, [['6']]),
            ("SELECT IFNULL('abc', '3') * 2 FROM m_one", None, [['NULL']]),
            ("SELECT NULLIF('abc', 'z') * 2 FROM m_one", None, [['NULL']]),
            ("SELECT LOWER('ABC') * 2 FROM m_one", None, [['NULL']]),
            ("SELECT LTRIM('abc') * 2 FROM m_one", None, [['NULL']]),
            ("SELECT CAST('abc' AS STRING) / 2 FROM m_one", None, [['NULL']]),
            ("SELECT CAST('3' AS STRING) / 2 FROM m_one", None, [['1.5']]),
            ("SELECT CONCAT('a', 'b') / 2 FROM m_one", None, [['NULL']]),
            ("SELECT CONCAT('3', '') / 2 FROM m_one", None, [['1.5']]),
            ("SELECT TRIM(' 3 ') / 2 FROM m_one", None, [['1.5']]),
            ("SELECT UPPER('ABC') / 2 FROM m_one", None, [['NULL']]),
            ("SELECT REPLACE('a', 'a', '3') / 2 FROM m_one", None, [['1.5']]),
            ("SELECT SUBSTRING('3x', 1, 1) / 2 FROM m_one", None, [['1.5']]),
            ("SELECT COALESCE(NULL, 'abc') / 2 FROM m_one", None, [['NULL']]),
            ("SELECT COALESCE(NULL, '3') / 2 FROM m_one", None, [['1.5']]),
            ("SELECT IFNULL('abc', '3') / 2 FROM m_one", None, [['NULL']]),
            ("SELECT NULLIF('abc', 'z') / 2 FROM m_one", None, [['NULL']]),
            ("SELECT LOWER('ABC') / 2 FROM m_one", None, [['NULL']]),
            ("SELECT LTRIM('abc') / 2 FROM m_one", None, [['NULL']]),
            ("SELECT CAST('abc' AS STRING) % 2 FROM m_one", None, [['NULL']]),
            ("SELECT CAST('3' AS STRING) % 2 FROM m_one", None, [['1']]),
            ("SELECT CONCAT('a', 'b') % 2 FROM m_one", None, [['NULL']]),
            ("SELECT CONCAT('3', '') % 2 FROM m_one", None, [['1']]),
            ("SELECT TRIM(' 3 ') % 2 FROM m_one", None, [['1']]),
            ("SELECT UPPER('ABC') % 2 FROM m_one", None, [['NULL']]),
            ("SELECT REPLACE('a', 'a', '3') % 2 FROM m_one", None, [['1']]),
            ("SELECT SUBSTRING('3x', 1, 1) % 2 FROM m_one", None, [['1']]),
            ("SELECT COALESCE(NULL, 'abc') % 2 FROM m_one", None, [['NULL']]),
            ("SELECT COALESCE(NULL, '3') % 2 FROM m_one", None, [['1']]),
            ("SELECT IFNULL('abc', '3') % 2 FROM m_one", None, [['NULL']]),
            ("SELECT NULLIF('abc', 'z') % 2 FROM m_one", None, [['NULL']]),
            ("SELECT LOWER('ABC') % 2 FROM m_one", None, [['NULL']]),
            ("SELECT LTRIM('abc') % 2 FROM m_one", None, [['NULL']]),
            ("SELECT CAST('abc' AS STRING) DIV 2 FROM m_one", None, [['NULL']]),
            ("SELECT CAST('3' AS STRING) DIV 2 FROM m_one", None, [['1']]),
            ("SELECT CONCAT('a', 'b') DIV 2 FROM m_one", None, [['NULL']]),
            ("SELECT CONCAT('3', '') DIV 2 FROM m_one", None, [['1']]),
            ("SELECT TRIM(' 3 ') DIV 2 FROM m_one", None, [['1']]),
            ("SELECT UPPER('ABC') DIV 2 FROM m_one", None, [['NULL']]),
            ("SELECT REPLACE('a', 'a', '3') DIV 2 FROM m_one", None, [['1']]),
            ("SELECT SUBSTRING('3x', 1, 1) DIV 2 FROM m_one", None, [['1']]),
            ("SELECT COALESCE(NULL, 'abc') DIV 2 FROM m_one", None, [['NULL']]),
            ("SELECT COALESCE(NULL, '3') DIV 2 FROM m_one", None, [['1']]),
            ("SELECT IFNULL('abc', '3') DIV 2 FROM m_one", None, [['NULL']]),
            ("SELECT NULLIF('abc', 'z') DIV 2 FROM m_one", None, [['NULL']]),
            ("SELECT LOWER('ABC') DIV 2 FROM m_one", None, [['NULL']]),
            ("SELECT LTRIM('abc') DIV 2 FROM m_one", None, [['NULL']]),
            ("SELECT MOD(CAST('2024-01-31' AS DATE), 7), CAST('2024-01-31' AS DATE) % 7, -CAST('2024-01-31' AS DATE), CAST('2024-01-31' AS DATE) DIV 7 FROM m_one", None, [['2', '2', '-20240131', '2891447']]),
            ("SELECT MOD(CAST('7' AS BIGINT), 3), CAST('-7' AS BIGINT) % 3, -CAST('7' AS BIGINT), CAST('7' AS BIGINT) DIV 2, CAST('7' AS BIGINT) / 2 FROM m_one", None, [['1', '-1', '-7', '3', '3.5']]),
            ('SELECT MOD(ABS(7), 3), -ABS(7), ABS(7) % 3, ABS(7) DIV 2, ABS(7) / 2 FROM m_one', None, [['1', '-7', '1', '3', '3.5']]),
            ('SELECT MOD(COALESCE(7, 0), 3), -COALESCE(7, 0), COALESCE(7, 0) % 3, COALESCE(7, 0) DIV 2 FROM m_one', None, [['1', '-7', '1', '3']]),
            ('SELECT MOD(CASE WHEN id = 1 THEN 7 ELSE 0 END, 3), -CASE WHEN id = 1 THEN 7 ELSE 0 END, CASE WHEN id = 1 THEN 7 ELSE 0 END % 3 FROM m_one', None, [['1', '-7', '1']]),
            ("SELECT CASE WHEN id = 1 THEN 'abc' ELSE 'z' END + 1, CASE WHEN id = 1 THEN '3' ELSE 'z' END * 2, CASE WHEN id = 1 THEN 'abc' ELSE 'z' END - 1, -CASE WHEN id = 1 THEN '3' ELSE 'z' END, CASE WHEN id = 1 THEN '3' ELSE 'z' END % 2, CASE WHEN id = 1 THEN '7' ELSE 'z' END DIV 2, CASE WHEN id = 1 THEN 'abc' ELSE 'z' END / 2, MOD(CASE WHEN id = 1 THEN 'abc' ELSE 'z' END, 3) FROM m_one", None, [['NULL', '6', 'NULL', '-3', '1', '3', 'NULL', 'NULL']]),
            ("SELECT CASE id WHEN 1 THEN 'abc' ELSE 'z' END + 1, CASE id WHEN 1 THEN '3' ELSE 'z' END * 2, CASE id WHEN 2 THEN 'x' ELSE '3' END / 2 FROM m_one", None, [['NULL', '6', '1.5']]),
            ('SELECT (SELECT MAX(id) FROM m_s) + 1, (SELECT MAX(id) FROM m_s) / 2, (SELECT MAX(id) FROM m_s) % 2, -(SELECT MAX(id) FROM m_s), (SELECT MAX(id) FROM m_s) DIV 2, (SELECT MAX(id) FROM m_s) * 2 FROM m_one', None, [['4', '1.5', '1', '-3', '1', '6']]),
            ('SELECT (SELECT COUNT(*) FROM m_s) / 2, (SELECT COUNT(*) FROM m_s) % 2, (SELECT SUM(id) FROM m_s) DIV 2, ABS((SELECT MAX(id) FROM m_s)) / 2 FROM m_one', None, [['1.5', '1', '3', '1.5']]),
            ('SELECT vc + 1, vc * 2, vc / 2, vc % 2, vc DIV 2, -vc, ABS(vc), MOD(vc, 2) FROM m_s WHERE id = 3', None, [['NULL', 'NULL', 'NULL', 'NULL', 'NULL', 'NULL', 'NULL', 'NULL']]),
            ('SELECT ABS(vc) + 1, ABS(vc) * 2, ABS(vc) / 2, ABS(vc) % 2, ABS(vc) DIV 2, -ABS(vc), MOD(ABS(vc), 2), (vc + 0) / 2, (vc + 0) % 2, (vc + 0) DIV 2 FROM m_s WHERE id = 3', None, [['NULL', 'NULL', 'NULL', 'NULL', 'NULL', 'NULL', 'NULL', 'NULL', 'NULL', 'NULL']]),
            ("SELECT ABS(vc) || 0, (vc = 'true') || 0, LOWER(vc) = 'true' || 0, 0 || ABS(vc), 0 || (vc = 'true') FROM m_s WHERE id = 3", None, [['NULL', '1', '1', 'NULL', '1']]),
            ('SELECT MOD(ROUND(7.4), 3), ROUND(7.4) % 3, ROUND(7.4) DIV 2, ROUND(7.4) / 2, -ROUND(7.4), ROUND(7.4) + 1 FROM m_one', None, [['1', '1', '3', '3.5000', '-7', '8']]),
            # 末列 ROUND(7.4, 1) - 0.4（D-b5 五）：DECIMAL 载体走逐对路径，
            # SQLite REAL 文本保留 scale '7.0'——与真实 Doris 一致。
            ('SELECT MOD(FLOOR(7.4), 3), FLOOR(7.4) DIV 2, CEIL(7.4) / 2, TRUNCATE(7.4, 0) % 3, ROUND(7.4) * 2, ROUND(7.4, 1) - 0.4 FROM m_one', None, [['1', '3', '4.0000', '1', '14', '7.0']]),
            ("SELECT 'a' + 'b', '' + 1, '1abc' + 1, 1 + 'abc', 'abc' % 2, MOD('abc', 2), -'abc', ' 1 ' + 0, 'inf' + 0, '1_000' + 0 FROM m_one", None, "ERROR string literal 'a' cannot be cast to double"),
            ("SELECT '1' + 0, '01' + 0, '+1' + 0, '9007199254740993' + 0, '1' + '2', '1.5' * '2', '1e2' + 0, '.5' + 0, '1.' + 0, '1e400' + 0, '-1e400' + 0, MOD('7', 3), -'1', '7' % 3 FROM m_one", None, [['1', '1', '1', '9007199254740993', '3', '3', '100', '0.5', '1', 'Infinity', '-Infinity', '1', '-1', '1']]),
            ("SELECT 'abc' / 2, 'abc' DIV 2, ABS('abc'), SQRT('abc'), POW('abc', 2), ROUND('abc'), FLOOR('abc'), TRUNCATE('abc', 1) FROM m_one", None, [['NULL', 'NULL', 'NULL', 'NULL', 'NULL', 'NULL', 'NULL', 'NULL']]),
            ("SELECT ABS('-9223372036854775808'), ABS('-123456789012345678901234567890'), CEIL('-9007199254740993'), FLOOR('9007199254740993.7'), ROUND('9007199254740993.4'), ROUND('9007199254740993', 2), TRUNCATE('-1.5', 1) FROM m_one", None, [['9.223372036854776e+18', '1.2345678901234568e+29', '-9007199254740993', '9007199254740993', '9007199254740993', '9007199254740993.00', '-1.5']]),
            ("SELECT MOD(7, '3'), MOD(7, 'abc'), MOD('7', '3'), 7 % '3', '3' % 7, '7.5' % 2, '7' % '2.5' FROM m_one", None, "ERROR string literal 'abc' cannot be cast to double"),
            ("SELECT CASE WHEN 1 = 1 THEN 'abc' ELSE 'z' END + 1 FROM m_one", None, [['NULL']]),
            ("SELECT CASE WHEN 1 = 1 THEN 'abc' ELSE 'z' END - 1 FROM m_one", None, [['NULL']]),
            ("SELECT CASE WHEN 1 = 1 THEN 'abc' ELSE 'z' END * 2 FROM m_one", None, [['NULL']]),
            ("SELECT CASE WHEN 1 = 1 THEN 'abc' ELSE 'z' END % 2 FROM m_one", None, [['NULL']]),
            ("SELECT -CASE WHEN 1 = 1 THEN 'abc' ELSE 'z' END FROM m_one", None, [['NULL']]),
            ("SELECT MOD(CASE WHEN 1 = 1 THEN 'abc' ELSE 'z' END, 3) FROM m_one", None, [['NULL']]),
            ("SELECT CASE WHEN 1 = 1 THEN 'abc' ELSE 'z' END / 2 FROM m_one", None, [['NULL']]),
            ("SELECT CASE WHEN 1 = 1 THEN 'abc' ELSE 'z' END DIV 2 FROM m_one", None, [['NULL']]),
            ("SELECT CASE WHEN 1 = 1 THEN '3' ELSE 'z' END + 1, CASE WHEN 1 = 1 THEN '3' ELSE 'z' END * 2, -CASE WHEN 1 = 1 THEN '3' ELSE 'z' END, CASE WHEN 1 = 1 THEN '3' ELSE 'z' END % 2 FROM m_one", None, [['4', '6', '-3', '1']]),
            ("SELECT (SELECT 'abc') + 1 FROM m_one", None, "ERROR string literal 'abc' cannot be cast to double"),
            ("SELECT (SELECT 'abc') - 1 FROM m_one", None, "ERROR string literal 'abc' cannot be cast to double"),
            ("SELECT (SELECT 'abc') * 2 FROM m_one", None, "ERROR string literal 'abc' cannot be cast to double"),
            ("SELECT (SELECT 'abc') % 2 FROM m_one", None, "ERROR string literal 'abc' cannot be cast to double"),
            ("SELECT -(SELECT 'abc') FROM m_one", None, "ERROR string literal 'abc' cannot be cast to double"),
            ("SELECT (SELECT 'abc') / 2 FROM m_one", None, [['NULL']]),
            ("SELECT (SELECT 'abc') DIV 2 FROM m_one", None, [['NULL']]),
            ("SELECT (SELECT '3') + 1, (SELECT '3') * 2, -(SELECT '3'), (SELECT '3') % 2 FROM m_one", None, [['4', '6', '-3', '1']]),
            ("SELECT IF(1 = 1, 'abc', 'z') + 1, IF(1 = 1, 'abc', 'z') * 2, IF(1 = 1, 'abc', 'z') - 1, -IF(1 = 1, 'abc', 'z'), IF(1 = 1, 'abc', 'z') % 2, IF(1 = 1, 'abc', 'z') / 2, IF(1 = 1, 'abc', 'z') DIV 2, MOD(IF(1 = 1, 'abc', 'z'), 3) FROM m_one", None, [['NULL', 'NULL', 'NULL', 'NULL', 'NULL', 'NULL', 'NULL', 'NULL']]),
        ]
        self._check(cases)

    # ------------------------------------------------

    def test_g12_nonfinite(self) -> None:
        """非有限浮点文本/CAST/传播（g12 全量）"""
        cases = [
            ('SELECT 1e308 * 10, -1e308 * 10, ABS(1e308) * 100, SQRT(1e308) * 100, EXP(1000), LN(0), LN(-1), LOG(0), LOG(-1) FROM m_one', None, [['Infinity', '-Infinity', 'Infinity', '1e+156', 'Infinity', 'NULL', 'NULL', 'NULL', 'NULL']]),
            ('SELECT 1e308 + 1e308, 1e308 * 1e308, CAST(1e308 AS DOUBLE) * 10, -(1e308 * 10), POW(10, 308) * 10, 1e-323 * 10, 1e308 / 1e-308 FROM m_one', None, [['Infinity', 'Infinity', 'Infinity', '-Infinity', 'Infinity', '1e-322', 'Infinity']]),
            ('SELECT ABS(1e308) * 100 / 10, 1e308 * 10 + 1, 1e308 * 10 * 0, 1e308 * 10 - 1e308 * 10, 1e308 * 10 % 3, 1e308 * 10 DIV 3 FROM m_one', None, [['Infinity', 'Infinity', 'NaN', 'NaN', 'NaN', 'NULL']]),
            ('SELECT CAST(1e308 * 10 AS DOUBLE), CAST(1e308 * 10 AS STRING), CAST(-1e308 * 10 AS STRING), CAST(EXP(1000) AS STRING), CAST(1e308 * 10 AS CHAR) FROM m_one', None, [['Infinity', 'Infinity', '-Infinity', 'Infinity', 'Infinity']]),
            ('SELECT CAST(1e308 * 10 AS INT), CAST(1e308 * 10 AS BIGINT), CAST(-1e308 * 10 AS INT), CAST(1e308 * 10 AS DECIMAL(10, 2)), CAST(1e308 * 10 AS BOOLEAN) FROM m_one', None, [['NULL', 'NULL', 'NULL', 'NULL', '1']]),
            ('SELECT CASE WHEN 1 = 1 THEN 1e308 * 10 ELSE 0 END, COALESCE(NULL, 1e308 * 10), IFNULL(NULL, -1e308 * 10), ABS(ABS(1e308) * 100) FROM m_one', None, [['Infinity', 'Infinity', '-Infinity', 'Infinity']]),
            ('SELECT SUM(x), MAX(x), MIN(x), AVG(x), SUM(y) FROM (SELECT 1e308 * 10 AS x, -1e308 * 10 AS y) t', None, [['Infinity', 'Infinity', 'Infinity', 'Infinity', '-Infinity']]),
            ("SELECT SQRT('nan') / 2, POW('nan', 2) + 1, ABS('nan') * 2, CAST('nan' AS DOUBLE) + 1, CAST('nan' AS DOUBLE) * 2, -CAST('nan' AS DOUBLE), MOD(CAST('nan' AS DOUBLE), 3), CAST('nan' AS DOUBLE) DIV 2, CAST('nan' AS DOUBLE) % 2 FROM m_one", None, [['NaN', 'NaN', 'NaN', 'NaN', 'NaN', 'NaN', 'NaN', 'NULL', 'NaN']]),
            ("SELECT CAST('nan' AS DOUBLE) + 1, CAST('nan' AS DOUBLE) - 1, CAST('nan' AS DOUBLE) * 2, -CAST('nan' AS DOUBLE), 1 + CAST('nan' AS DOUBLE), 2 * CAST('nan' AS DOUBLE) FROM m_one", None, [['NaN', 'NaN', 'NaN', 'NaN', 'NaN', 'NaN']]),
            ('SELECT vc + 1, vc - 1, vc * 2, -vc, vc % 3, MOD(vc, 2), vc / 2, vc DIV 2, ABS(vc), SQRT(vc) FROM m_s2 WHERE id = 1', None, [['NaN', 'NaN', 'NaN', 'NaN', 'NaN', 'NaN', 'NaN', 'NULL', 'NaN', 'NaN']]),
            ('SELECT vc + 1, vc - 1, vc * 2, -vc, vc / 2, ABS(vc) FROM m_s2 WHERE id = 2', None, [['Infinity', 'Infinity', 'Infinity', '-Infinity', 'Infinity', 'Infinity']]),
            ('SELECT ABS(dbl), dbl + 1, dbl * 2, dbl / 2, dbl DIV 2, dbl % 2, -dbl, dbl + dbl, dbl - dbl, dbl * 0, SQRT(dbl), POW(dbl, 2) FROM m_dbl ORDER BY id', None, [['NaN', 'NaN', 'NaN', 'NaN', 'NULL', 'NaN', 'NaN', 'NaN', 'NaN', 'NaN', 'NaN', 'NaN'], ['Infinity', 'Infinity', 'Infinity', 'Infinity', 'NULL', 'NaN', '-Infinity', 'Infinity', 'NaN', 'NaN', 'Infinity', 'Infinity'], ['Infinity', '-Infinity', '-Infinity', '-Infinity', 'NULL', 'NaN', 'Infinity', '-Infinity', 'NaN', 'NaN', 'NULL', 'Infinity'], ['1.5', '2.5', '3', '0.75', '0', '1.5', '-1.5', '3', '0', '0', '1.224744871391589', '2.25']]),
            ('SELECT dbl + dbl, dbl - dbl, dbl * 0, dbl / dbl, dbl % 2, dbl DIV 2 FROM m_dbl WHERE id = 1', None, [['NaN', 'NaN', 'NaN', 'NaN', 'NaN', 'NULL']]),
            ('SELECT SUM(dbl), MAX(dbl), MIN(dbl), AVG(dbl) FROM m_dbl', None, [['NaN', 'NaN', '-Infinity', 'NaN']]),
        ]
        self._check(cases)

    # ------------------------------------------------

    def test_g1_operand_shape_x_operator(self) -> None:
        """操作数形状 x 运算符（g1 全部当前不一致格 + 每运算符 3 个一致格护栏）"""
        cases = [
            ('SELECT 7 / ABS(3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT 7 % ABS(3) FROM m_one', None, [['1']]),
            ('SELECT 7 DIV ABS(3) FROM m_one', None, [['2']]),
            ('SELECT 7 / (1 + 2) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT 7 DIV (1 + 2) FROM m_one', None, [['2']]),
            ('SELECT 7 / CAST(3 AS BIGINT) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT 7 % CAST(3 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT 7 DIV CAST(3 AS BIGINT) FROM m_one', None, [['2']]),
            ('SELECT 7 / CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT 7 DIV CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2']]),
            ('SELECT 7 / (SELECT 3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT 7 DIV (SELECT 3) FROM m_one', None, [['2']]),
            ('SELECT ABS(7) / 3 FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ABS(7) DIV 3 FROM m_one', None, [['2']]),
            ('SELECT ABS(7) / ABS(3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ABS(7) DIV ABS(3) FROM m_one', None, [['2']]),
            ('SELECT ABS(7) / (1 + 2) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ABS(7) DIV (1 + 2) FROM m_one', None, [['2']]),
            ('SELECT ABS(7) / CAST(3 AS BIGINT) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ABS(7) DIV CAST(3 AS BIGINT) FROM m_one', None, [['2']]),
            ('SELECT ABS(7) / CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ABS(7) DIV CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2']]),
            ('SELECT ABS(7) / (SELECT 3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ABS(7) DIV (SELECT 3) FROM m_one', None, [['2']]),
            ('SELECT ABS(7) DIV NULL FROM m_one', None, [['NULL']]),
            ('SELECT ABS(7) DIV 0 FROM m_one', None, [['NULL']]),
            ('SELECT ABS(7) / -3 FROM m_one', None, [['-2.3333333333333335']]),
            ('SELECT ABS(7) DIV -3 FROM m_one', None, [['-2']]),
            ('SELECT ABS(7) DIV FALSE FROM m_one', None, [['NULL']]),
            ('SELECT (3 + 4) / 3 FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT (3 + 4) DIV 3 FROM m_one', None, [['2']]),
            ('SELECT (3 + 4) / ABS(3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT (3 + 4) DIV ABS(3) FROM m_one', None, [['2']]),
            ('SELECT (3 + 4) / (1 + 2) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT (3 + 4) DIV (1 + 2) FROM m_one', None, [['2']]),
            ('SELECT (3 + 4) / CAST(3 AS BIGINT) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT (3 + 4) DIV CAST(3 AS BIGINT) FROM m_one', None, [['2']]),
            ('SELECT (3 + 4) / CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT (3 + 4) DIV CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2']]),
            ('SELECT (3 + 4) / (SELECT 3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT (3 + 4) DIV (SELECT 3) FROM m_one', None, [['2']]),
            ('SELECT (3 + 4) DIV NULL FROM m_one', None, [['NULL']]),
            ('SELECT (3 + 4) DIV 0 FROM m_one', None, [['NULL']]),
            ('SELECT (3 + 4) / -3 FROM m_one', None, [['-2.3333333333333335']]),
            ('SELECT (3 + 4) DIV -3 FROM m_one', None, [['-2']]),
            ('SELECT (3 + 4) DIV FALSE FROM m_one', None, [['NULL']]),
            ('SELECT ((3 + 4)) / 3 FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ((3 + 4)) DIV 3 FROM m_one', None, [['2']]),
            ('SELECT ((3 + 4)) / ABS(3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ((3 + 4)) DIV ABS(3) FROM m_one', None, [['2']]),
            ('SELECT ((3 + 4)) / (1 + 2) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ((3 + 4)) DIV (1 + 2) FROM m_one', None, [['2']]),
            ('SELECT ((3 + 4)) / CAST(3 AS BIGINT) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ((3 + 4)) DIV CAST(3 AS BIGINT) FROM m_one', None, [['2']]),
            ('SELECT ((3 + 4)) / CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ((3 + 4)) DIV CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2']]),
            ('SELECT ((3 + 4)) / (SELECT 3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ((3 + 4)) DIV (SELECT 3) FROM m_one', None, [['2']]),
            ('SELECT ((3 + 4)) DIV NULL FROM m_one', None, [['NULL']]),
            ('SELECT ((3 + 4)) DIV 0 FROM m_one', None, [['NULL']]),
            ('SELECT ((3 + 4)) / -3 FROM m_one', None, [['-2.3333333333333335']]),
            ('SELECT ((3 + 4)) DIV -3 FROM m_one', None, [['-2']]),
            ('SELECT ((3 + 4)) DIV FALSE FROM m_one', None, [['NULL']]),
            ('SELECT CAST(7 AS BIGINT) / 3 FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CAST(7 AS BIGINT) DIV 3 FROM m_one', None, [['2']]),
            ('SELECT CAST(7 AS BIGINT) / ABS(3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CAST(7 AS BIGINT) DIV ABS(3) FROM m_one', None, [['2']]),
            ('SELECT CAST(7 AS BIGINT) / (1 + 2) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CAST(7 AS BIGINT) DIV (1 + 2) FROM m_one', None, [['2']]),
            ('SELECT CAST(7 AS BIGINT) / CAST(3 AS BIGINT) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CAST(7 AS BIGINT) DIV CAST(3 AS BIGINT) FROM m_one', None, [['2']]),
            ('SELECT CAST(7 AS BIGINT) / CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CAST(7 AS BIGINT) DIV CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2']]),
            ('SELECT CAST(7 AS BIGINT) / (SELECT 3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CAST(7 AS BIGINT) DIV (SELECT 3) FROM m_one', None, [['2']]),
            ('SELECT CAST(7 AS BIGINT) DIV NULL FROM m_one', None, [['NULL']]),
            ('SELECT CAST(7 AS BIGINT) DIV 0 FROM m_one', None, [['NULL']]),
            ('SELECT CAST(7 AS BIGINT) / -3 FROM m_one', None, [['-2.3333333333333335']]),
            ('SELECT CAST(7 AS BIGINT) DIV -3 FROM m_one', None, [['-2']]),
            ('SELECT CAST(7 AS BIGINT) DIV FALSE FROM m_one', None, [['NULL']]),
            ("SELECT CAST('7' AS INT) / 3 FROM m_one", None, [['2.3333333333333335']]),
            ("SELECT CAST('7' AS INT) DIV 3 FROM m_one", None, [['2']]),
            ("SELECT CAST('7' AS INT) / ABS(3) FROM m_one", None, [['2.3333333333333335']]),
            ("SELECT CAST('7' AS INT) DIV ABS(3) FROM m_one", None, [['2']]),
            ("SELECT CAST('7' AS INT) / (1 + 2) FROM m_one", None, [['2.3333333333333335']]),
            ("SELECT CAST('7' AS INT) DIV (1 + 2) FROM m_one", None, [['2']]),
            ("SELECT CAST('7' AS INT) / CAST(3 AS BIGINT) FROM m_one", None, [['2.3333333333333335']]),
            ("SELECT CAST('7' AS INT) DIV CAST(3 AS BIGINT) FROM m_one", None, [['2']]),
            ("SELECT CAST('7' AS INT) / CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one", None, [['2.3333333333333335']]),
            ("SELECT CAST('7' AS INT) DIV CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one", None, [['2']]),
            ("SELECT CAST('7' AS INT) / (SELECT 3) FROM m_one", None, [['2.3333333333333335']]),
            ("SELECT CAST('7' AS INT) DIV (SELECT 3) FROM m_one", None, [['2']]),
            ("SELECT CAST('7' AS INT) DIV NULL FROM m_one", None, [['NULL']]),
            ("SELECT CAST('7' AS INT) DIV 0 FROM m_one", None, [['NULL']]),
            ("SELECT CAST('7' AS INT) / -3 FROM m_one", None, [['-2.3333333333333335']]),
            ("SELECT CAST('7' AS INT) DIV -3 FROM m_one", None, [['-2']]),
            ("SELECT CAST('7' AS INT) DIV FALSE FROM m_one", None, [['NULL']]),
            ('SELECT CASE WHEN id = 1 THEN 7 ELSE 0 END / 3 FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CASE WHEN id = 1 THEN 7 ELSE 0 END DIV 3 FROM m_one', None, [['2']]),
            ('SELECT CASE WHEN id = 1 THEN 7 ELSE 0 END / ABS(3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CASE WHEN id = 1 THEN 7 ELSE 0 END DIV ABS(3) FROM m_one', None, [['2']]),
            ('SELECT CASE WHEN id = 1 THEN 7 ELSE 0 END / (1 + 2) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CASE WHEN id = 1 THEN 7 ELSE 0 END DIV (1 + 2) FROM m_one', None, [['2']]),
            ('SELECT CASE WHEN id = 1 THEN 7 ELSE 0 END / CAST(3 AS BIGINT) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CASE WHEN id = 1 THEN 7 ELSE 0 END DIV CAST(3 AS BIGINT) FROM m_one', None, [['2']]),
            ('SELECT CASE WHEN id = 1 THEN 7 ELSE 0 END / CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CASE WHEN id = 1 THEN 7 ELSE 0 END DIV CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2']]),
            ('SELECT CASE WHEN id = 1 THEN 7 ELSE 0 END / (SELECT 3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CASE WHEN id = 1 THEN 7 ELSE 0 END DIV (SELECT 3) FROM m_one', None, [['2']]),
            ('SELECT CASE WHEN id = 1 THEN 7 ELSE 0 END DIV NULL FROM m_one', None, [['NULL']]),
            ('SELECT CASE WHEN id = 1 THEN 7 ELSE 0 END DIV 0 FROM m_one', None, [['NULL']]),
            ('SELECT CASE WHEN id = 1 THEN 7 ELSE 0 END / -3 FROM m_one', None, [['-2.3333333333333335']]),
            ('SELECT CASE WHEN id = 1 THEN 7 ELSE 0 END DIV -3 FROM m_one', None, [['-2']]),
            ('SELECT CASE WHEN id = 1 THEN 7 ELSE 0 END DIV FALSE FROM m_one', None, [['NULL']]),
            ('SELECT CASE id WHEN 1 THEN 7 ELSE 0 END / 3 FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CASE id WHEN 1 THEN 7 ELSE 0 END DIV 3 FROM m_one', None, [['2']]),
            ('SELECT CASE id WHEN 1 THEN 7 ELSE 0 END / ABS(3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CASE id WHEN 1 THEN 7 ELSE 0 END DIV ABS(3) FROM m_one', None, [['2']]),
            ('SELECT CASE id WHEN 1 THEN 7 ELSE 0 END / (1 + 2) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CASE id WHEN 1 THEN 7 ELSE 0 END DIV (1 + 2) FROM m_one', None, [['2']]),
            ('SELECT CASE id WHEN 1 THEN 7 ELSE 0 END / CAST(3 AS BIGINT) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CASE id WHEN 1 THEN 7 ELSE 0 END DIV CAST(3 AS BIGINT) FROM m_one', None, [['2']]),
            ('SELECT CASE id WHEN 1 THEN 7 ELSE 0 END / CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CASE id WHEN 1 THEN 7 ELSE 0 END DIV CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2']]),
            ('SELECT CASE id WHEN 1 THEN 7 ELSE 0 END / (SELECT 3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT CASE id WHEN 1 THEN 7 ELSE 0 END DIV (SELECT 3) FROM m_one', None, [['2']]),
            ('SELECT CASE id WHEN 1 THEN 7 ELSE 0 END DIV NULL FROM m_one', None, [['NULL']]),
            ('SELECT CASE id WHEN 1 THEN 7 ELSE 0 END DIV 0 FROM m_one', None, [['NULL']]),
            ('SELECT CASE id WHEN 1 THEN 7 ELSE 0 END / -3 FROM m_one', None, [['-2.3333333333333335']]),
            ('SELECT CASE id WHEN 1 THEN 7 ELSE 0 END DIV -3 FROM m_one', None, [['-2']]),
            ('SELECT CASE id WHEN 1 THEN 7 ELSE 0 END DIV FALSE FROM m_one', None, [['NULL']]),
            ('SELECT (SELECT 7) / 3 FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT (SELECT 7) DIV 3 FROM m_one', None, [['2']]),
            ('SELECT (SELECT 7) / ABS(3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT (SELECT 7) DIV ABS(3) FROM m_one', None, [['2']]),
            ('SELECT (SELECT 7) / (1 + 2) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT (SELECT 7) DIV (1 + 2) FROM m_one', None, [['2']]),
            ('SELECT (SELECT 7) / CAST(3 AS BIGINT) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT (SELECT 7) DIV CAST(3 AS BIGINT) FROM m_one', None, [['2']]),
            ('SELECT (SELECT 7) / CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT (SELECT 7) DIV CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2']]),
            ('SELECT (SELECT 7) / (SELECT 3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT (SELECT 7) DIV (SELECT 3) FROM m_one', None, [['2']]),
            ('SELECT (SELECT 7) DIV NULL FROM m_one', None, [['NULL']]),
            ('SELECT (SELECT 7) DIV 0 FROM m_one', None, [['NULL']]),
            ('SELECT (SELECT 7) / -3 FROM m_one', None, [['-2.3333333333333335']]),
            ('SELECT (SELECT 7) DIV -3 FROM m_one', None, [['-2']]),
            ('SELECT (SELECT 7) DIV FALSE FROM m_one', None, [['NULL']]),
            ('SELECT ABS(ABS(-7)) / 3 FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ABS(ABS(-7)) DIV 3 FROM m_one', None, [['2']]),
            ('SELECT ABS(ABS(-7)) / ABS(3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ABS(ABS(-7)) DIV ABS(3) FROM m_one', None, [['2']]),
            ('SELECT ABS(ABS(-7)) / (1 + 2) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ABS(ABS(-7)) DIV (1 + 2) FROM m_one', None, [['2']]),
            ('SELECT ABS(ABS(-7)) / CAST(3 AS BIGINT) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ABS(ABS(-7)) DIV CAST(3 AS BIGINT) FROM m_one', None, [['2']]),
            ('SELECT ABS(ABS(-7)) / CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ABS(ABS(-7)) DIV CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2']]),
            ('SELECT ABS(ABS(-7)) / (SELECT 3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT ABS(ABS(-7)) DIV (SELECT 3) FROM m_one', None, [['2']]),
            ('SELECT ABS(ABS(-7)) DIV NULL FROM m_one', None, [['NULL']]),
            ('SELECT ABS(ABS(-7)) DIV 0 FROM m_one', None, [['NULL']]),
            ('SELECT ABS(ABS(-7)) / -3 FROM m_one', None, [['-2.3333333333333335']]),
            ('SELECT ABS(ABS(-7)) DIV -3 FROM m_one', None, [['-2']]),
            ('SELECT ABS(ABS(-7)) DIV FALSE FROM m_one', None, [['NULL']]),
            ('SELECT COALESCE(NULL, 7) / 3 FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT COALESCE(NULL, 7) DIV 3 FROM m_one', None, [['2']]),
            ('SELECT COALESCE(NULL, 7) / ABS(3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT COALESCE(NULL, 7) DIV ABS(3) FROM m_one', None, [['2']]),
            ('SELECT COALESCE(NULL, 7) / (1 + 2) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT COALESCE(NULL, 7) DIV (1 + 2) FROM m_one', None, [['2']]),
            ('SELECT COALESCE(NULL, 7) / CAST(3 AS BIGINT) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT COALESCE(NULL, 7) DIV CAST(3 AS BIGINT) FROM m_one', None, [['2']]),
            ('SELECT COALESCE(NULL, 7) / CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT COALESCE(NULL, 7) DIV CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2']]),
            ('SELECT COALESCE(NULL, 7) / (SELECT 3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT COALESCE(NULL, 7) DIV (SELECT 3) FROM m_one', None, [['2']]),
            ('SELECT COALESCE(NULL, 7) DIV NULL FROM m_one', None, [['NULL']]),
            ('SELECT COALESCE(NULL, 7) DIV 0 FROM m_one', None, [['NULL']]),
            ('SELECT COALESCE(NULL, 7) / -3 FROM m_one', None, [['-2.3333333333333335']]),
            ('SELECT COALESCE(NULL, 7) DIV -3 FROM m_one', None, [['-2']]),
            ('SELECT COALESCE(NULL, 7) DIV FALSE FROM m_one', None, [['NULL']]),
            ('SELECT IFNULL(NULL, 7) / 3 FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT IFNULL(NULL, 7) DIV 3 FROM m_one', None, [['2']]),
            ('SELECT IFNULL(NULL, 7) / ABS(3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT IFNULL(NULL, 7) DIV ABS(3) FROM m_one', None, [['2']]),
            ('SELECT IFNULL(NULL, 7) / (1 + 2) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT IFNULL(NULL, 7) DIV (1 + 2) FROM m_one', None, [['2']]),
            ('SELECT IFNULL(NULL, 7) / CAST(3 AS BIGINT) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT IFNULL(NULL, 7) DIV CAST(3 AS BIGINT) FROM m_one', None, [['2']]),
            ('SELECT IFNULL(NULL, 7) / CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT IFNULL(NULL, 7) DIV CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['2']]),
            ('SELECT IFNULL(NULL, 7) / (SELECT 3) FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT IFNULL(NULL, 7) DIV (SELECT 3) FROM m_one', None, [['2']]),
            ('SELECT IFNULL(NULL, 7) DIV NULL FROM m_one', None, [['NULL']]),
            ('SELECT IFNULL(NULL, 7) DIV 0 FROM m_one', None, [['NULL']]),
            ('SELECT IFNULL(NULL, 7) / -3 FROM m_one', None, [['-2.3333333333333335']]),
            ('SELECT IFNULL(NULL, 7) DIV -3 FROM m_one', None, [['-2']]),
            ('SELECT IFNULL(NULL, 7) DIV FALSE FROM m_one', None, [['NULL']]),
            ('SELECT MOD(8, 7) / 3 FROM m_one', None, [['0.3333333333333333']]),
            ('SELECT MOD(8, 7) DIV 3 FROM m_one', None, [['0']]),
            ('SELECT MOD(8, 7) / ABS(3) FROM m_one', None, [['0.3333333333333333']]),
            ('SELECT MOD(8, 7) DIV ABS(3) FROM m_one', None, [['0']]),
            ('SELECT MOD(8, 7) / (1 + 2) FROM m_one', None, [['0.3333333333333333']]),
            ('SELECT MOD(8, 7) DIV (1 + 2) FROM m_one', None, [['0']]),
            ('SELECT MOD(8, 7) / CAST(3 AS BIGINT) FROM m_one', None, [['0.3333333333333333']]),
            ('SELECT MOD(8, 7) DIV CAST(3 AS BIGINT) FROM m_one', None, [['0']]),
            ('SELECT MOD(8, 7) / CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['0.3333333333333333']]),
            ('SELECT MOD(8, 7) DIV CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['0']]),
            ('SELECT MOD(8, 7) / (SELECT 3) FROM m_one', None, [['0.3333333333333333']]),
            ('SELECT MOD(8, 7) DIV (SELECT 3) FROM m_one', None, [['0']]),
            ('SELECT MOD(8, 7) DIV NULL FROM m_one', None, [['NULL']]),
            ('SELECT MOD(8, 7) DIV 0 FROM m_one', None, [['NULL']]),
            ('SELECT MOD(8, 7) / -3 FROM m_one', None, [['-0.3333333333333333']]),
            ('SELECT MOD(8, 7) DIV -3 FROM m_one', None, [['0']]),
            ('SELECT MOD(8, 7) DIV FALSE FROM m_one', None, [['NULL']]),
            ('SELECT NULL % ABS(3) FROM m_one', None, [['NULL']]),
            ('SELECT NULL DIV ABS(3) FROM m_one', None, [['NULL']]),
            ('SELECT NULL DIV (1 + 2) FROM m_one', None, [['NULL']]),
            ('SELECT NULL % CAST(3 AS BIGINT) FROM m_one', None, [['NULL']]),
            ('SELECT NULL DIV CAST(3 AS BIGINT) FROM m_one', None, [['NULL']]),
            ('SELECT NULL DIV CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['NULL']]),
            ('SELECT NULL DIV (SELECT 3) FROM m_one', None, [['NULL']]),
            ('SELECT -7 / ABS(3) FROM m_one', None, [['-2.3333333333333335']]),
            ('SELECT -7 % ABS(3) FROM m_one', None, [['-1']]),
            ('SELECT -7 DIV ABS(3) FROM m_one', None, [['-2']]),
            ('SELECT -7 / (1 + 2) FROM m_one', None, [['-2.3333333333333335']]),
            ('SELECT -7 DIV (1 + 2) FROM m_one', None, [['-2']]),
            ('SELECT -7 / CAST(3 AS BIGINT) FROM m_one', None, [['-2.3333333333333335']]),
            ('SELECT -7 % CAST(3 AS BIGINT) FROM m_one', None, [['-1']]),
            ('SELECT -7 DIV CAST(3 AS BIGINT) FROM m_one', None, [['-2']]),
            ('SELECT -7 / CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['-2.3333333333333335']]),
            ('SELECT -7 DIV CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['-2']]),
            ('SELECT -7 / (SELECT 3) FROM m_one', None, [['-2.3333333333333335']]),
            ('SELECT -7 DIV (SELECT 3) FROM m_one', None, [['-2']]),
            ('SELECT TRUE / ABS(3) FROM m_one', None, [['0.3333333333333333']]),
            ('SELECT TRUE % ABS(3) FROM m_one', None, [['1']]),
            ('SELECT TRUE DIV ABS(3) FROM m_one', None, [['0']]),
            ('SELECT TRUE / (1 + 2) FROM m_one', None, [['0.3333333333333333']]),
            ('SELECT TRUE DIV (1 + 2) FROM m_one', None, [['0']]),
            ('SELECT TRUE / CAST(3 AS BIGINT) FROM m_one', None, [['0.3333333333333333']]),
            ('SELECT TRUE % CAST(3 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT TRUE DIV CAST(3 AS BIGINT) FROM m_one', None, [['0']]),
            ('SELECT TRUE / CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['0.3333333333333333']]),
            ('SELECT TRUE DIV CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['0']]),
            ('SELECT TRUE / (SELECT 3) FROM m_one', None, [['0.3333333333333333']]),
            ('SELECT TRUE DIV (SELECT 3) FROM m_one', None, [['0']]),
            ('SELECT 7 + 3 FROM m_one', None, [['10']]),
            ('SELECT 7 + ABS(3) FROM m_one', None, [['10']]),
            ('SELECT 7 + (1 + 2) FROM m_one', None, [['10']]),
            ('SELECT 7 - 3 FROM m_one', None, [['4']]),
            ('SELECT 7 - ABS(3) FROM m_one', None, [['4']]),
            ('SELECT 7 - CAST(3 AS BIGINT) FROM m_one', None, [['4']]),
            ('SELECT 7 * 3 FROM m_one', None, [['21']]),
            ('SELECT 7 * ABS(3) FROM m_one', None, [['21']]),
            ('SELECT 7 * CAST(3 AS BIGINT) FROM m_one', None, [['21']]),
            ('SELECT 7 / 3 FROM m_one', None, [['2.3333333333333335']]),
            ('SELECT 7 / NULL FROM m_one', None, [['NULL']]),
            ('SELECT 7 / 0 FROM m_one', None, [['NULL']]),
            ('SELECT 7 % 3 FROM m_one', None, [['1']]),
            ('SELECT 7 % CASE WHEN id = 1 THEN 3 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT 7 % (SELECT 3) FROM m_one', None, [['1']]),
            ('SELECT 7 DIV 3 FROM m_one', None, [['2']]),
            ('SELECT 7 DIV NULL FROM m_one', None, [['NULL']]),
            ('SELECT 7 DIV 0 FROM m_one', None, [['NULL']]),
        ]
        self._check(cases)

    # ------------------------------------------------

    def test_g4_logical_or_shapes(self) -> None:
        """||（真/假/NULL x 普通/聚合形状，含 WHERE/CASE 上下文；g4 不一致格全量 + 一致格采样）"""
        cases = [
            ('SELECT 1 || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT 1 || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || 1 FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || ABS(1) FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || (1) FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || CAST(1 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || (SELECT 1) FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || COALESCE(NULL, 1) FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || IFNULL(0, 1) FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || MOD(5, 2) FROM m_one', None, [['1']]),
            ("SELECT ABS(1) || '1' FROM m_one", None, [['1']]),
            ("SELECT ABS(1) || 'true' FROM m_one", None, [['1']]),
            ('SELECT ABS(1) || id FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || 1 + 0 FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || NOT 0 FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || id = 1 FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || 0 FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || ABS(0) FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || (0) FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || CAST(0 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || (SELECT 0) FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || id - 1 FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || 0 * 1 FROM m_one', None, [['1']]),
            ("SELECT ABS(1) || '0' FROM m_one", None, [['1']]),
            ("SELECT ABS(1) || 'false' FROM m_one", None, [['1']]),
            ('SELECT ABS(1) || NOT 1 FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || id = 2 FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || NULL FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || ABS(NULL) FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || (NULL) FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || CAST(NULL AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT ABS(1) || (SELECT NULL) FROM m_one', None, [['1']]),
            ("SELECT ABS(1) || 'abc' FROM m_one", None, [['1']]),
            ("SELECT ABS(1) || '' FROM m_one", None, [['1']]),
            ('SELECT ABS(1) || id = NULL FROM m_one', None, [['1']]),
            ('SELECT (1) || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT (1) || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || 1 FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || ABS(1) FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || (1) FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || CAST(1 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || (SELECT 1) FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || COALESCE(NULL, 1) FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || IFNULL(0, 1) FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || MOD(5, 2) FROM m_one', None, [['1']]),
            ("SELECT CAST(1 AS BIGINT) || '1' FROM m_one", None, [['1']]),
            ("SELECT CAST(1 AS BIGINT) || 'true' FROM m_one", None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || id FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || 1 + 0 FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || NOT 0 FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || id = 1 FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || 0 FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || ABS(0) FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || (0) FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || CAST(0 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || (SELECT 0) FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || id - 1 FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || 0 * 1 FROM m_one', None, [['1']]),
            ("SELECT CAST(1 AS BIGINT) || '0' FROM m_one", None, [['1']]),
            ("SELECT CAST(1 AS BIGINT) || 'false' FROM m_one", None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || NOT 1 FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || id = 2 FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || NULL FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || ABS(NULL) FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || (NULL) FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || CAST(NULL AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || (SELECT NULL) FROM m_one', None, [['1']]),
            ("SELECT CAST(1 AS BIGINT) || 'abc' FROM m_one", None, [['1']]),
            ("SELECT CAST(1 AS BIGINT) || '' FROM m_one", None, [['1']]),
            ('SELECT CAST(1 AS BIGINT) || id = NULL FROM m_one', None, [['1']]),
            ('SELECT CASE WHEN id = 1 THEN 1 ELSE 0 END || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT CASE WHEN id = 1 THEN 1 ELSE 0 END || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['1']]),
            ('SELECT (SELECT 1) || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT (SELECT 1) || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || 1 FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || ABS(1) FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || (1) FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || CAST(1 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || (SELECT 1) FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || COALESCE(NULL, 1) FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || IFNULL(0, 1) FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || MOD(5, 2) FROM m_one', None, [['1']]),
            ("SELECT COALESCE(NULL, 1) || '1' FROM m_one", None, [['1']]),
            ("SELECT COALESCE(NULL, 1) || 'true' FROM m_one", None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || id FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || 1 + 0 FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || NOT 0 FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || id = 1 FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || 0 FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || ABS(0) FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || (0) FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || CAST(0 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || (SELECT 0) FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || id - 1 FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || 0 * 1 FROM m_one', None, [['1']]),
            ("SELECT COALESCE(NULL, 1) || '0' FROM m_one", None, [['1']]),
            ("SELECT COALESCE(NULL, 1) || 'false' FROM m_one", None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || NOT 1 FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || id = 2 FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || NULL FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || ABS(NULL) FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || (NULL) FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || CAST(NULL AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || (SELECT NULL) FROM m_one', None, [['1']]),
            ("SELECT COALESCE(NULL, 1) || 'abc' FROM m_one", None, [['1']]),
            ("SELECT COALESCE(NULL, 1) || '' FROM m_one", None, [['1']]),
            ('SELECT COALESCE(NULL, 1) || id = NULL FROM m_one', None, [['1']]),
            ('SELECT IFNULL(0, 1) || 1 FROM m_one', None, [['1']]),
            ('SELECT IFNULL(0, 1) || ABS(1) FROM m_one', None, [['1']]),
            ('SELECT IFNULL(0, 1) || (1) FROM m_one', None, [['1']]),
            ('SELECT IFNULL(0, 1) || CAST(1 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT IFNULL(0, 1) || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT IFNULL(0, 1) || (SELECT 1) FROM m_one', None, [['1']]),
            ('SELECT IFNULL(0, 1) || COALESCE(NULL, 1) FROM m_one', None, [['1']]),
            ('SELECT IFNULL(0, 1) || IFNULL(0, 1) FROM m_one', None, [['0']]),
            ('SELECT IFNULL(0, 1) || MOD(5, 2) FROM m_one', None, [['1']]),
            ("SELECT IFNULL(0, 1) || '1' FROM m_one", None, [['1']]),
            ("SELECT IFNULL(0, 1) || 'true' FROM m_one", None, [['1']]),
            ('SELECT IFNULL(0, 1) || id FROM m_one', None, [['1']]),
            ('SELECT IFNULL(0, 1) || 1 + 0 FROM m_one', None, [['1']]),
            ('SELECT IFNULL(0, 1) || NOT 0 FROM m_one', None, [['1']]),
            ('SELECT IFNULL(0, 1) || id = 1 FROM m_one', None, [['1']]),
            ('SELECT IFNULL(0, 1) || 0 FROM m_one', None, [['0']]),
            ('SELECT IFNULL(0, 1) || ABS(0) FROM m_one', None, [['0']]),
            ('SELECT IFNULL(0, 1) || (0) FROM m_one', None, [['0']]),
            ('SELECT IFNULL(0, 1) || CAST(0 AS BIGINT) FROM m_one', None, [['0']]),
            ('SELECT IFNULL(0, 1) || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['0']]),
            ('SELECT IFNULL(0, 1) || (SELECT 0) FROM m_one', None, [['0']]),
            ('SELECT IFNULL(0, 1) || id - 1 FROM m_one', None, [['0']]),
            ('SELECT IFNULL(0, 1) || 0 * 1 FROM m_one', None, [['0']]),
            ("SELECT IFNULL(0, 1) || '0' FROM m_one", None, [['0']]),
            ("SELECT IFNULL(0, 1) || 'false' FROM m_one", None, [['0']]),
            ('SELECT IFNULL(0, 1) || NOT 1 FROM m_one', None, [['0']]),
            ('SELECT IFNULL(0, 1) || id = 2 FROM m_one', None, [['0']]),
            ('SELECT IFNULL(0, 1) || NULL FROM m_one', None, [['NULL']]),
            ('SELECT IFNULL(0, 1) || ABS(NULL) FROM m_one', None, [['NULL']]),
            ('SELECT IFNULL(0, 1) || (NULL) FROM m_one', None, [['NULL']]),
            ('SELECT IFNULL(0, 1) || CAST(NULL AS BIGINT) FROM m_one', None, [['NULL']]),
            ('SELECT IFNULL(0, 1) || (SELECT NULL) FROM m_one', None, [['NULL']]),
            ("SELECT IFNULL(0, 1) || 'abc' FROM m_one", None, [['NULL']]),
            ("SELECT IFNULL(0, 1) || '' FROM m_one", None, [['NULL']]),
            ('SELECT IFNULL(0, 1) || id = NULL FROM m_one', None, [['NULL']]),
            ('SELECT MOD(5, 2) || 1 FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || ABS(1) FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || (1) FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || CAST(1 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || (SELECT 1) FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || COALESCE(NULL, 1) FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || IFNULL(0, 1) FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || MOD(5, 2) FROM m_one', None, [['1']]),
            ("SELECT MOD(5, 2) || '1' FROM m_one", None, [['1']]),
            ("SELECT MOD(5, 2) || 'true' FROM m_one", None, [['1']]),
            ('SELECT MOD(5, 2) || id FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || 1 + 0 FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || NOT 0 FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || id = 1 FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || 0 FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || ABS(0) FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || (0) FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || CAST(0 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || (SELECT 0) FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || id - 1 FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || 0 * 1 FROM m_one', None, [['1']]),
            ("SELECT MOD(5, 2) || '0' FROM m_one", None, [['1']]),
            ("SELECT MOD(5, 2) || 'false' FROM m_one", None, [['1']]),
            ('SELECT MOD(5, 2) || NOT 1 FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || id = 2 FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || NULL FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || ABS(NULL) FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || (NULL) FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || CAST(NULL AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT MOD(5, 2) || (SELECT NULL) FROM m_one', None, [['1']]),
            ("SELECT MOD(5, 2) || 'abc' FROM m_one", None, [['1']]),
            ("SELECT MOD(5, 2) || '' FROM m_one", None, [['1']]),
            ('SELECT MOD(5, 2) || id = NULL FROM m_one', None, [['1']]),
            ("SELECT '1' || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one", None, [['1']]),
            ("SELECT '1' || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one", None, [['1']]),
            ("SELECT 'true' || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one", None, [['1']]),
            ("SELECT 'true' || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one", None, [['1']]),
            ('SELECT id || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT id || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['1']]),
            ('SELECT 1 + 0 || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT 1 + 0 || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['1']]),
            ('SELECT NOT 0 || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT NOT 0 || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['1']]),
            ('SELECT id = 1 || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT id = 1 || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['1']]),
            ('SELECT 0 || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT 0 || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['0']]),
            ('SELECT ABS(0) || 1 FROM m_one', None, [['1']]),
            ('SELECT ABS(0) || ABS(1) FROM m_one', None, [['1']]),
            ('SELECT ABS(0) || (1) FROM m_one', None, [['1']]),
            ('SELECT ABS(0) || CAST(1 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT ABS(0) || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT ABS(0) || (SELECT 1) FROM m_one', None, [['1']]),
            ('SELECT ABS(0) || COALESCE(NULL, 1) FROM m_one', None, [['1']]),
            ('SELECT ABS(0) || IFNULL(0, 1) FROM m_one', None, [['0']]),
            ('SELECT ABS(0) || MOD(5, 2) FROM m_one', None, [['1']]),
            ("SELECT ABS(0) || '1' FROM m_one", None, [['1']]),
            ("SELECT ABS(0) || 'true' FROM m_one", None, [['1']]),
            ('SELECT ABS(0) || id FROM m_one', None, [['1']]),
            ('SELECT ABS(0) || 1 + 0 FROM m_one', None, [['1']]),
            ('SELECT ABS(0) || NOT 0 FROM m_one', None, [['1']]),
            ('SELECT ABS(0) || id = 1 FROM m_one', None, [['1']]),
            ('SELECT ABS(0) || 0 FROM m_one', None, [['0']]),
            ('SELECT ABS(0) || ABS(0) FROM m_one', None, [['0']]),
            ('SELECT ABS(0) || (0) FROM m_one', None, [['0']]),
            ('SELECT ABS(0) || CAST(0 AS BIGINT) FROM m_one', None, [['0']]),
            ('SELECT ABS(0) || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['0']]),
            ('SELECT ABS(0) || (SELECT 0) FROM m_one', None, [['0']]),
            ('SELECT ABS(0) || id - 1 FROM m_one', None, [['0']]),
            ('SELECT ABS(0) || 0 * 1 FROM m_one', None, [['0']]),
            ("SELECT ABS(0) || '0' FROM m_one", None, [['0']]),
            ("SELECT ABS(0) || 'false' FROM m_one", None, [['0']]),
            ('SELECT ABS(0) || NOT 1 FROM m_one', None, [['0']]),
            ('SELECT ABS(0) || id = 2 FROM m_one', None, [['0']]),
            ('SELECT ABS(0) || NULL FROM m_one', None, [['NULL']]),
            ('SELECT ABS(0) || ABS(NULL) FROM m_one', None, [['NULL']]),
            ('SELECT ABS(0) || (NULL) FROM m_one', None, [['NULL']]),
            ('SELECT ABS(0) || CAST(NULL AS BIGINT) FROM m_one', None, [['NULL']]),
            ('SELECT ABS(0) || (SELECT NULL) FROM m_one', None, [['NULL']]),
            ("SELECT ABS(0) || 'abc' FROM m_one", None, [['NULL']]),
            ("SELECT ABS(0) || '' FROM m_one", None, [['NULL']]),
            ('SELECT ABS(0) || id = NULL FROM m_one', None, [['NULL']]),
            ('SELECT (0) || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT (0) || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['0']]),
            ('SELECT CAST(0 AS BIGINT) || 1 FROM m_one', None, [['1']]),
            ('SELECT CAST(0 AS BIGINT) || ABS(1) FROM m_one', None, [['1']]),
            ('SELECT CAST(0 AS BIGINT) || (1) FROM m_one', None, [['1']]),
            ('SELECT CAST(0 AS BIGINT) || CAST(1 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT CAST(0 AS BIGINT) || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT CAST(0 AS BIGINT) || (SELECT 1) FROM m_one', None, [['1']]),
            ('SELECT CAST(0 AS BIGINT) || COALESCE(NULL, 1) FROM m_one', None, [['1']]),
            ('SELECT CAST(0 AS BIGINT) || IFNULL(0, 1) FROM m_one', None, [['0']]),
            ('SELECT CAST(0 AS BIGINT) || MOD(5, 2) FROM m_one', None, [['1']]),
            ("SELECT CAST(0 AS BIGINT) || '1' FROM m_one", None, [['1']]),
            ("SELECT CAST(0 AS BIGINT) || 'true' FROM m_one", None, [['1']]),
            ('SELECT CAST(0 AS BIGINT) || id FROM m_one', None, [['1']]),
            ('SELECT CAST(0 AS BIGINT) || 1 + 0 FROM m_one', None, [['1']]),
            ('SELECT CAST(0 AS BIGINT) || NOT 0 FROM m_one', None, [['1']]),
            ('SELECT CAST(0 AS BIGINT) || id = 1 FROM m_one', None, [['1']]),
            ('SELECT CAST(0 AS BIGINT) || 0 FROM m_one', None, [['0']]),
            ('SELECT CAST(0 AS BIGINT) || ABS(0) FROM m_one', None, [['0']]),
            ('SELECT CAST(0 AS BIGINT) || (0) FROM m_one', None, [['0']]),
            ('SELECT CAST(0 AS BIGINT) || CAST(0 AS BIGINT) FROM m_one', None, [['0']]),
            ('SELECT CAST(0 AS BIGINT) || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['0']]),
            ('SELECT CAST(0 AS BIGINT) || (SELECT 0) FROM m_one', None, [['0']]),
            ('SELECT CAST(0 AS BIGINT) || id - 1 FROM m_one', None, [['0']]),
            ('SELECT CAST(0 AS BIGINT) || 0 * 1 FROM m_one', None, [['0']]),
            ("SELECT CAST(0 AS BIGINT) || '0' FROM m_one", None, [['0']]),
            ("SELECT CAST(0 AS BIGINT) || 'false' FROM m_one", None, [['0']]),
            ('SELECT CAST(0 AS BIGINT) || NOT 1 FROM m_one', None, [['0']]),
            ('SELECT CAST(0 AS BIGINT) || id = 2 FROM m_one', None, [['0']]),
            ('SELECT CAST(0 AS BIGINT) || NULL FROM m_one', None, [['NULL']]),
            ('SELECT CAST(0 AS BIGINT) || ABS(NULL) FROM m_one', None, [['NULL']]),
            ('SELECT CAST(0 AS BIGINT) || (NULL) FROM m_one', None, [['NULL']]),
            ('SELECT CAST(0 AS BIGINT) || CAST(NULL AS BIGINT) FROM m_one', None, [['NULL']]),
            ('SELECT CAST(0 AS BIGINT) || (SELECT NULL) FROM m_one', None, [['NULL']]),
            ("SELECT CAST(0 AS BIGINT) || 'abc' FROM m_one", None, [['NULL']]),
            ("SELECT CAST(0 AS BIGINT) || '' FROM m_one", None, [['NULL']]),
            ('SELECT CAST(0 AS BIGINT) || id = NULL FROM m_one', None, [['NULL']]),
            ('SELECT CASE WHEN id = 1 THEN 0 ELSE 1 END || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT CASE WHEN id = 1 THEN 0 ELSE 1 END || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['0']]),
            ('SELECT (SELECT 0) || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT (SELECT 0) || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['0']]),
            ('SELECT id - 1 || 1 FROM m_one', None, [['1']]),
            ('SELECT id - 1 || ABS(1) FROM m_one', None, [['1']]),
            ('SELECT id - 1 || (1) FROM m_one', None, [['1']]),
            ('SELECT id - 1 || CAST(1 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT id - 1 || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT id - 1 || (SELECT 1) FROM m_one', None, [['1']]),
            ('SELECT id - 1 || COALESCE(NULL, 1) FROM m_one', None, [['1']]),
            ('SELECT id - 1 || IFNULL(0, 1) FROM m_one', None, [['0']]),
            ('SELECT id - 1 || MOD(5, 2) FROM m_one', None, [['1']]),
            ("SELECT id - 1 || '1' FROM m_one", None, [['1']]),
            ("SELECT id - 1 || 'true' FROM m_one", None, [['1']]),
            ('SELECT id - 1 || id FROM m_one', None, [['1']]),
            ('SELECT id - 1 || 1 + 0 FROM m_one', None, [['1']]),
            ('SELECT id - 1 || NOT 0 FROM m_one', None, [['1']]),
            ('SELECT id - 1 || id = 1 FROM m_one', None, [['1']]),
            ('SELECT id - 1 || 0 FROM m_one', None, [['0']]),
            ('SELECT id - 1 || ABS(0) FROM m_one', None, [['0']]),
            ('SELECT id - 1 || (0) FROM m_one', None, [['0']]),
            ('SELECT id - 1 || CAST(0 AS BIGINT) FROM m_one', None, [['0']]),
            ('SELECT id - 1 || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['0']]),
            ('SELECT id - 1 || (SELECT 0) FROM m_one', None, [['0']]),
            ('SELECT id - 1 || id - 1 FROM m_one', None, [['0']]),
            ('SELECT id - 1 || 0 * 1 FROM m_one', None, [['0']]),
            ("SELECT id - 1 || '0' FROM m_one", None, [['0']]),
            ("SELECT id - 1 || 'false' FROM m_one", None, [['0']]),
            ('SELECT id - 1 || NOT 1 FROM m_one', None, [['0']]),
            ('SELECT id - 1 || id = 2 FROM m_one', None, [['0']]),
            ('SELECT id - 1 || NULL FROM m_one', None, [['NULL']]),
            ('SELECT id - 1 || ABS(NULL) FROM m_one', None, [['NULL']]),
            ('SELECT id - 1 || (NULL) FROM m_one', None, [['NULL']]),
            ('SELECT id - 1 || CAST(NULL AS BIGINT) FROM m_one', None, [['NULL']]),
            ('SELECT id - 1 || (SELECT NULL) FROM m_one', None, [['NULL']]),
            ("SELECT id - 1 || 'abc' FROM m_one", None, [['NULL']]),
            ("SELECT id - 1 || '' FROM m_one", None, [['NULL']]),
            ('SELECT id - 1 || id = NULL FROM m_one', None, [['NULL']]),
            ('SELECT 0 * 1 || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT 0 * 1 || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['0']]),
            ("SELECT '0' || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one", None, [['1']]),
            ("SELECT '0' || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one", None, [['0']]),
            ("SELECT 'false' || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one", None, [['1']]),
            ("SELECT 'false' || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one", None, [['0']]),
            ('SELECT NOT 1 || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT NOT 1 || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['0']]),
            ('SELECT id = 2 || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT id = 2 || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['0']]),
            ('SELECT NULL || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT NULL || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['NULL']]),
            ('SELECT ABS(NULL) || 1 FROM m_one', None, [['1']]),
            ('SELECT ABS(NULL) || ABS(1) FROM m_one', None, [['1']]),
            ('SELECT ABS(NULL) || (1) FROM m_one', None, [['1']]),
            ('SELECT ABS(NULL) || CAST(1 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT ABS(NULL) || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT ABS(NULL) || (SELECT 1) FROM m_one', None, [['1']]),
            ('SELECT ABS(NULL) || COALESCE(NULL, 1) FROM m_one', None, [['1']]),
            ('SELECT ABS(NULL) || IFNULL(0, 1) FROM m_one', None, [['NULL']]),
            ('SELECT ABS(NULL) || MOD(5, 2) FROM m_one', None, [['1']]),
            ("SELECT ABS(NULL) || '1' FROM m_one", None, [['1']]),
            ("SELECT ABS(NULL) || 'true' FROM m_one", None, [['1']]),
            ('SELECT ABS(NULL) || id FROM m_one', None, [['1']]),
            ('SELECT ABS(NULL) || 1 + 0 FROM m_one', None, [['1']]),
            ('SELECT ABS(NULL) || NOT 0 FROM m_one', None, [['1']]),
            ('SELECT ABS(NULL) || id = 1 FROM m_one', None, [['1']]),
            ('SELECT ABS(NULL) || 0 FROM m_one', None, [['NULL']]),
            ('SELECT ABS(NULL) || ABS(0) FROM m_one', None, [['NULL']]),
            ('SELECT ABS(NULL) || (0) FROM m_one', None, [['NULL']]),
            ('SELECT ABS(NULL) || CAST(0 AS BIGINT) FROM m_one', None, [['NULL']]),
            ('SELECT ABS(NULL) || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['NULL']]),
            ('SELECT ABS(NULL) || (SELECT 0) FROM m_one', None, [['NULL']]),
            ('SELECT ABS(NULL) || id - 1 FROM m_one', None, [['NULL']]),
            ('SELECT ABS(NULL) || 0 * 1 FROM m_one', None, [['NULL']]),
            ("SELECT ABS(NULL) || '0' FROM m_one", None, [['NULL']]),
            ("SELECT ABS(NULL) || 'false' FROM m_one", None, [['NULL']]),
            ('SELECT ABS(NULL) || NOT 1 FROM m_one', None, [['NULL']]),
            ('SELECT ABS(NULL) || id = 2 FROM m_one', None, [['NULL']]),
            ('SELECT ABS(NULL) || NULL FROM m_one', None, [['NULL']]),
            ('SELECT ABS(NULL) || ABS(NULL) FROM m_one', None, [['NULL']]),
            ('SELECT ABS(NULL) || (NULL) FROM m_one', None, [['NULL']]),
            ('SELECT ABS(NULL) || CAST(NULL AS BIGINT) FROM m_one', None, [['NULL']]),
            ('SELECT ABS(NULL) || (SELECT NULL) FROM m_one', None, [['NULL']]),
            ("SELECT ABS(NULL) || 'abc' FROM m_one", None, [['NULL']]),
            ("SELECT ABS(NULL) || '' FROM m_one", None, [['NULL']]),
            ('SELECT ABS(NULL) || id = NULL FROM m_one', None, [['NULL']]),
            ('SELECT (NULL) || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT (NULL) || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['NULL']]),
            ('SELECT CAST(NULL AS BIGINT) || 1 FROM m_one', None, [['1']]),
            ('SELECT CAST(NULL AS BIGINT) || ABS(1) FROM m_one', None, [['1']]),
            ('SELECT CAST(NULL AS BIGINT) || (1) FROM m_one', None, [['1']]),
            ('SELECT CAST(NULL AS BIGINT) || CAST(1 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT CAST(NULL AS BIGINT) || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT CAST(NULL AS BIGINT) || (SELECT 1) FROM m_one', None, [['1']]),
            ('SELECT CAST(NULL AS BIGINT) || COALESCE(NULL, 1) FROM m_one', None, [['1']]),
            ('SELECT CAST(NULL AS BIGINT) || IFNULL(0, 1) FROM m_one', None, [['NULL']]),
            ('SELECT CAST(NULL AS BIGINT) || MOD(5, 2) FROM m_one', None, [['1']]),
            ("SELECT CAST(NULL AS BIGINT) || '1' FROM m_one", None, [['1']]),
            ("SELECT CAST(NULL AS BIGINT) || 'true' FROM m_one", None, [['1']]),
            ('SELECT CAST(NULL AS BIGINT) || id FROM m_one', None, [['1']]),
            ('SELECT CAST(NULL AS BIGINT) || 1 + 0 FROM m_one', None, [['1']]),
            ('SELECT CAST(NULL AS BIGINT) || NOT 0 FROM m_one', None, [['1']]),
            ('SELECT CAST(NULL AS BIGINT) || id = 1 FROM m_one', None, [['1']]),
            ('SELECT CAST(NULL AS BIGINT) || 0 FROM m_one', None, [['NULL']]),
            ('SELECT CAST(NULL AS BIGINT) || ABS(0) FROM m_one', None, [['NULL']]),
            ('SELECT CAST(NULL AS BIGINT) || (0) FROM m_one', None, [['NULL']]),
            ('SELECT CAST(NULL AS BIGINT) || CAST(0 AS BIGINT) FROM m_one', None, [['NULL']]),
            ('SELECT CAST(NULL AS BIGINT) || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['NULL']]),
            ('SELECT CAST(NULL AS BIGINT) || (SELECT 0) FROM m_one', None, [['NULL']]),
            ('SELECT CAST(NULL AS BIGINT) || id - 1 FROM m_one', None, [['NULL']]),
            ('SELECT CAST(NULL AS BIGINT) || 0 * 1 FROM m_one', None, [['NULL']]),
            ("SELECT CAST(NULL AS BIGINT) || '0' FROM m_one", None, [['NULL']]),
            ("SELECT CAST(NULL AS BIGINT) || 'false' FROM m_one", None, [['NULL']]),
            ('SELECT CAST(NULL AS BIGINT) || NOT 1 FROM m_one', None, [['NULL']]),
            ('SELECT CAST(NULL AS BIGINT) || id = 2 FROM m_one', None, [['NULL']]),
            ('SELECT CAST(NULL AS BIGINT) || NULL FROM m_one', None, [['NULL']]),
            ('SELECT CAST(NULL AS BIGINT) || ABS(NULL) FROM m_one', None, [['NULL']]),
            ('SELECT CAST(NULL AS BIGINT) || (NULL) FROM m_one', None, [['NULL']]),
            ('SELECT CAST(NULL AS BIGINT) || CAST(NULL AS BIGINT) FROM m_one', None, [['NULL']]),
            ('SELECT CAST(NULL AS BIGINT) || (SELECT NULL) FROM m_one', None, [['NULL']]),
            ("SELECT CAST(NULL AS BIGINT) || 'abc' FROM m_one", None, [['NULL']]),
            ("SELECT CAST(NULL AS BIGINT) || '' FROM m_one", None, [['NULL']]),
            ('SELECT CAST(NULL AS BIGINT) || id = NULL FROM m_one', None, [['NULL']]),
            ('SELECT (SELECT NULL) || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT (SELECT NULL) || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['NULL']]),
            ("SELECT 'abc' || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one", None, [['1']]),
            ("SELECT 'abc' || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one", None, [['NULL']]),
            ("SELECT '' || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one", None, [['1']]),
            ("SELECT '' || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one", None, [['NULL']]),
            ('SELECT id = NULL || CASE WHEN id = 1 THEN 1 ELSE 0 END FROM m_one', None, [['1']]),
            ('SELECT id = NULL || CASE WHEN id = 1 THEN 0 ELSE 1 END FROM m_one', None, [['NULL']]),
            ('SELECT COUNT(*) || COUNT(*) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) || MAX(id) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) || MIN(id) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) || SUM(id) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) || COUNT(*) - 0 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) || ABS(COUNT(*)) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) || COUNT(*) % 2 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) || COUNT(*) / 2 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) || COUNT(*) - 1 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) || SUM(id - 1) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) || MAX(id - 1) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) || MIN(id) - 1 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) || COUNT(*) DIV 2 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) || COUNT(*) % 3 - 1 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) || MAX(id - 1) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) || MIN(NULL) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) || SUM(id - 1) FROM m_one', None, [['1']]),
            ('SELECT MAX(id) || COUNT(*) FROM m_one', None, [['1']]),
            ('SELECT MAX(id) || MAX(id) FROM m_one', None, [['1']]),
            ('SELECT MAX(id) || MIN(id) FROM m_one', None, [['1']]),
            ('SELECT MAX(id) || SUM(id) FROM m_one', None, [['1']]),
            ('SELECT MAX(id) || COUNT(*) - 0 FROM m_one', None, [['1']]),
            ('SELECT MAX(id) || ABS(COUNT(*)) FROM m_one', None, [['1']]),
            ('SELECT MAX(id) || COUNT(*) % 2 FROM m_one', None, [['1']]),
            ('SELECT MAX(id) || COUNT(*) / 2 FROM m_one', None, [['1']]),
            ('SELECT MAX(id) || COUNT(*) - 1 FROM m_one', None, [['1']]),
            ('SELECT MAX(id) || SUM(id - 1) FROM m_one', None, [['1']]),
            ('SELECT MAX(id) || MAX(id - 1) FROM m_one', None, [['1']]),
            ('SELECT MAX(id) || MIN(id) - 1 FROM m_one', None, [['1']]),
            ('SELECT MAX(id) || COUNT(*) DIV 2 FROM m_one', None, [['1']]),
            ('SELECT MAX(id) || COUNT(*) % 3 - 1 FROM m_one', None, [['1']]),
            ('SELECT MAX(id) || MAX(id - 1) FROM m_one', None, [['1']]),
            ('SELECT MAX(id) || MIN(NULL) FROM m_one', None, [['1']]),
            ('SELECT MAX(id) || SUM(id - 1) FROM m_one', None, [['1']]),
            ('SELECT MIN(id) || COUNT(*) FROM m_one', None, [['1']]),
            ('SELECT MIN(id) || MAX(id) FROM m_one', None, [['1']]),
            ('SELECT MIN(id) || MIN(id) FROM m_one', None, [['1']]),
            ('SELECT MIN(id) || SUM(id) FROM m_one', None, [['1']]),
            ('SELECT MIN(id) || COUNT(*) - 0 FROM m_one', None, [['1']]),
            ('SELECT MIN(id) || ABS(COUNT(*)) FROM m_one', None, [['1']]),
            ('SELECT MIN(id) || COUNT(*) % 2 FROM m_one', None, [['1']]),
            ('SELECT MIN(id) || COUNT(*) / 2 FROM m_one', None, [['1']]),
            ('SELECT MIN(id) || COUNT(*) - 1 FROM m_one', None, [['1']]),
            ('SELECT MIN(id) || SUM(id - 1) FROM m_one', None, [['1']]),
            ('SELECT MIN(id) || MAX(id - 1) FROM m_one', None, [['1']]),
            ('SELECT MIN(id) || MIN(id) - 1 FROM m_one', None, [['1']]),
            ('SELECT MIN(id) || COUNT(*) DIV 2 FROM m_one', None, [['1']]),
            ('SELECT MIN(id) || COUNT(*) % 3 - 1 FROM m_one', None, [['1']]),
            ('SELECT MIN(id) || MAX(id - 1) FROM m_one', None, [['1']]),
            ('SELECT MIN(id) || MIN(NULL) FROM m_one', None, [['1']]),
            ('SELECT MIN(id) || SUM(id - 1) FROM m_one', None, [['1']]),
            ('SELECT SUM(id) || COUNT(*) FROM m_one', None, [['1']]),
            ('SELECT SUM(id) || MAX(id) FROM m_one', None, [['1']]),
            ('SELECT SUM(id) || MIN(id) FROM m_one', None, [['1']]),
            ('SELECT SUM(id) || SUM(id) FROM m_one', None, [['1']]),
            ('SELECT SUM(id) || COUNT(*) - 0 FROM m_one', None, [['1']]),
            ('SELECT SUM(id) || ABS(COUNT(*)) FROM m_one', None, [['1']]),
            ('SELECT SUM(id) || COUNT(*) % 2 FROM m_one', None, [['1']]),
            ('SELECT SUM(id) || COUNT(*) / 2 FROM m_one', None, [['1']]),
            ('SELECT SUM(id) || COUNT(*) - 1 FROM m_one', None, [['1']]),
            ('SELECT SUM(id) || SUM(id - 1) FROM m_one', None, [['1']]),
            ('SELECT SUM(id) || MAX(id - 1) FROM m_one', None, [['1']]),
            ('SELECT SUM(id) || MIN(id) - 1 FROM m_one', None, [['1']]),
            ('SELECT SUM(id) || COUNT(*) DIV 2 FROM m_one', None, [['1']]),
            ('SELECT SUM(id) || COUNT(*) % 3 - 1 FROM m_one', None, [['1']]),
            ('SELECT SUM(id) || MAX(id - 1) FROM m_one', None, [['1']]),
            ('SELECT SUM(id) || MIN(NULL) FROM m_one', None, [['1']]),
            ('SELECT SUM(id) || SUM(id - 1) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) - 0 || COUNT(*) DIV 2 FROM m_one', None, [['1']]),
            ('SELECT ABS(COUNT(*)) || COUNT(*) FROM m_one', None, [['1']]),
            ('SELECT ABS(COUNT(*)) || MAX(id) FROM m_one', None, [['1']]),
            ('SELECT ABS(COUNT(*)) || MIN(id) FROM m_one', None, [['1']]),
            ('SELECT ABS(COUNT(*)) || SUM(id) FROM m_one', None, [['1']]),
            ('SELECT ABS(COUNT(*)) || COUNT(*) - 0 FROM m_one', None, [['1']]),
            ('SELECT ABS(COUNT(*)) || ABS(COUNT(*)) FROM m_one', None, [['1']]),
            ('SELECT ABS(COUNT(*)) || COUNT(*) % 2 FROM m_one', None, [['1']]),
            ('SELECT ABS(COUNT(*)) || COUNT(*) / 2 FROM m_one', None, [['1']]),
            ('SELECT ABS(COUNT(*)) || COUNT(*) - 1 FROM m_one', None, [['1']]),
            ('SELECT ABS(COUNT(*)) || SUM(id - 1) FROM m_one', None, [['1']]),
            ('SELECT ABS(COUNT(*)) || MAX(id - 1) FROM m_one', None, [['1']]),
            ('SELECT ABS(COUNT(*)) || MIN(id) - 1 FROM m_one', None, [['1']]),
            ('SELECT ABS(COUNT(*)) || COUNT(*) DIV 2 FROM m_one', None, [['1']]),
            ('SELECT ABS(COUNT(*)) || COUNT(*) % 3 - 1 FROM m_one', None, [['1']]),
            ('SELECT ABS(COUNT(*)) || MAX(id - 1) FROM m_one', None, [['1']]),
            ('SELECT ABS(COUNT(*)) || MIN(NULL) FROM m_one', None, [['1']]),
            ('SELECT ABS(COUNT(*)) || SUM(id - 1) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) % 2 || COUNT(*) DIV 2 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) / 2 || COUNT(*) / 2 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) / 2 || COUNT(*) - 1 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) / 2 || SUM(id - 1) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) / 2 || MAX(id - 1) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) / 2 || MIN(id) - 1 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) / 2 || COUNT(*) DIV 2 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) / 2 || COUNT(*) % 3 - 1 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) / 2 || MAX(id - 1) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) / 2 || MIN(NULL) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) / 2 || SUM(id - 1) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) - 1 || COUNT(*) / 2 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) - 1 || COUNT(*) DIV 2 FROM m_one', None, [['0']]),
            ('SELECT SUM(id - 1) || COUNT(*) FROM m_one', None, [['1']]),
            ('SELECT SUM(id - 1) || MAX(id) FROM m_one', None, [['1']]),
            ('SELECT SUM(id - 1) || MIN(id) FROM m_one', None, [['1']]),
            ('SELECT SUM(id - 1) || SUM(id) FROM m_one', None, [['1']]),
            ('SELECT SUM(id - 1) || COUNT(*) - 0 FROM m_one', None, [['1']]),
            ('SELECT SUM(id - 1) || ABS(COUNT(*)) FROM m_one', None, [['1']]),
            ('SELECT SUM(id - 1) || COUNT(*) % 2 FROM m_one', None, [['1']]),
            ('SELECT SUM(id - 1) || COUNT(*) / 2 FROM m_one', None, [['1']]),
            ('SELECT SUM(id - 1) || COUNT(*) - 1 FROM m_one', None, [['0']]),
            ('SELECT SUM(id - 1) || SUM(id - 1) FROM m_one', None, [['0']]),
            ('SELECT SUM(id - 1) || MAX(id - 1) FROM m_one', None, [['0']]),
            ('SELECT SUM(id - 1) || MIN(id) - 1 FROM m_one', None, [['0']]),
            ('SELECT SUM(id - 1) || COUNT(*) DIV 2 FROM m_one', None, [['0']]),
            ('SELECT SUM(id - 1) || COUNT(*) % 3 - 1 FROM m_one', None, [['0']]),
            ('SELECT SUM(id - 1) || MAX(id - 1) FROM m_one', None, [['0']]),
            ('SELECT SUM(id - 1) || MIN(NULL) FROM m_one', None, [['NULL']]),
            ('SELECT SUM(id - 1) || SUM(id - 1) FROM m_one', None, [['0']]),
            ('SELECT MAX(id - 1) || COUNT(*) FROM m_one', None, [['1']]),
            ('SELECT MAX(id - 1) || MAX(id) FROM m_one', None, [['1']]),
            ('SELECT MAX(id - 1) || MIN(id) FROM m_one', None, [['1']]),
            ('SELECT MAX(id - 1) || SUM(id) FROM m_one', None, [['1']]),
            ('SELECT MAX(id - 1) || COUNT(*) - 0 FROM m_one', None, [['1']]),
            ('SELECT MAX(id - 1) || ABS(COUNT(*)) FROM m_one', None, [['1']]),
            ('SELECT MAX(id - 1) || COUNT(*) % 2 FROM m_one', None, [['1']]),
            ('SELECT MAX(id - 1) || COUNT(*) / 2 FROM m_one', None, [['1']]),
            ('SELECT MAX(id - 1) || COUNT(*) - 1 FROM m_one', None, [['0']]),
            ('SELECT MAX(id - 1) || SUM(id - 1) FROM m_one', None, [['0']]),
            ('SELECT MAX(id - 1) || MAX(id - 1) FROM m_one', None, [['0']]),
            ('SELECT MAX(id - 1) || MIN(id) - 1 FROM m_one', None, [['0']]),
            ('SELECT MAX(id - 1) || COUNT(*) DIV 2 FROM m_one', None, [['0']]),
            ('SELECT MAX(id - 1) || COUNT(*) % 3 - 1 FROM m_one', None, [['0']]),
            ('SELECT MAX(id - 1) || MAX(id - 1) FROM m_one', None, [['0']]),
            ('SELECT MAX(id - 1) || MIN(NULL) FROM m_one', None, [['NULL']]),
            ('SELECT MAX(id - 1) || SUM(id - 1) FROM m_one', None, [['0']]),
            ('SELECT MIN(id) - 1 || COUNT(*) / 2 FROM m_one', None, [['1']]),
            ('SELECT MIN(id) - 1 || COUNT(*) DIV 2 FROM m_one', None, [['0']]),
            ('SELECT COUNT(*) DIV 2 || COUNT(*) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) DIV 2 || MAX(id) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) DIV 2 || MIN(id) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) DIV 2 || SUM(id) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) DIV 2 || COUNT(*) - 0 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) DIV 2 || ABS(COUNT(*)) FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) DIV 2 || COUNT(*) % 2 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) DIV 2 || COUNT(*) / 2 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) DIV 2 || COUNT(*) - 1 FROM m_one', None, [['0']]),
            ('SELECT COUNT(*) DIV 2 || SUM(id - 1) FROM m_one', None, [['0']]),
            ('SELECT COUNT(*) DIV 2 || MAX(id - 1) FROM m_one', None, [['0']]),
            ('SELECT COUNT(*) DIV 2 || MIN(id) - 1 FROM m_one', None, [['0']]),
            ('SELECT COUNT(*) DIV 2 || COUNT(*) DIV 2 FROM m_one', None, [['0']]),
            ('SELECT COUNT(*) DIV 2 || COUNT(*) % 3 - 1 FROM m_one', None, [['0']]),
            ('SELECT COUNT(*) DIV 2 || MAX(id - 1) FROM m_one', None, [['0']]),
            ('SELECT COUNT(*) DIV 2 || MIN(NULL) FROM m_one', None, [['NULL']]),
            ('SELECT COUNT(*) DIV 2 || SUM(id - 1) FROM m_one', None, [['0']]),
            ('SELECT COUNT(*) % 3 - 1 || COUNT(*) / 2 FROM m_one', None, [['1']]),
            ('SELECT COUNT(*) % 3 - 1 || COUNT(*) DIV 2 FROM m_one', None, [['0']]),
            ('SELECT MAX(id - 1) || COUNT(*) FROM m_one', None, [['1']]),
            ('SELECT MAX(id - 1) || MAX(id) FROM m_one', None, [['1']]),
            ('SELECT MAX(id - 1) || MIN(id) FROM m_one', None, [['1']]),
            ('SELECT MAX(id - 1) || SUM(id) FROM m_one', None, [['1']]),
            ('SELECT MAX(id - 1) || COUNT(*) - 0 FROM m_one', None, [['1']]),
            ('SELECT MAX(id - 1) || ABS(COUNT(*)) FROM m_one', None, [['1']]),
            ('SELECT MAX(id - 1) || COUNT(*) % 2 FROM m_one', None, [['1']]),
            ('SELECT MAX(id - 1) || COUNT(*) / 2 FROM m_one', None, [['1']]),
            ('SELECT MAX(id - 1) || COUNT(*) - 1 FROM m_one', None, [['0']]),
            ('SELECT MAX(id - 1) || SUM(id - 1) FROM m_one', None, [['0']]),
            ('SELECT MAX(id - 1) || MAX(id - 1) FROM m_one', None, [['0']]),
            ('SELECT MAX(id - 1) || MIN(id) - 1 FROM m_one', None, [['0']]),
            ('SELECT MAX(id - 1) || COUNT(*) DIV 2 FROM m_one', None, [['0']]),
            ('SELECT MAX(id - 1) || COUNT(*) % 3 - 1 FROM m_one', None, [['0']]),
            ('SELECT MAX(id - 1) || MAX(id - 1) FROM m_one', None, [['0']]),
            ('SELECT MAX(id - 1) || MIN(NULL) FROM m_one', None, [['NULL']]),
            ('SELECT MAX(id - 1) || SUM(id - 1) FROM m_one', None, [['0']]),
            ('SELECT MIN(NULL) || COUNT(*) FROM m_one', None, [['1']]),
            ('SELECT MIN(NULL) || MAX(id) FROM m_one', None, [['1']]),
            ('SELECT MIN(NULL) || MIN(id) FROM m_one', None, [['1']]),
            ('SELECT MIN(NULL) || SUM(id) FROM m_one', None, [['1']]),
            ('SELECT MIN(NULL) || COUNT(*) - 0 FROM m_one', None, [['1']]),
            ('SELECT MIN(NULL) || ABS(COUNT(*)) FROM m_one', None, [['1']]),
            ('SELECT MIN(NULL) || COUNT(*) % 2 FROM m_one', None, [['1']]),
            ('SELECT MIN(NULL) || COUNT(*) / 2 FROM m_one', None, [['1']]),
            ('SELECT MIN(NULL) || COUNT(*) - 1 FROM m_one', None, [['NULL']]),
            ('SELECT MIN(NULL) || SUM(id - 1) FROM m_one', None, [['NULL']]),
            ('SELECT MIN(NULL) || MAX(id - 1) FROM m_one', None, [['NULL']]),
            ('SELECT MIN(NULL) || MIN(id) - 1 FROM m_one', None, [['NULL']]),
            ('SELECT MIN(NULL) || COUNT(*) DIV 2 FROM m_one', None, [['NULL']]),
            ('SELECT MIN(NULL) || COUNT(*) % 3 - 1 FROM m_one', None, [['NULL']]),
            ('SELECT MIN(NULL) || MAX(id - 1) FROM m_one', None, [['NULL']]),
            ('SELECT MIN(NULL) || MIN(NULL) FROM m_one', None, [['NULL']]),
            ('SELECT MIN(NULL) || SUM(id - 1) FROM m_one', None, [['NULL']]),
            ('SELECT SUM(id - 1) || COUNT(*) FROM m_one', None, [['1']]),
            ('SELECT SUM(id - 1) || MAX(id) FROM m_one', None, [['1']]),
            ('SELECT SUM(id - 1) || MIN(id) FROM m_one', None, [['1']]),
            ('SELECT SUM(id - 1) || SUM(id) FROM m_one', None, [['1']]),
            ('SELECT SUM(id - 1) || COUNT(*) - 0 FROM m_one', None, [['1']]),
            ('SELECT SUM(id - 1) || ABS(COUNT(*)) FROM m_one', None, [['1']]),
            ('SELECT SUM(id - 1) || COUNT(*) % 2 FROM m_one', None, [['1']]),
            ('SELECT SUM(id - 1) || COUNT(*) / 2 FROM m_one', None, [['1']]),
            ('SELECT SUM(id - 1) || COUNT(*) - 1 FROM m_one', None, [['0']]),
            ('SELECT SUM(id - 1) || SUM(id - 1) FROM m_one', None, [['0']]),
            ('SELECT SUM(id - 1) || MAX(id - 1) FROM m_one', None, [['0']]),
            ('SELECT SUM(id - 1) || MIN(id) - 1 FROM m_one', None, [['0']]),
            ('SELECT SUM(id - 1) || COUNT(*) DIV 2 FROM m_one', None, [['0']]),
            ('SELECT SUM(id - 1) || COUNT(*) % 3 - 1 FROM m_one', None, [['0']]),
            ('SELECT SUM(id - 1) || MAX(id - 1) FROM m_one', None, [['0']]),
            ('SELECT SUM(id - 1) || MIN(NULL) FROM m_one', None, [['NULL']]),
            ('SELECT SUM(id - 1) || SUM(id - 1) FROM m_one', None, [['0']]),
            ("SELECT vc || 0, vc || 'true', 'true' || vc, vc || vc, LOWER(vc) || 0, 0 || LOWER(vc), UPPER(vc) || 0, CONCAT(vc, '') || 0, LENGTH(vc) || 0, LENGTH(vc) || ABS(0), ABS(vc) || 0, 0 || ABS(vc), (vc = 'true') || 0, 0 || (vc = 'true') FROM m_s ORDER BY id", None, [['NULL', '1', '1', 'NULL', 'NULL', 'NULL', 'NULL', 'NULL', '1', '1', 'NULL', 'NULL', '0', '0'], ['NULL', '1', '1', 'NULL', 'NULL', 'NULL', 'NULL', 'NULL', '1', '1', 'NULL', 'NULL', '0', '0'], ['1', '1', '1', '1', '1', '1', '1', '1', '1', '1', 'NULL', 'NULL', '1', '1']]),
            ('SELECT COUNT(*) || 0, COUNT(*) || 1, MAX(id) || 0, (COUNT(*) || 0) || 0, COUNT(*) || 0 || 0, ABS(1) || 0 || 0, 1 || ABS(0) || 0, NOT ABS(0) || 1, (ABS(1) || 0) || 0, NOT (ABS(0) || 0), NOT ABS(0) FROM m_one', None, [['1', '1', '1', '1', '1', '1', '1', '1', '1', '1', '1']]),
            ('SELECT id FROM m_s WHERE ABS(1) || 0 ORDER BY id', None, [['1'], ['2'], ['3']]),
            ('SELECT id FROM m_s WHERE LENGTH(vc) || id = 2 ORDER BY id', None, [['1'], ['2'], ['3']]),
            ('SELECT id FROM m_s WHERE ABS(0) || id = 1 ORDER BY id', None, [['1']]),
            ('SELECT id FROM m_s WHERE LOWER(vc) || 0 ORDER BY id', None, [['3']]),
            ("SELECT id, CASE WHEN ABS(1) || 0 THEN 'y' ELSE 'n' END AS r FROM m_s ORDER BY id", None, [['1', 'y'], ['2', 'y'], ['3', 'y']]),
            ("SELECT id, CASE WHEN LOWER(vc) || 0 THEN 'y' ELSE 'n' END AS r FROM m_s ORDER BY id", None, [['1', 'n'], ['2', 'n'], ['3', 'y']]),
            ('SELECT IF(1 = 1, 1, 0) || 0, IF(0, 1, 0) || 0, IF(1, 1, 0) || ABS(0), (SELECT 1) || 0, (SELECT NULL) || 1 FROM m_one', None, [['1', '0', '1', '1', '1']]),
            ('SELECT id FROM m_s WHERE ABS(0) || ABS(1) || ABS(0) ORDER BY id', None, [['1'], ['2'], ['3']]),
            ('SELECT COUNT(*) FROM m_s WHERE ABS(1) || 0', None, [['3']]),
            ('SELECT 1 || 1 FROM m_one', None, [['1']]),
            ('SELECT 1 || ABS(1) FROM m_one', None, [['1']]),
            ('SELECT 1 || (1) FROM m_one', None, [['1']]),
            ('SELECT 1 || CAST(1 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT 1 || (SELECT 1) FROM m_one', None, [['1']]),
            ('SELECT 1 || COALESCE(NULL, 1) FROM m_one', None, [['1']]),
            ('SELECT 1 || IFNULL(0, 1) FROM m_one', None, [['1']]),
            ('SELECT 1 || MOD(5, 2) FROM m_one', None, [['1']]),
            ("SELECT 1 || '1' FROM m_one", None, [['1']]),
            ("SELECT 1 || 'true' FROM m_one", None, [['1']]),
            ('SELECT 1 || id FROM m_one', None, [['1']]),
            ('SELECT 1 || 1 + 0 FROM m_one', None, [['1']]),
            ('SELECT 1 || NOT 0 FROM m_one', None, [['1']]),
            ('SELECT 1 || id = 1 FROM m_one', None, [['1']]),
            ('SELECT 1 || 0 FROM m_one', None, [['1']]),
            ('SELECT 1 || ABS(0) FROM m_one', None, [['1']]),
            ('SELECT 1 || (0) FROM m_one', None, [['1']]),
            ('SELECT 1 || CAST(0 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT 1 || (SELECT 0) FROM m_one', None, [['1']]),
            ('SELECT 1 || id - 1 FROM m_one', None, [['1']]),
            ('SELECT 1 || 0 * 1 FROM m_one', None, [['1']]),
            ("SELECT 1 || '0' FROM m_one", None, [['1']]),
            ("SELECT 1 || 'false' FROM m_one", None, [['1']]),
            ('SELECT 1 || NOT 1 FROM m_one', None, [['1']]),
            ('SELECT 1 || id = 2 FROM m_one', None, [['1']]),
            ('SELECT 1 || NULL FROM m_one', None, [['1']]),
            ('SELECT 1 || ABS(NULL) FROM m_one', None, [['1']]),
            ('SELECT 1 || (NULL) FROM m_one', None, [['1']]),
            ('SELECT 1 || CAST(NULL AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT 1 || (SELECT NULL) FROM m_one', None, [['1']]),
            ("SELECT 1 || 'abc' FROM m_one", None, [['1']]),
            ("SELECT 1 || '' FROM m_one", None, [['1']]),
            ('SELECT 1 || id = NULL FROM m_one', None, [['1']]),
            ('SELECT (1) || 1 FROM m_one', None, [['1']]),
            ('SELECT (1) || ABS(1) FROM m_one', None, [['1']]),
            ('SELECT (1) || (1) FROM m_one', None, [['1']]),
            ('SELECT (1) || CAST(1 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT (1) || (SELECT 1) FROM m_one', None, [['1']]),
            ('SELECT (1) || COALESCE(NULL, 1) FROM m_one', None, [['1']]),
            ('SELECT (1) || IFNULL(0, 1) FROM m_one', None, [['1']]),
            ('SELECT (1) || MOD(5, 2) FROM m_one', None, [['1']]),
            ("SELECT (1) || '1' FROM m_one", None, [['1']]),
            ("SELECT (1) || 'true' FROM m_one", None, [['1']]),
            ('SELECT (1) || id FROM m_one', None, [['1']]),
            ('SELECT (1) || 1 + 0 FROM m_one', None, [['1']]),
            ('SELECT (1) || NOT 0 FROM m_one', None, [['1']]),
            ('SELECT (1) || id = 1 FROM m_one', None, [['1']]),
            ('SELECT (1) || 0 FROM m_one', None, [['1']]),
            ('SELECT (1) || ABS(0) FROM m_one', None, [['1']]),
            ('SELECT (1) || (0) FROM m_one', None, [['1']]),
            ('SELECT (1) || CAST(0 AS BIGINT) FROM m_one', None, [['1']]),
            ('SELECT (1) || (SELECT 0) FROM m_one', None, [['1']]),
            ('SELECT (1) || id - 1 FROM m_one', None, [['1']]),
            ('SELECT (1) || 0 * 1 FROM m_one', None, [['1']]),
            ("SELECT (1) || '0' FROM m_one", None, [['1']]),
            ("SELECT (1) || 'false' FROM m_one", None, [['1']]),
            ('SELECT (1) || NOT 1 FROM m_one', None, [['1']]),
            ('SELECT (1) || id = 2 FROM m_one', None, [['1']]),
            ('SELECT (1) || NULL FROM m_one', None, [['1']]),
            ('SELECT (1) || ABS(NULL) FROM m_one', None, [['1']]),
        ]
        self._check(cases)

    # ------------------------------------------------

    def test_g6_date_numeric_contexts(self) -> None:
        """DATE/DATETIME 进数值上下文（g6 不一致格全量 + 一致格护栏）"""
        cases = [
            ('SELECT ABS(d) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SIGN(d) FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT MOD(d, 7) FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT ROUND(d) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT FLOOR(d) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT CEIL(d) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT TRUNCATE(d, 1) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SQRT(d) FROM m_dd WHERE id = 1', None, [['4498.90331080809']]),
            ('SELECT POW(d, 2) FROM m_dd WHERE id = 1', None, [['409662902897161']]),
            ('SELECT POW(d, 0.5) FROM m_dd WHERE id = 1', None, [['4498.90331080809']]),
            ('SELECT d DIV 7 FROM m_dd WHERE id = 1', None, [['2891447']]),
            ('SELECT -d FROM m_dd WHERE id = 1', None, [['-20240131']]),
            ('SELECT ABS(ABS(d)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT CAST(ABS(d) AS STRING) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SUBSTRING(CAST(ABS(d) AS STRING), 1, 3) FROM m_dd WHERE id = 1', None, [['202']]),
            ('SELECT 1 + ABS(d) FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT MOD(d, 7) + ABS(d) DIV 7 FROM m_dd WHERE id = 1', None, [['2891449']]),
            ('SELECT SUM(d) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT AVG(d) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SUM(d DIV 7) FROM m_dd WHERE id = 1', None, [['2891447']]),
            ('SELECT -SUM(d) FROM m_dd WHERE id = 1', None, [['-20240131']]),
            ('SELECT ABS(SUM(d)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT ABS(dt) FROM m_dd WHERE id = 1', None, [['20240131102030']]),
            ('SELECT SIGN(dt) FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT MOD(dt, 7) FROM m_dd WHERE id = 1', None, [['0']]),
            ('SELECT ROUND(dt) FROM m_dd WHERE id = 1', None, [['20240131102030']]),
            ('SELECT FLOOR(dt) FROM m_dd WHERE id = 1', None, [['20240131102030']]),
            ('SELECT CEIL(dt) FROM m_dd WHERE id = 1', None, [['20240131102030']]),
            ('SELECT TRUNCATE(dt, 1) FROM m_dd WHERE id = 1', None, [['20240131102030']]),
            ('SELECT SQRT(dt) FROM m_dd WHERE id = 1', None, [['4498903.322147521']]),
            ('SELECT POW(dt, 2) FROM m_dd WHERE id = 1', None, [['4.0966290702736215e+26']]),
            ('SELECT POW(dt, 0.5) FROM m_dd WHERE id = 1', None, [['4498903.322147521']]),
            ('SELECT dt DIV 7 FROM m_dd WHERE id = 1', None, [['2891447300290']]),
            ('SELECT -dt FROM m_dd WHERE id = 1', None, [['-20240131102030']]),
            ('SELECT ROUND(dt / 2, 1) FROM m_dd WHERE id = 1', None, [['10120065551015']]),
            ('SELECT ABS(ABS(dt)) FROM m_dd WHERE id = 1', None, [['20240131102030']]),
            ('SELECT CAST(ABS(dt) AS STRING) FROM m_dd WHERE id = 1', None, [['20240131102030']]),
            ('SELECT SUBSTRING(CAST(ABS(dt) AS STRING), 1, 3) FROM m_dd WHERE id = 1', None, [['202']]),
            ('SELECT 1 + ABS(dt) FROM m_dd WHERE id = 1', None, [['20240131102031']]),
            ('SELECT MOD(dt, 7) + ABS(dt) DIV 7 FROM m_dd WHERE id = 1', None, [['2891447300290']]),
            ('SELECT SUM(dt) FROM m_dd WHERE id = 1', None, [['20240131102030']]),
            ('SELECT AVG(dt) FROM m_dd WHERE id = 1', None, [['20240131102030']]),
            ('SELECT SUM(dt DIV 7) FROM m_dd WHERE id = 1', None, [['2891447300290']]),
            ('SELECT -SUM(dt) FROM m_dd WHERE id = 1', None, [['-20240131102030']]),
            ('SELECT ABS(SUM(dt)) FROM m_dd WHERE id = 1', None, [['20240131102030']]),
            ("SELECT ABS(CAST('2024-01-31' AS DATE)) FROM m_dd WHERE id = 1", None, [['20240131']]),
            ("SELECT SIGN(CAST('2024-01-31' AS DATE)) FROM m_dd WHERE id = 1", None, [['1']]),
            ("SELECT MOD(CAST('2024-01-31' AS DATE), 7) FROM m_dd WHERE id = 1", None, [['2']]),
            ("SELECT ROUND(CAST('2024-01-31' AS DATE)) FROM m_dd WHERE id = 1", None, [['20240131']]),
            ("SELECT FLOOR(CAST('2024-01-31' AS DATE)) FROM m_dd WHERE id = 1", None, [['20240131']]),
            ("SELECT CEIL(CAST('2024-01-31' AS DATE)) FROM m_dd WHERE id = 1", None, [['20240131']]),
            ("SELECT TRUNCATE(CAST('2024-01-31' AS DATE), 1) FROM m_dd WHERE id = 1", None, [['20240131']]),
            ("SELECT SQRT(CAST('2024-01-31' AS DATE)) FROM m_dd WHERE id = 1", None, [['4498.90331080809']]),
            ("SELECT POW(CAST('2024-01-31' AS DATE), 2) FROM m_dd WHERE id = 1", None, [['409662902897161']]),
            ("SELECT POW(CAST('2024-01-31' AS DATE), 0.5) FROM m_dd WHERE id = 1", None, [['4498.90331080809']]),
            ("SELECT CAST('2024-01-31' AS DATE) DIV 7 FROM m_dd WHERE id = 1", None, [['2891447']]),
            ("SELECT CAST('2024-01-31' AS DATE) % 7 FROM m_dd WHERE id = 1", None, [['2']]),
            ("SELECT -CAST('2024-01-31' AS DATE) FROM m_dd WHERE id = 1", None, [['-20240131']]),
            ("SELECT CAST('2024-01-31' AS DATE) + 1 FROM m_dd WHERE id = 1", None, [['20240132']]),
            ("SELECT CAST('2024-01-31' AS DATE) - 1 FROM m_dd WHERE id = 1", None, [['20240130']]),
            ("SELECT CAST('2024-01-31' AS DATE) * 2 FROM m_dd WHERE id = 1", None, [['40480262']]),
            ("SELECT CAST('2024-01-31' AS DATE) / 2 FROM m_dd WHERE id = 1", None, [['10120065.5']]),
            ("SELECT ABS(CAST('2024-01-31' AS DATE) + 1) FROM m_dd WHERE id = 1", None, [['20240132']]),
            ("SELECT ROUND(CAST('2024-01-31' AS DATE) / 2, 1) FROM m_dd WHERE id = 1", None, [['10120065.5']]),
            ("SELECT (CAST('2024-01-31' AS DATE) % 7) * 2 FROM m_dd WHERE id = 1", None, [['4']]),
            ("SELECT CAST('2024-01-31' AS DATE) = 20240131 FROM m_dd WHERE id = 1", None, [['1']]),
            ("SELECT ABS(ABS(CAST('2024-01-31' AS DATE))) FROM m_dd WHERE id = 1", None, [['20240131']]),
            ("SELECT CAST(ABS(CAST('2024-01-31' AS DATE)) AS STRING) FROM m_dd WHERE id = 1", None, [['20240131']]),
            ("SELECT SUBSTRING(CAST(ABS(CAST('2024-01-31' AS DATE)) AS STRING), 1, 3) FROM m_dd WHERE id = 1", None, [['202']]),
            ("SELECT 1 + ABS(CAST('2024-01-31' AS DATE)) FROM m_dd WHERE id = 1", None, [['20240132']]),
            ("SELECT MOD(CAST('2024-01-31' AS DATE), 7) + ABS(CAST('2024-01-31' AS DATE)) DIV 7 FROM m_dd WHERE id = 1", None, [['2891449']]),
            ("SELECT SUM(CAST('2024-01-31' AS DATE)) FROM m_dd WHERE id = 1", None, [['20240131']]),
            ("SELECT AVG(CAST('2024-01-31' AS DATE)) FROM m_dd WHERE id = 1", None, [['20240131']]),
            ("SELECT SUM(CAST('2024-01-31' AS DATE) DIV 7) FROM m_dd WHERE id = 1", None, [['2891447']]),
            ("SELECT -SUM(CAST('2024-01-31' AS DATE)) FROM m_dd WHERE id = 1", None, [['-20240131']]),
            ("SELECT ABS(SUM(CAST('2024-01-31' AS DATE))) FROM m_dd WHERE id = 1", None, [['20240131']]),
            ("SELECT ABS(CAST('2024-01-31 10:20:30' AS DATETIME)) FROM m_dd WHERE id = 1", None, [['20240131102030']]),
            ("SELECT SIGN(CAST('2024-01-31 10:20:30' AS DATETIME)) FROM m_dd WHERE id = 1", None, [['1']]),
            ("SELECT MOD(CAST('2024-01-31 10:20:30' AS DATETIME), 7) FROM m_dd WHERE id = 1", None, [['0']]),
            ("SELECT ROUND(CAST('2024-01-31 10:20:30' AS DATETIME)) FROM m_dd WHERE id = 1", None, [['20240131102030']]),
            ("SELECT FLOOR(CAST('2024-01-31 10:20:30' AS DATETIME)) FROM m_dd WHERE id = 1", None, [['20240131102030']]),
            ("SELECT CEIL(CAST('2024-01-31 10:20:30' AS DATETIME)) FROM m_dd WHERE id = 1", None, [['20240131102030']]),
            ("SELECT TRUNCATE(CAST('2024-01-31 10:20:30' AS DATETIME), 1) FROM m_dd WHERE id = 1", None, [['20240131102030']]),
            ("SELECT SQRT(CAST('2024-01-31 10:20:30' AS DATETIME)) FROM m_dd WHERE id = 1", None, [['4498903.322147521']]),
            ("SELECT POW(CAST('2024-01-31 10:20:30' AS DATETIME), 2) FROM m_dd WHERE id = 1", None, [['4.0966290702736215e+26']]),
            ("SELECT POW(CAST('2024-01-31 10:20:30' AS DATETIME), 0.5) FROM m_dd WHERE id = 1", None, [['4498903.322147521']]),
            ("SELECT CAST('2024-01-31 10:20:30' AS DATETIME) DIV 7 FROM m_dd WHERE id = 1", None, [['2891447300290']]),
            ("SELECT CAST('2024-01-31 10:20:30' AS DATETIME) % 7 FROM m_dd WHERE id = 1", None, [['0']]),
            ("SELECT -CAST('2024-01-31 10:20:30' AS DATETIME) FROM m_dd WHERE id = 1", None, [['-20240131102030']]),
            ("SELECT CAST('2024-01-31 10:20:30' AS DATETIME) + 1 FROM m_dd WHERE id = 1", None, [['20240131102031']]),
            ("SELECT CAST('2024-01-31 10:20:30' AS DATETIME) - 1 FROM m_dd WHERE id = 1", None, [['20240131102029']]),
            ("SELECT CAST('2024-01-31 10:20:30' AS DATETIME) * 2 FROM m_dd WHERE id = 1", None, [['40480262204060']]),
            ("SELECT CAST('2024-01-31 10:20:30' AS DATETIME) / 2 FROM m_dd WHERE id = 1", None, [['10120065551015']]),
            ("SELECT ABS(CAST('2024-01-31 10:20:30' AS DATETIME) + 1) FROM m_dd WHERE id = 1", None, [['20240131102031']]),
            ("SELECT ROUND(CAST('2024-01-31 10:20:30' AS DATETIME) / 2, 1) FROM m_dd WHERE id = 1", None, [['10120065551015']]),
            ("SELECT (CAST('2024-01-31 10:20:30' AS DATETIME) % 7) * 2 FROM m_dd WHERE id = 1", None, [['0']]),
            ("SELECT ABS(ABS(CAST('2024-01-31 10:20:30' AS DATETIME))) FROM m_dd WHERE id = 1", None, [['20240131102030']]),
            ("SELECT CAST(ABS(CAST('2024-01-31 10:20:30' AS DATETIME)) AS STRING) FROM m_dd WHERE id = 1", None, [['20240131102030']]),
            ("SELECT SUBSTRING(CAST(ABS(CAST('2024-01-31 10:20:30' AS DATETIME)) AS STRING), 1, 3) FROM m_dd WHERE id = 1", None, [['202']]),
            ("SELECT 1 + ABS(CAST('2024-01-31 10:20:30' AS DATETIME)) FROM m_dd WHERE id = 1", None, [['20240131102031']]),
            ("SELECT MOD(CAST('2024-01-31 10:20:30' AS DATETIME), 7) + ABS(CAST('2024-01-31 10:20:30' AS DATETIME)) DIV 7 FROM m_dd WHERE id = 1", None, [['2891447300290']]),
            ("SELECT SUM(CAST('2024-01-31 10:20:30' AS DATETIME)) FROM m_dd WHERE id = 1", None, [['20240131102030']]),
            ("SELECT AVG(CAST('2024-01-31 10:20:30' AS DATETIME)) FROM m_dd WHERE id = 1", None, [['20240131102030']]),
            ("SELECT SUM(CAST('2024-01-31 10:20:30' AS DATETIME) DIV 7) FROM m_dd WHERE id = 1", None, [['2891447300290']]),
            ("SELECT -SUM(CAST('2024-01-31 10:20:30' AS DATETIME)) FROM m_dd WHERE id = 1", None, [['-20240131102030']]),
            ("SELECT ABS(SUM(CAST('2024-01-31 10:20:30' AS DATETIME))) FROM m_dd WHERE id = 1", None, [['20240131102030']]),
            ('SELECT ABS(DATE_ADD(d, INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT SIGN(DATE_ADD(d, INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT MOD(DATE_ADD(d, INTERVAL 1 DAY), 7) FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT ROUND(DATE_ADD(d, INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT FLOOR(DATE_ADD(d, INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT CEIL(DATE_ADD(d, INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT TRUNCATE(DATE_ADD(d, INTERVAL 1 DAY), 1) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT SQRT(DATE_ADD(d, INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['4498.911090475116']]),
            ('SELECT POW(DATE_ADD(d, INTERVAL 1 DAY), 2) FROM m_dd WHERE id = 1', None, [['409665736520401']]),
            ('SELECT POW(DATE_ADD(d, INTERVAL 1 DAY), 0.5) FROM m_dd WHERE id = 1', None, [['4498.911090475116']]),
            ('SELECT DATE_ADD(d, INTERVAL 1 DAY) DIV 7 FROM m_dd WHERE id = 1', None, [['2891457']]),
            ('SELECT DATE_ADD(d, INTERVAL 1 DAY) % 7 FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT -DATE_ADD(d, INTERVAL 1 DAY) FROM m_dd WHERE id = 1', None, [['-20240201']]),
            ('SELECT DATE_ADD(d, INTERVAL 1 DAY) + 1 FROM m_dd WHERE id = 1', None, [['20240202']]),
            ('SELECT DATE_ADD(d, INTERVAL 1 DAY) - 1 FROM m_dd WHERE id = 1', None, [['20240200']]),
            ('SELECT DATE_ADD(d, INTERVAL 1 DAY) * 2 FROM m_dd WHERE id = 1', None, [['40480402']]),
            ('SELECT DATE_ADD(d, INTERVAL 1 DAY) / 2 FROM m_dd WHERE id = 1', None, [['10120100.5']]),
            ('SELECT ABS(DATE_ADD(d, INTERVAL 1 DAY) + 1) FROM m_dd WHERE id = 1', None, [['20240202']]),
            ('SELECT ROUND(DATE_ADD(d, INTERVAL 1 DAY) / 2, 1) FROM m_dd WHERE id = 1', None, [['10120100.5']]),
            ('SELECT (DATE_ADD(d, INTERVAL 1 DAY) % 7) * 2 FROM m_dd WHERE id = 1', None, [['4']]),
            ('SELECT CAST(DATE_ADD(d, INTERVAL 1 DAY) AS BIGINT) % 7 FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT ABS(ABS(DATE_ADD(d, INTERVAL 1 DAY))) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT CAST(ABS(DATE_ADD(d, INTERVAL 1 DAY)) AS STRING) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT SUBSTRING(CAST(ABS(DATE_ADD(d, INTERVAL 1 DAY)) AS STRING), 1, 3) FROM m_dd WHERE id = 1', None, [['202']]),
            ('SELECT 1 + ABS(DATE_ADD(d, INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['20240202']]),
            ('SELECT MOD(DATE_ADD(d, INTERVAL 1 DAY), 7) + ABS(DATE_ADD(d, INTERVAL 1 DAY)) DIV 7 FROM m_dd WHERE id = 1', None, [['2891459']]),
            ('SELECT SUM(DATE_ADD(d, INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT AVG(DATE_ADD(d, INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT SUM(DATE_ADD(d, INTERVAL 1 DAY) DIV 7) FROM m_dd WHERE id = 1', None, [['2891457']]),
            ('SELECT -SUM(DATE_ADD(d, INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['-20240201']]),
            ('SELECT ABS(SUM(DATE_ADD(d, INTERVAL 1 DAY))) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT ABS(DATE_ADD(d, INTERVAL 1 HOUR)) FROM m_dd WHERE id = 1', None, [['20240131010000']]),
            ('SELECT SIGN(DATE_ADD(d, INTERVAL 1 HOUR)) FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT MOD(DATE_ADD(d, INTERVAL 1 HOUR), 7) FROM m_dd WHERE id = 1', None, [['6']]),
            ('SELECT ROUND(DATE_ADD(d, INTERVAL 1 HOUR)) FROM m_dd WHERE id = 1', None, [['20240131010000']]),
            ('SELECT FLOOR(DATE_ADD(d, INTERVAL 1 HOUR)) FROM m_dd WHERE id = 1', None, [['20240131010000']]),
            ('SELECT CEIL(DATE_ADD(d, INTERVAL 1 HOUR)) FROM m_dd WHERE id = 1', None, [['20240131010000']]),
            ('SELECT TRUNCATE(DATE_ADD(d, INTERVAL 1 HOUR), 1) FROM m_dd WHERE id = 1', None, [['20240131010000']]),
            ('SELECT SQRT(DATE_ADD(d, INTERVAL 1 HOUR)) FROM m_dd WHERE id = 1', None, [['4498903.311919473']]),
            ('SELECT POW(DATE_ADD(d, INTERVAL 1 HOUR), 2) FROM m_dd WHERE id = 1', None, [['4.096629033019636e+26']]),
            ('SELECT POW(DATE_ADD(d, INTERVAL 1 HOUR), 0.5) FROM m_dd WHERE id = 1', None, [['4498903.311919473']]),
            ('SELECT DATE_ADD(d, INTERVAL 1 HOUR) DIV 7 FROM m_dd WHERE id = 1', None, [['2891447287142']]),
            ('SELECT DATE_ADD(d, INTERVAL 1 HOUR) % 7 FROM m_dd WHERE id = 1', None, [['6']]),
            ('SELECT -DATE_ADD(d, INTERVAL 1 HOUR) FROM m_dd WHERE id = 1', None, [['-20240131010000']]),
            ('SELECT DATE_ADD(d, INTERVAL 1 HOUR) + 1 FROM m_dd WHERE id = 1', None, [['20240131010001']]),
            ('SELECT DATE_ADD(d, INTERVAL 1 HOUR) - 1 FROM m_dd WHERE id = 1', None, [['20240131009999']]),
            ('SELECT DATE_ADD(d, INTERVAL 1 HOUR) * 2 FROM m_dd WHERE id = 1', None, [['40480262020000']]),
            ('SELECT DATE_ADD(d, INTERVAL 1 HOUR) / 2 FROM m_dd WHERE id = 1', None, [['10120065505000']]),
            ('SELECT ABS(DATE_ADD(d, INTERVAL 1 HOUR) + 1) FROM m_dd WHERE id = 1', None, [['20240131010001']]),
            ('SELECT ROUND(DATE_ADD(d, INTERVAL 1 HOUR) / 2, 1) FROM m_dd WHERE id = 1', None, [['10120065505000']]),
            ('SELECT (DATE_ADD(d, INTERVAL 1 HOUR) % 7) * 2 FROM m_dd WHERE id = 1', None, [['12']]),
            ('SELECT CAST(DATE_ADD(d, INTERVAL 1 HOUR) AS BIGINT) % 7 FROM m_dd WHERE id = 1', None, [['6']]),
            ('SELECT ABS(ABS(DATE_ADD(d, INTERVAL 1 HOUR))) FROM m_dd WHERE id = 1', None, [['20240131010000']]),
            ('SELECT CAST(ABS(DATE_ADD(d, INTERVAL 1 HOUR)) AS STRING) FROM m_dd WHERE id = 1', None, [['20240131010000']]),
            ('SELECT SUBSTRING(CAST(ABS(DATE_ADD(d, INTERVAL 1 HOUR)) AS STRING), 1, 3) FROM m_dd WHERE id = 1', None, [['202']]),
            ('SELECT 1 + ABS(DATE_ADD(d, INTERVAL 1 HOUR)) FROM m_dd WHERE id = 1', None, [['20240131010001']]),
            ('SELECT MOD(DATE_ADD(d, INTERVAL 1 HOUR), 7) + ABS(DATE_ADD(d, INTERVAL 1 HOUR)) DIV 7 FROM m_dd WHERE id = 1', None, [['2891447287148']]),
            ('SELECT SUM(DATE_ADD(d, INTERVAL 1 HOUR)) FROM m_dd WHERE id = 1', None, [['20240131010000']]),
            ('SELECT AVG(DATE_ADD(d, INTERVAL 1 HOUR)) FROM m_dd WHERE id = 1', None, [['20240131010000']]),
            ('SELECT SUM(DATE_ADD(d, INTERVAL 1 HOUR) DIV 7) FROM m_dd WHERE id = 1', None, [['2891447287142']]),
            ('SELECT -SUM(DATE_ADD(d, INTERVAL 1 HOUR)) FROM m_dd WHERE id = 1', None, [['-20240131010000']]),
            ('SELECT ABS(SUM(DATE_ADD(d, INTERVAL 1 HOUR))) FROM m_dd WHERE id = 1', None, [['20240131010000']]),
            ('SELECT ABS(CAST(d AS DATE)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SIGN(CAST(d AS DATE)) FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT MOD(CAST(d AS DATE), 7) FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT ROUND(CAST(d AS DATE)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT FLOOR(CAST(d AS DATE)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT CEIL(CAST(d AS DATE)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT TRUNCATE(CAST(d AS DATE), 1) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SQRT(CAST(d AS DATE)) FROM m_dd WHERE id = 1', None, [['4498.90331080809']]),
            ('SELECT POW(CAST(d AS DATE), 2) FROM m_dd WHERE id = 1', None, [['409662902897161']]),
            ('SELECT POW(CAST(d AS DATE), 0.5) FROM m_dd WHERE id = 1', None, [['4498.90331080809']]),
            ('SELECT CAST(d AS DATE) DIV 7 FROM m_dd WHERE id = 1', None, [['2891447']]),
            ('SELECT CAST(d AS DATE) % 7 FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT -CAST(d AS DATE) FROM m_dd WHERE id = 1', None, [['-20240131']]),
            ('SELECT CAST(d AS DATE) + 1 FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT CAST(d AS DATE) - 1 FROM m_dd WHERE id = 1', None, [['20240130']]),
            ('SELECT CAST(d AS DATE) * 2 FROM m_dd WHERE id = 1', None, [['40480262']]),
            ('SELECT CAST(d AS DATE) / 2 FROM m_dd WHERE id = 1', None, [['10120065.5']]),
            ('SELECT ABS(CAST(d AS DATE) + 1) FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT ROUND(CAST(d AS DATE) / 2, 1) FROM m_dd WHERE id = 1', None, [['10120065.5']]),
            ('SELECT (CAST(d AS DATE) % 7) * 2 FROM m_dd WHERE id = 1', None, [['4']]),
            ('SELECT CAST(d AS DATE) = 20240131 FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT ABS(ABS(CAST(d AS DATE))) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT CAST(ABS(CAST(d AS DATE)) AS STRING) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SUBSTRING(CAST(ABS(CAST(d AS DATE)) AS STRING), 1, 3) FROM m_dd WHERE id = 1', None, [['202']]),
            ('SELECT 1 + ABS(CAST(d AS DATE)) FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT MOD(CAST(d AS DATE), 7) + ABS(CAST(d AS DATE)) DIV 7 FROM m_dd WHERE id = 1', None, [['2891449']]),
            ('SELECT SUM(CAST(d AS DATE)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT AVG(CAST(d AS DATE)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SUM(CAST(d AS DATE) DIV 7) FROM m_dd WHERE id = 1', None, [['2891447']]),
            ('SELECT -SUM(CAST(d AS DATE)) FROM m_dd WHERE id = 1', None, [['-20240131']]),
            ('SELECT ABS(SUM(CAST(d AS DATE))) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT ABS(COALESCE(d, d)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SIGN(COALESCE(d, d)) FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT MOD(COALESCE(d, d), 7) FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT ROUND(COALESCE(d, d)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT FLOOR(COALESCE(d, d)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT CEIL(COALESCE(d, d)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT TRUNCATE(COALESCE(d, d), 1) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SQRT(COALESCE(d, d)) FROM m_dd WHERE id = 1', None, [['4498.90331080809']]),
            ('SELECT POW(COALESCE(d, d), 2) FROM m_dd WHERE id = 1', None, [['409662902897161']]),
            ('SELECT POW(COALESCE(d, d), 0.5) FROM m_dd WHERE id = 1', None, [['4498.90331080809']]),
            ('SELECT COALESCE(d, d) DIV 7 FROM m_dd WHERE id = 1', None, [['2891447']]),
            ('SELECT COALESCE(d, d) % 7 FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT -COALESCE(d, d) FROM m_dd WHERE id = 1', None, [['-20240131']]),
            ('SELECT COALESCE(d, d) + 1 FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT COALESCE(d, d) - 1 FROM m_dd WHERE id = 1', None, [['20240130']]),
            ('SELECT COALESCE(d, d) * 2 FROM m_dd WHERE id = 1', None, [['40480262']]),
            ('SELECT COALESCE(d, d) / 2 FROM m_dd WHERE id = 1', None, [['10120065.5']]),
            ('SELECT ABS(COALESCE(d, d) + 1) FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT ROUND(COALESCE(d, d) / 2, 1) FROM m_dd WHERE id = 1', None, [['10120065.5']]),
            ('SELECT (COALESCE(d, d) % 7) * 2 FROM m_dd WHERE id = 1', None, [['4']]),
            ('SELECT CAST(COALESCE(d, d) AS BIGINT) % 7 FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT COALESCE(d, d) = 20240131 FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT ABS(ABS(COALESCE(d, d))) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT CAST(ABS(COALESCE(d, d)) AS STRING) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SUBSTRING(CAST(ABS(COALESCE(d, d)) AS STRING), 1, 3) FROM m_dd WHERE id = 1', None, [['202']]),
            ('SELECT 1 + ABS(COALESCE(d, d)) FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT MOD(COALESCE(d, d), 7) + ABS(COALESCE(d, d)) DIV 7 FROM m_dd WHERE id = 1', None, [['2891449']]),
            ('SELECT SUM(COALESCE(d, d)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT AVG(COALESCE(d, d)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SUM(COALESCE(d, d) DIV 7) FROM m_dd WHERE id = 1', None, [['2891447']]),
            ('SELECT -SUM(COALESCE(d, d)) FROM m_dd WHERE id = 1', None, [['-20240131']]),
            ('SELECT ABS(SUM(COALESCE(d, d))) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ("SELECT ABS(DATE_TRUNC('month', d)) FROM m_dd WHERE id = 1", None, [['20240101']]),
            ("SELECT SIGN(DATE_TRUNC('month', d)) FROM m_dd WHERE id = 1", None, [['1']]),
            ("SELECT MOD(DATE_TRUNC('month', d), 7) FROM m_dd WHERE id = 1", None, [['0']]),
            ("SELECT ROUND(DATE_TRUNC('month', d)) FROM m_dd WHERE id = 1", None, [['20240101']]),
            ("SELECT FLOOR(DATE_TRUNC('month', d)) FROM m_dd WHERE id = 1", None, [['20240101']]),
            ("SELECT CEIL(DATE_TRUNC('month', d)) FROM m_dd WHERE id = 1", None, [['20240101']]),
            ("SELECT TRUNCATE(DATE_TRUNC('month', d), 1) FROM m_dd WHERE id = 1", None, [['20240101']]),
            ("SELECT SQRT(DATE_TRUNC('month', d)) FROM m_dd WHERE id = 1", None, [['4498.899976660961']]),
            ("SELECT POW(DATE_TRUNC('month', d), 2) FROM m_dd WHERE id = 1", None, [['409661688490201']]),
            ("SELECT POW(DATE_TRUNC('month', d), 0.5) FROM m_dd WHERE id = 1", None, [['4498.899976660961']]),
            ("SELECT DATE_TRUNC('month', d) DIV 7 FROM m_dd WHERE id = 1", None, [['2891443']]),
            ("SELECT DATE_TRUNC('month', d) % 7 FROM m_dd WHERE id = 1", None, [['0']]),
            ("SELECT -DATE_TRUNC('month', d) FROM m_dd WHERE id = 1", None, [['-20240101']]),
            ("SELECT DATE_TRUNC('month', d) + 1 FROM m_dd WHERE id = 1", None, [['20240102']]),
            ("SELECT DATE_TRUNC('month', d) - 1 FROM m_dd WHERE id = 1", None, [['20240100']]),
            ("SELECT DATE_TRUNC('month', d) * 2 FROM m_dd WHERE id = 1", None, [['40480202']]),
            ("SELECT DATE_TRUNC('month', d) / 2 FROM m_dd WHERE id = 1", None, [['10120050.5']]),
            ("SELECT ABS(DATE_TRUNC('month', d) + 1) FROM m_dd WHERE id = 1", None, [['20240102']]),
            ("SELECT ROUND(DATE_TRUNC('month', d) / 2, 1) FROM m_dd WHERE id = 1", None, [['10120050.5']]),
            ("SELECT (DATE_TRUNC('month', d) % 7) * 2 FROM m_dd WHERE id = 1", None, [['0']]),
            ("SELECT CAST(DATE_TRUNC('month', d) AS BIGINT) % 7 FROM m_dd WHERE id = 1", None, [['0']]),
            ("SELECT DATE_TRUNC('month', d) = 20240131 FROM m_dd WHERE id = 1", None, [['0']]),
            ("SELECT ABS(ABS(DATE_TRUNC('month', d))) FROM m_dd WHERE id = 1", None, [['20240101']]),
            ("SELECT CONCAT(DATE_TRUNC('month', d), '') FROM m_dd WHERE id = 1", None, [['2024-01-01']]),
            ("SELECT CAST(ABS(DATE_TRUNC('month', d)) AS STRING) FROM m_dd WHERE id = 1", None, [['20240101']]),
            ("SELECT SUBSTRING(CAST(ABS(DATE_TRUNC('month', d)) AS STRING), 1, 3) FROM m_dd WHERE id = 1", None, [['202']]),
            ("SELECT 1 + ABS(DATE_TRUNC('month', d)) FROM m_dd WHERE id = 1", None, [['20240102']]),
            ("SELECT MOD(DATE_TRUNC('month', d), 7) + ABS(DATE_TRUNC('month', d)) DIV 7 FROM m_dd WHERE id = 1", None, [['2891443']]),
            ("SELECT SUM(DATE_TRUNC('month', d)) FROM m_dd WHERE id = 1", None, [['20240101']]),
            ("SELECT AVG(DATE_TRUNC('month', d)) FROM m_dd WHERE id = 1", None, [['20240101']]),
            ("SELECT SUM(DATE_TRUNC('month', d) DIV 7) FROM m_dd WHERE id = 1", None, [['2891443']]),
            ("SELECT -SUM(DATE_TRUNC('month', d)) FROM m_dd WHERE id = 1", None, [['-20240101']]),
            ("SELECT ABS(SUM(DATE_TRUNC('month', d))) FROM m_dd WHERE id = 1", None, [['20240101']]),
            ('SELECT ABS(IFNULL(d, d)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SIGN(IFNULL(d, d)) FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT MOD(IFNULL(d, d), 7) FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT ROUND(IFNULL(d, d)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT FLOOR(IFNULL(d, d)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT CEIL(IFNULL(d, d)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT TRUNCATE(IFNULL(d, d), 1) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SQRT(IFNULL(d, d)) FROM m_dd WHERE id = 1', None, [['4498.90331080809']]),
            ('SELECT POW(IFNULL(d, d), 2) FROM m_dd WHERE id = 1', None, [['409662902897161']]),
            ('SELECT POW(IFNULL(d, d), 0.5) FROM m_dd WHERE id = 1', None, [['4498.90331080809']]),
            ('SELECT IFNULL(d, d) DIV 7 FROM m_dd WHERE id = 1', None, [['2891447']]),
            ('SELECT IFNULL(d, d) % 7 FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT -IFNULL(d, d) FROM m_dd WHERE id = 1', None, [['-20240131']]),
            ('SELECT IFNULL(d, d) + 1 FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT IFNULL(d, d) - 1 FROM m_dd WHERE id = 1', None, [['20240130']]),
            ('SELECT IFNULL(d, d) * 2 FROM m_dd WHERE id = 1', None, [['40480262']]),
            ('SELECT IFNULL(d, d) / 2 FROM m_dd WHERE id = 1', None, [['10120065.5']]),
            ('SELECT ABS(IFNULL(d, d) + 1) FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT ROUND(IFNULL(d, d) / 2, 1) FROM m_dd WHERE id = 1', None, [['10120065.5']]),
            ('SELECT (IFNULL(d, d) % 7) * 2 FROM m_dd WHERE id = 1', None, [['4']]),
            ('SELECT CAST(IFNULL(d, d) AS BIGINT) % 7 FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT IFNULL(d, d) = 20240131 FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT ABS(ABS(IFNULL(d, d))) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT CAST(ABS(IFNULL(d, d)) AS STRING) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SUBSTRING(CAST(ABS(IFNULL(d, d)) AS STRING), 1, 3) FROM m_dd WHERE id = 1', None, [['202']]),
            ('SELECT 1 + ABS(IFNULL(d, d)) FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT MOD(IFNULL(d, d), 7) + ABS(IFNULL(d, d)) DIV 7 FROM m_dd WHERE id = 1', None, [['2891449']]),
            ('SELECT SUM(IFNULL(d, d)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT AVG(IFNULL(d, d)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SUM(IFNULL(d, d) DIV 7) FROM m_dd WHERE id = 1', None, [['2891447']]),
            ('SELECT -SUM(IFNULL(d, d)) FROM m_dd WHERE id = 1', None, [['-20240131']]),
            ('SELECT ABS(SUM(IFNULL(d, d))) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT ABS(NULLIF(d, NULL)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SIGN(NULLIF(d, NULL)) FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT MOD(NULLIF(d, NULL), 7) FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT ROUND(NULLIF(d, NULL)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT FLOOR(NULLIF(d, NULL)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT CEIL(NULLIF(d, NULL)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT TRUNCATE(NULLIF(d, NULL), 1) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SQRT(NULLIF(d, NULL)) FROM m_dd WHERE id = 1', None, [['4498.90331080809']]),
            ('SELECT POW(NULLIF(d, NULL), 2) FROM m_dd WHERE id = 1', None, [['409662902897161']]),
            ('SELECT POW(NULLIF(d, NULL), 0.5) FROM m_dd WHERE id = 1', None, [['4498.90331080809']]),
            ('SELECT NULLIF(d, NULL) DIV 7 FROM m_dd WHERE id = 1', None, [['2891447']]),
            ('SELECT NULLIF(d, NULL) % 7 FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT -NULLIF(d, NULL) FROM m_dd WHERE id = 1', None, [['-20240131']]),
            ('SELECT NULLIF(d, NULL) + 1 FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT NULLIF(d, NULL) - 1 FROM m_dd WHERE id = 1', None, [['20240130']]),
            ('SELECT NULLIF(d, NULL) * 2 FROM m_dd WHERE id = 1', None, [['40480262']]),
            ('SELECT NULLIF(d, NULL) / 2 FROM m_dd WHERE id = 1', None, [['10120065.5']]),
            ('SELECT ABS(NULLIF(d, NULL) + 1) FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT ROUND(NULLIF(d, NULL) / 2, 1) FROM m_dd WHERE id = 1', None, [['10120065.5']]),
            ('SELECT (NULLIF(d, NULL) % 7) * 2 FROM m_dd WHERE id = 1', None, [['4']]),
            ('SELECT CAST(NULLIF(d, NULL) AS BIGINT) % 7 FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT NULLIF(d, NULL) = 20240131 FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT ABS(ABS(NULLIF(d, NULL))) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT CAST(ABS(NULLIF(d, NULL)) AS STRING) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SUBSTRING(CAST(ABS(NULLIF(d, NULL)) AS STRING), 1, 3) FROM m_dd WHERE id = 1', None, [['202']]),
            ('SELECT 1 + ABS(NULLIF(d, NULL)) FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT MOD(NULLIF(d, NULL), 7) + ABS(NULLIF(d, NULL)) DIV 7 FROM m_dd WHERE id = 1', None, [['2891449']]),
            ('SELECT SUM(NULLIF(d, NULL)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT AVG(NULLIF(d, NULL)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SUM(NULLIF(d, NULL) DIV 7) FROM m_dd WHERE id = 1', None, [['2891447']]),
            ('SELECT -SUM(NULLIF(d, NULL)) FROM m_dd WHERE id = 1', None, [['-20240131']]),
            ('SELECT ABS(SUM(NULLIF(d, NULL))) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT ABS(CASE WHEN id = 1 THEN d ELSE d END) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SIGN(CASE WHEN id = 1 THEN d ELSE d END) FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT MOD(CASE WHEN id = 1 THEN d ELSE d END, 7) FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT ROUND(CASE WHEN id = 1 THEN d ELSE d END) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT FLOOR(CASE WHEN id = 1 THEN d ELSE d END) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT CEIL(CASE WHEN id = 1 THEN d ELSE d END) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT TRUNCATE(CASE WHEN id = 1 THEN d ELSE d END, 1) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SQRT(CASE WHEN id = 1 THEN d ELSE d END) FROM m_dd WHERE id = 1', None, [['4498.90331080809']]),
            ('SELECT POW(CASE WHEN id = 1 THEN d ELSE d END, 2) FROM m_dd WHERE id = 1', None, [['409662902897161']]),
            ('SELECT POW(CASE WHEN id = 1 THEN d ELSE d END, 0.5) FROM m_dd WHERE id = 1', None, [['4498.90331080809']]),
            ('SELECT CASE WHEN id = 1 THEN d ELSE d END DIV 7 FROM m_dd WHERE id = 1', None, [['2891447']]),
            ('SELECT CASE WHEN id = 1 THEN d ELSE d END % 7 FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT -CASE WHEN id = 1 THEN d ELSE d END FROM m_dd WHERE id = 1', None, [['-20240131']]),
            ('SELECT CASE WHEN id = 1 THEN d ELSE d END + 1 FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT CASE WHEN id = 1 THEN d ELSE d END - 1 FROM m_dd WHERE id = 1', None, [['20240130']]),
            ('SELECT CASE WHEN id = 1 THEN d ELSE d END * 2 FROM m_dd WHERE id = 1', None, [['40480262']]),
            ('SELECT CASE WHEN id = 1 THEN d ELSE d END / 2 FROM m_dd WHERE id = 1', None, [['10120065.5']]),
            ('SELECT ABS(CASE WHEN id = 1 THEN d ELSE d END + 1) FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT ROUND(CASE WHEN id = 1 THEN d ELSE d END / 2, 1) FROM m_dd WHERE id = 1', None, [['10120065.5']]),
            ('SELECT (CASE WHEN id = 1 THEN d ELSE d END % 7) * 2 FROM m_dd WHERE id = 1', None, [['4']]),
            ('SELECT CAST(CASE WHEN id = 1 THEN d ELSE d END AS BIGINT) % 7 FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT CASE WHEN id = 1 THEN d ELSE d END = 20240131 FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT ABS(ABS(CASE WHEN id = 1 THEN d ELSE d END)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT CAST(ABS(CASE WHEN id = 1 THEN d ELSE d END) AS STRING) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SUBSTRING(CAST(ABS(CASE WHEN id = 1 THEN d ELSE d END) AS STRING), 1, 3) FROM m_dd WHERE id = 1', None, [['202']]),
            ('SELECT 1 + ABS(CASE WHEN id = 1 THEN d ELSE d END) FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT MOD(CASE WHEN id = 1 THEN d ELSE d END, 7) + ABS(CASE WHEN id = 1 THEN d ELSE d END) DIV 7 FROM m_dd WHERE id = 1', None, [['2891449']]),
            ('SELECT SUM(CASE WHEN id = 1 THEN d ELSE d END) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT AVG(CASE WHEN id = 1 THEN d ELSE d END) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT SUM(CASE WHEN id = 1 THEN d ELSE d END DIV 7) FROM m_dd WHERE id = 1', None, [['2891447']]),
            ('SELECT -SUM(CASE WHEN id = 1 THEN d ELSE d END) FROM m_dd WHERE id = 1', None, [['-20240131']]),
            ('SELECT ABS(SUM(CASE WHEN id = 1 THEN d ELSE d END)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT ABS(MAX(d)) FROM m_dd WHERE id = 1', None, [['20240131']]),
            ('SELECT MAX(d) DIV 7 FROM m_dd WHERE id = 1', None, [['2891447']]),
            ('SELECT MAX(d) % 7 FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT -MAX(d) FROM m_dd WHERE id = 1', None, [['-20240131']]),
            ('SELECT MAX(d) + 1 FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT ABS(MIN(dt)) FROM m_dd WHERE id = 1', None, [['20240131102030']]),
            ('SELECT MIN(dt) DIV 7 FROM m_dd WHERE id = 1', None, [['2891447300290']]),
            ('SELECT MIN(dt) % 7 FROM m_dd WHERE id = 1', None, [['0']]),
            ('SELECT -MIN(dt) FROM m_dd WHERE id = 1', None, [['-20240131102030']]),
            ('SELECT MIN(dt) + 1 FROM m_dd WHERE id = 1', None, [['20240131102031']]),
            ('SELECT ABS((d + INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT SIGN((d + INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT MOD((d + INTERVAL 1 DAY), 7) FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT ROUND((d + INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT FLOOR((d + INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT CEIL((d + INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT TRUNCATE((d + INTERVAL 1 DAY), 1) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT SQRT((d + INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['4498.911090475116']]),
            ('SELECT POW((d + INTERVAL 1 DAY), 2) FROM m_dd WHERE id = 1', None, [['409665736520401']]),
            ('SELECT POW((d + INTERVAL 1 DAY), 0.5) FROM m_dd WHERE id = 1', None, [['4498.911090475116']]),
            ('SELECT (d + INTERVAL 1 DAY) DIV 7 FROM m_dd WHERE id = 1', None, [['2891457']]),
            ('SELECT (d + INTERVAL 1 DAY) % 7 FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT -(d + INTERVAL 1 DAY) FROM m_dd WHERE id = 1', None, [['-20240201']]),
            ('SELECT (d + INTERVAL 1 DAY) + 1 FROM m_dd WHERE id = 1', None, [['20240202']]),
            ('SELECT (d + INTERVAL 1 DAY) - 1 FROM m_dd WHERE id = 1', None, [['20240200']]),
            ('SELECT (d + INTERVAL 1 DAY) * 2 FROM m_dd WHERE id = 1', None, [['40480402']]),
            ('SELECT (d + INTERVAL 1 DAY) / 2 FROM m_dd WHERE id = 1', None, [['10120100.5']]),
            ('SELECT ABS((d + INTERVAL 1 DAY) + 1) FROM m_dd WHERE id = 1', None, [['20240202']]),
            ('SELECT ROUND((d + INTERVAL 1 DAY) / 2, 1) FROM m_dd WHERE id = 1', None, [['10120100.5']]),
            ('SELECT ((d + INTERVAL 1 DAY) % 7) * 2 FROM m_dd WHERE id = 1', None, [['4']]),
            ('SELECT CAST((d + INTERVAL 1 DAY) AS BIGINT) % 7 FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT ABS(ABS((d + INTERVAL 1 DAY))) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT CAST(ABS((d + INTERVAL 1 DAY)) AS STRING) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT SUBSTRING(CAST(ABS((d + INTERVAL 1 DAY)) AS STRING), 1, 3) FROM m_dd WHERE id = 1', None, [['202']]),
            ('SELECT 1 + ABS((d + INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['20240202']]),
            ('SELECT MOD((d + INTERVAL 1 DAY), 7) + ABS((d + INTERVAL 1 DAY)) DIV 7 FROM m_dd WHERE id = 1', None, [['2891459']]),
            ('SELECT SUM((d + INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT AVG((d + INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT SUM((d + INTERVAL 1 DAY) DIV 7) FROM m_dd WHERE id = 1', None, [['2891457']]),
            ('SELECT -SUM((d + INTERVAL 1 DAY)) FROM m_dd WHERE id = 1', None, [['-20240201']]),
            ('SELECT ABS(SUM((d + INTERVAL 1 DAY))) FROM m_dd WHERE id = 1', None, [['20240201']]),
            ('SELECT ABS((dt + INTERVAL 1 SECOND)) FROM m_dd WHERE id = 1', None, [['20240131102031']]),
            ('SELECT SIGN((dt + INTERVAL 1 SECOND)) FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT MOD((dt + INTERVAL 1 SECOND), 7) FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT ROUND((dt + INTERVAL 1 SECOND)) FROM m_dd WHERE id = 1', None, [['20240131102031']]),
            ('SELECT FLOOR((dt + INTERVAL 1 SECOND)) FROM m_dd WHERE id = 1', None, [['20240131102031']]),
            ('SELECT CEIL((dt + INTERVAL 1 SECOND)) FROM m_dd WHERE id = 1', None, [['20240131102031']]),
            ('SELECT TRUNCATE((dt + INTERVAL 1 SECOND), 1) FROM m_dd WHERE id = 1', None, [['20240131102031']]),
            ('SELECT SQRT((dt + INTERVAL 1 SECOND)) FROM m_dd WHERE id = 1', None, [['4498903.322147632']]),
            ('SELECT POW((dt + INTERVAL 1 SECOND), 2) FROM m_dd WHERE id = 1', None, [['4.096629070274026e+26']]),
            ('SELECT POW((dt + INTERVAL 1 SECOND), 0.5) FROM m_dd WHERE id = 1', None, [['4498903.322147632']]),
            ('SELECT (dt + INTERVAL 1 SECOND) DIV 7 FROM m_dd WHERE id = 1', None, [['2891447300290']]),
            ('SELECT -(dt + INTERVAL 1 SECOND) FROM m_dd WHERE id = 1', None, [['-20240131102031']]),
            ('SELECT (dt + INTERVAL 1 SECOND) + 1 FROM m_dd WHERE id = 1', None, [['20240131102032']]),
            ('SELECT (dt + INTERVAL 1 SECOND) - 1 FROM m_dd WHERE id = 1', None, [['20240131102030']]),
            ('SELECT (dt + INTERVAL 1 SECOND) * 2 FROM m_dd WHERE id = 1', None, [['40480262204062']]),
            ('SELECT (dt + INTERVAL 1 SECOND) / 2 FROM m_dd WHERE id = 1', None, [['10120065551015.5']]),
            ('SELECT ABS((dt + INTERVAL 1 SECOND) + 1) FROM m_dd WHERE id = 1', None, [['20240131102032']]),
            ('SELECT ROUND((dt + INTERVAL 1 SECOND) / 2, 1) FROM m_dd WHERE id = 1', None, [['10120065551015.5']]),
            ('SELECT ABS(ABS((dt + INTERVAL 1 SECOND))) FROM m_dd WHERE id = 1', None, [['20240131102031']]),
            ('SELECT CAST(ABS((dt + INTERVAL 1 SECOND)) AS STRING) FROM m_dd WHERE id = 1', None, [['20240131102031']]),
            ('SELECT SUBSTRING(CAST(ABS((dt + INTERVAL 1 SECOND)) AS STRING), 1, 3) FROM m_dd WHERE id = 1', None, [['202']]),
            ('SELECT 1 + ABS((dt + INTERVAL 1 SECOND)) FROM m_dd WHERE id = 1', None, [['20240131102032']]),
            ('SELECT MOD((dt + INTERVAL 1 SECOND), 7) + ABS((dt + INTERVAL 1 SECOND)) DIV 7 FROM m_dd WHERE id = 1', None, [['2891447300291']]),
            ('SELECT SUM((dt + INTERVAL 1 SECOND)) FROM m_dd WHERE id = 1', None, [['20240131102031']]),
            ('SELECT AVG((dt + INTERVAL 1 SECOND)) FROM m_dd WHERE id = 1', None, [['20240131102031']]),
            ('SELECT SUM((dt + INTERVAL 1 SECOND) DIV 7) FROM m_dd WHERE id = 1', None, [['2891447300290']]),
            ('SELECT -SUM((dt + INTERVAL 1 SECOND)) FROM m_dd WHERE id = 1', None, [['-20240131102031']]),
            ('SELECT ABS(SUM((dt + INTERVAL 1 SECOND))) FROM m_dd WHERE id = 1', None, [['20240131102031']]),
            ('SELECT ABS(d + INTERVAL 1 DAY), ABS(d + INTERVAL 1 HOUR), (d + INTERVAL 1 DAY) DIV 7, -DATE_ADD(d, INTERVAL 1 SECOND), (d + INTERVAL 1 HOUR) DIV 7 FROM m_dd WHERE id = 1', None, [['20240201', '20240131010000', '2891457', '-20240131000001', '2891447287142']]),
            ('SELECT ABS(dt + INTERVAL 1 DAY), -(dt + INTERVAL 1 SECOND), (dt + INTERVAL 1 DAY) DIV 7, (dt + INTERVAL 1 MINUTE) % 7 FROM m_dd WHERE id = 1', None, [['20240201102030', '-20240131102031', '2891457300290', '2']]),
            ('SELECT ABS(d) FROM m_dd WHERE ABS(d) = 20240131', None, [['20240131']]),
            ('SELECT id FROM m_dd WHERE d DIV 7 = 2891447 OR ABS(dt) = 20231231235959 ORDER BY id', None, [['1'], ['2']]),
            ('SELECT id FROM m_dd WHERE -d = -20240131 AND ABS(dt) > 0 ORDER BY id', None, [['1']]),
            ('SELECT id FROM m_dd WHERE d DIV 7 = ABS(dt) DIV 1000000000000 ORDER BY id', None, []),
            ('SELECT id FROM m_dd WHERE ABS(d) / 2 > 10000000 ORDER BY id', None, [['1'], ['2']]),
            ("SELECT id, CASE WHEN ABS(d) = 20240131 THEN 'y' ELSE 'n' END AS r FROM m_dd ORDER BY id", None, [['1', 'y'], ['2', 'n']]),
            ("SELECT id, CASE WHEN d DIV 7 = ABS(dt) DIV 1000000000000 THEN 'y' ELSE 'n' END AS r FROM m_dd ORDER BY id", None, [['1', 'n'], ['2', 'n']]),
            ('SELECT * FROM (SELECT ABS(d) AS a, -d AS n, d DIV 7 AS q FROM m_dd) t WHERE a > 0 AND q > 0 ORDER BY a', None, [['20231231', '-20231231', '2890175'], ['20240131', '-20240131', '2891447']]),
            ('SELECT CAST(ABS(d) AS STRING), CAST(-d AS STRING), CAST(d DIV 7 AS STRING), CAST(ABS(dt) AS DOUBLE) FROM m_dd WHERE id = 1', None, [['20240131', '-20240131', '2891447', '20240131102030']]),
            ('SELECT ABS(d) FROM m_dd UNION ALL SELECT -dt FROM m_dd ORDER BY 1', None, [['-20240131102030'], ['-20231231235959'], ['20231231'], ['20240131']]),
            ('SELECT ABS(ABS(d)), ABS(-d), -ABS(d), ABS(d) DIV 7, ABS(d DIV 7), MOD(ABS(d), 7), ABS(MOD(d, 7)), ROUND(d DIV 7), ABS(ROUND(d)) FROM m_dd WHERE id = 1', None, [['20240131', '20240131', '-20240131', '2891447', '2891447', '2', '2', '2891447', '20240131']]),
            ('SELECT SQRT(d), SQRT(dt), POW(d, 2), POW(dt, 2), POW(d, 0.5), LOG(d), LN(dt), EXP(d DIV 10000000) FROM m_dd WHERE id = 1', None, [['4498.90331080809', '4498903.322147521', '409662902897161', '4.0966290702736215e+26', '4498.90331080809', '16.823177874694608', '30.63868843769986', '7.38905609893065']]),
            ('SELECT DATE_ADD(d, ABS(1)), DATE_ADD(d, 1 DIV 1), DATE_ADD(d, ABS(d) DIV 20240131), DATE_ADD(d, 2 % 2 + 1) FROM m_dd WHERE id = 1', None, [['2024-02-01', '2024-02-01', '2024-02-01', '2024-02-01']]),
            ("SELECT DATEDIFF('2024-01-31', '2024-01-01') DIV 3, ABS(DATEDIFF('2024-01-31', '2024-01-01')) % 7, DATEDIFF('2024-01-31', '2024-01-01') / 2 FROM m_one", None, [['10', '2', '15']]),
            ('SELECT LENGTH(vc) DIV 2, LENGTH(vc) % 2, LENGTH(vc) / 2 FROM m_s ORDER BY id', None, [['0', '1', '0.5'], ['0', '1', '0.5'], ['2', '0', '2']]),
            ('SELECT ABS(d) FROM m_dd GROUP BY d ORDER BY 1', None, [['20231231'], ['20240131']]),
            ('SELECT d, SUM(ABS(d)) FROM m_dd GROUP BY d ORDER BY d', None, [['2023-12-31', '20231231'], ['2024-01-31', '20240131']]),
            ('SELECT d % 7 FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT d + 1 FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT d - 1 FROM m_dd WHERE id = 1', None, [['20240130']]),
            ('SELECT d * 2 FROM m_dd WHERE id = 1', None, [['40480262']]),
            ('SELECT d / 2 FROM m_dd WHERE id = 1', None, [['10120065.5']]),
            ('SELECT ABS(d + 1) FROM m_dd WHERE id = 1', None, [['20240132']]),
            ('SELECT ROUND(d / 2, 1) FROM m_dd WHERE id = 1', None, [['10120065.5']]),
            ('SELECT (d % 7) * 2 FROM m_dd WHERE id = 1', None, [['4']]),
            ('SELECT CAST(d AS BIGINT) % 7 FROM m_dd WHERE id = 1', None, [['2']]),
            ('SELECT d = 20240131 FROM m_dd WHERE id = 1', None, [['1']]),
            ("SELECT CONCAT(d, '') FROM m_dd WHERE id = 1", None, [['2024-01-31']]),
            ('SELECT dt % 7 FROM m_dd WHERE id = 1', None, [['0']]),
            ('SELECT dt + 1 FROM m_dd WHERE id = 1', None, [['20240131102031']]),
            ('SELECT dt - 1 FROM m_dd WHERE id = 1', None, [['20240131102029']]),
            ('SELECT dt * 2 FROM m_dd WHERE id = 1', None, [['40480262204060']]),
            ('SELECT dt / 2 FROM m_dd WHERE id = 1', None, [['10120065551015']]),
            ('SELECT ABS(dt + 1) FROM m_dd WHERE id = 1', None, [['20240131102031']]),
            ('SELECT (dt % 7) * 2 FROM m_dd WHERE id = 1', None, [['0']]),
            ('SELECT CAST(dt AS BIGINT) % 7 FROM m_dd WHERE id = 1', None, [['0']]),
            ('SELECT dt = 20240131 FROM m_dd WHERE id = 1', None, [['0']]),
            ("SELECT CONCAT(dt, '') FROM m_dd WHERE id = 1", None, [['2024-01-31 10:20:30']]),
            ("SELECT CAST(CAST('2024-01-31' AS DATE) AS BIGINT) % 7 FROM m_dd WHERE id = 1", None, [['2']]),
            ("SELECT CONCAT(CAST('2024-01-31' AS DATE), '') FROM m_dd WHERE id = 1", None, [['2024-01-31']]),
            ("SELECT CAST(CAST('2024-01-31 10:20:30' AS DATETIME) AS BIGINT) % 7 FROM m_dd WHERE id = 1", None, [['0']]),
            ("SELECT CAST('2024-01-31 10:20:30' AS DATETIME) = 20240131 FROM m_dd WHERE id = 1", None, [['0']]),
            ("SELECT CONCAT(CAST('2024-01-31 10:20:30' AS DATETIME), '') FROM m_dd WHERE id = 1", None, [['2024-01-31 10:20:30']]),
            ('SELECT DATE_ADD(d, INTERVAL 1 DAY) = 20240131 FROM m_dd WHERE id = 1', None, [['0']]),
            ("SELECT CONCAT(DATE_ADD(d, INTERVAL 1 DAY), '') FROM m_dd WHERE id = 1", None, [['2024-02-01']]),
            ('SELECT DATE_ADD(d, INTERVAL 1 HOUR) = 20240131 FROM m_dd WHERE id = 1', None, [['0']]),
            ("SELECT CONCAT(DATE_ADD(d, INTERVAL 1 HOUR), '') FROM m_dd WHERE id = 1", None, [['2024-01-31 01:00:00']]),
            ('SELECT CAST(CAST(d AS DATE) AS BIGINT) % 7 FROM m_dd WHERE id = 1', None, [['2']]),
            ("SELECT CONCAT(CAST(d AS DATE), '') FROM m_dd WHERE id = 1", None, [['2024-01-31']]),
            ("SELECT CONCAT(COALESCE(d, d), '') FROM m_dd WHERE id = 1", None, [['2024-01-31']]),
            ("SELECT CONCAT(IFNULL(d, d), '') FROM m_dd WHERE id = 1", None, [['2024-01-31']]),
            ("SELECT CONCAT(NULLIF(d, NULL), '') FROM m_dd WHERE id = 1", None, [['2024-01-31']]),
            ("SELECT CONCAT(CASE WHEN id = 1 THEN d ELSE d END, '') FROM m_dd WHERE id = 1", None, [['2024-01-31']]),
            ('SELECT (d + INTERVAL 1 DAY) = 20240131 FROM m_dd WHERE id = 1', None, [['0']]),
            ("SELECT CONCAT((d + INTERVAL 1 DAY), '') FROM m_dd WHERE id = 1", None, [['2024-02-01']]),
            ('SELECT (dt + INTERVAL 1 SECOND) % 7 FROM m_dd WHERE id = 1', None, [['1']]),
            ('SELECT ((dt + INTERVAL 1 SECOND) % 7) * 2 FROM m_dd WHERE id = 1', None, [['2']]),
        ]
        self._check(cases)

    # ------------------------------------------------

    def test_g10_server_parameters(self) -> None:
        """服务端参数（g10 字符串值全模板 + 数值参数全量）"""
        cases = [
            ('SELECT ABS(?) / 2 FROM m_one', ['7'], [['3.5']]),
            ('SELECT ABS(?) % 3 FROM m_one', ['7'], [['1.0']]),
            ('SELECT ABS(?) DIV 2 FROM m_one', ['7'], [['3']]),
            ('SELECT -ABS(?) FROM m_one', ['7'], [['-7.0']]),
            ('SELECT MOD(ABS(?), 3) FROM m_one', ['7'], [['1.0']]),
            ('SELECT (? + 1) / 2 FROM m_one', ['7'], [['4.0']]),
            ('SELECT (? + 1) % 3 FROM m_one', ['7'], [['2']]),
            ('SELECT (? + 1) DIV 2 FROM m_one', ['7'], [['4']]),
            ('SELECT -(? + 1) FROM m_one', ['7'], [['-8']]),
            ('SELECT ((? + 1) * 2) % 3 FROM m_one', ['7'], [['1']]),
            ('SELECT CAST(? AS BIGINT) / 2 FROM m_one', ['7'], [['3.5']]),
            ('SELECT CAST(? AS BIGINT) % 3 FROM m_one', ['7'], [['1']]),
            ('SELECT CAST(? AS BIGINT) DIV 2 FROM m_one', ['7'], [['3']]),
            ('SELECT -CAST(? AS BIGINT) FROM m_one', ['7'], [['-7']]),
            ('SELECT MOD(CAST(? AS BIGINT), 3) FROM m_one', ['7'], [['1']]),
            ('SELECT ABS(?) || 0 FROM m_one', ['7'], [['1']]),
            ('SELECT (? || 0) || 0 FROM m_one', ['7'], [['NULL']]),
            ('SELECT IF(1 = 1, ?, 0) + 0 FROM m_one', ['7'], [['7.0']]),
            ('SELECT IF(1 = 1, ?, 0) % 3 FROM m_one', ['7'], [['1.0']]),
            ('SELECT IF(1 = 1, ?, 0) DIV 2 FROM m_one', ['7'], [['3']]),
            ('SELECT ? DIV 2 FROM m_one', ['7'], [['3']]),
            ('SELECT ? % 3 FROM m_one', ['7'], [['1']]),
            ('SELECT -? FROM m_one', ['7'], [['-7']]),
            ('SELECT ABS(?) + 1 FROM m_one', ['7'], [['8.0']]),
            ('SELECT ABS(?) * 2 FROM m_one', ['7'], [['14.0']]),
            ('SELECT ABS(?) - 1 FROM m_one', ['7'], [['6.0']]),
            ('SELECT ? / ABS(2) FROM m_one', ['7'], [['3.5']]),
            ('SELECT ROUND(?) % 3 FROM m_one', ['7'], [['1']]),
            ('SELECT ROUND(?) DIV 2 FROM m_one', ['7'], [['3']]),
            ('SELECT ROUND(?) / 2 FROM m_one', ['7'], [['3.5000']]),
            ('SELECT -ROUND(?) FROM m_one', ['7'], [['-7']]),
            ('SELECT SQRT(?) / 2 FROM m_one', ['7'], [['1.3228756555322954']]),
            ('SELECT POW(?, 2) DIV 2 FROM m_one', ['7'], [['24']]),
            ('SELECT MOD(POW(?, 2), 3) FROM m_one', ['7'], [['1.0']]),
            ('SELECT COALESCE(?, 0) / 2 FROM m_one', ['7'], [['3.5']]),
            ('SELECT COALESCE(?, 0) % 3 FROM m_one', ['7'], [['1']]),
            ('SELECT COALESCE(?, 0) DIV 2 FROM m_one', ['7'], [['3']]),
            ('SELECT -COALESCE(?, 0) FROM m_one', ['7'], [['-7']]),
            ('SELECT MOD(COALESCE(?, 0), 3) FROM m_one', ['7'], [['1']]),
            ('SELECT ? + 1 FROM m_one', ['7'], [['8']]),
            ('SELECT ? / 2 FROM m_one', ['7'], [['3.5']]),
            ('SELECT ? * 2 FROM m_one', ['7'], [['14']]),
            ('SELECT ? - 1 FROM m_one', ['7'], [['6']]),
            ('SELECT ? + ABS(1) FROM m_one', ['7'], [['8']]),
            ('SELECT ABS(1) + ? FROM m_one', ['7'], [['8']]),
            ('SELECT MOD(?, 2) FROM m_one', ['7'], [['1']]),
            ('SELECT 7 % ? FROM m_one', ['7'], [['0']]),
            ('SELECT 7 DIV ? FROM m_one', ['7'], [['1']]),
            ('SELECT 7 / ? FROM m_one', ['7'], [['1.0']]),
            ('SELECT ? % ABS(2) FROM m_one', ['7'], [['1']]),
            ('SELECT ? DIV ABS(2) FROM m_one', ['7'], [['3']]),
            ('SELECT ABS(7) % ? FROM m_one', ['7'], [['0']]),
            ('SELECT ABS(7) DIV ? FROM m_one', ['7'], [['1']]),
            ("SELECT CASE WHEN ? = 'x' THEN 7 ELSE 0 END % 3 FROM m_one", ['7'], [['0']]),
            ('SELECT IF(1 = 1, 7, ?) % 3 FROM m_one', ['7'], [['1.0']]),
            ('SELECT ? = 1 FROM m_one', ['7'], [['0']]),
            ('SELECT ? > 0 FROM m_one', ['7'], [['1']]),
            ('SELECT ABS(?) = 1 FROM m_one', ['7'], [['0']]),
            ('SELECT ? || 0 FROM m_one', ['7'], [['NULL']]),
            ('SELECT LOWER(?) || 0 FROM m_one', ['7'], [['NULL']]),
            ("SELECT CONCAT(?, '') + 1 FROM m_one", ['7'], [['8.0']]),
            ("SELECT -CONCAT(?, '') FROM m_one", ['7'], [['-7.0']]),
            ('SELECT CAST(? AS DATE) DIV 7 FROM m_one', ['7'], [['NULL']]),
            ('SELECT ABS(CAST(? AS DATE)) FROM m_one', ['7'], [['NULL']]),
            ('SELECT -CAST(? AS DATE) FROM m_one', ['7'], [['NULL']]),
            ('SELECT CAST(? AS DATE) % 7 FROM m_one', ['7'], [['NULL']]),
            ('SELECT DATE_ADD(?, INTERVAL 1 DAY) FROM m_one', ['7'], [['NULL']]),
            ('SELECT ABS(DATE_ADD(?, INTERVAL 1 DAY)) FROM m_one', ['7'], [['NULL']]),
            ('SELECT ? + INTERVAL 1 DAY FROM m_one', ['7'], [['NULL']]),
            ('SELECT ABS(?) / 2 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ABS(?) % 3 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ABS(?) DIV 2 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT -ABS(?) FROM m_one', ['abc'], [['NULL']]),
            ('SELECT MOD(ABS(?), 3) FROM m_one', ['abc'], [['NULL']]),
            ('SELECT (? + 1) / 2 FROM m_one', ['abc'], "ERROR string literal 'abc' cannot be cast to double"),
            ('SELECT (? + 1) % 3 FROM m_one', ['abc'], "ERROR string literal 'abc' cannot be cast to double"),
            ('SELECT (? + 1) DIV 2 FROM m_one', ['abc'], "ERROR string literal 'abc' cannot be cast to double"),
            ('SELECT -(? + 1) FROM m_one', ['abc'], "ERROR string literal 'abc' cannot be cast to double"),
            ('SELECT ((? + 1) * 2) % 3 FROM m_one', ['abc'], "ERROR string literal 'abc' cannot be cast to double"),
            ('SELECT CAST(? AS BIGINT) / 2 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT CAST(? AS BIGINT) % 3 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT CAST(? AS BIGINT) DIV 2 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT -CAST(? AS BIGINT) FROM m_one', ['abc'], [['NULL']]),
            ('SELECT MOD(CAST(? AS BIGINT), 3) FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ABS(?) || 0 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT (? || 0) || 0 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT IF(1 = 1, ?, 0) + 0 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT IF(1 = 1, ?, 0) % 3 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT IF(1 = 1, ?, 0) DIV 2 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ? DIV 2 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ? % 3 FROM m_one', ['abc'], "ERROR string literal 'abc' cannot be cast to double"),
            ('SELECT -? FROM m_one', ['abc'], "ERROR string literal 'abc' cannot be cast to double"),
            ('SELECT ABS(?) + 1 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ABS(?) * 2 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ABS(?) - 1 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ? / ABS(2) FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ROUND(?) % 3 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ROUND(?) DIV 2 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ROUND(?) / 2 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT -ROUND(?) FROM m_one', ['abc'], [['NULL']]),
            ('SELECT SQRT(?) / 2 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT POW(?, 2) DIV 2 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT MOD(POW(?, 2), 3) FROM m_one', ['abc'], [['NULL']]),
            ('SELECT COALESCE(?, 0) / 2 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT COALESCE(?, 0) % 3 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT COALESCE(?, 0) DIV 2 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT -COALESCE(?, 0) FROM m_one', ['abc'], [['NULL']]),
            ('SELECT MOD(COALESCE(?, 0), 3) FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ? + 1 FROM m_one', ['abc'], "ERROR string literal 'abc' cannot be cast to double"),
            ('SELECT ? / 2 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ? * 2 FROM m_one', ['abc'], "ERROR string literal 'abc' cannot be cast to double"),
            ('SELECT ? - 1 FROM m_one', ['abc'], "ERROR string literal 'abc' cannot be cast to double"),
            ('SELECT ? + ABS(1) FROM m_one', ['abc'], "ERROR string literal 'abc' cannot be cast to double"),
            ('SELECT ABS(1) + ? FROM m_one', ['abc'], "ERROR string literal 'abc' cannot be cast to double"),
            ('SELECT MOD(?, 2) FROM m_one', ['abc'], "ERROR string literal 'abc' cannot be cast to double"),
            ('SELECT 7 % ? FROM m_one', ['abc'], "ERROR string literal 'abc' cannot be cast to double"),
            ('SELECT 7 DIV ? FROM m_one', ['abc'], [['NULL']]),
            ('SELECT 7 / ? FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ? % ABS(2) FROM m_one', ['abc'], "ERROR string literal 'abc' cannot be cast to double"),
            ('SELECT ? DIV ABS(2) FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ABS(7) % ? FROM m_one', ['abc'], "ERROR string literal 'abc' cannot be cast to double"),
            ('SELECT ABS(7) DIV ? FROM m_one', ['abc'], [['NULL']]),
            ("SELECT CASE WHEN ? = 'x' THEN 7 ELSE 0 END % 3 FROM m_one", ['abc'], [['0']]),
            ('SELECT IF(1 = 1, 7, ?) % 3 FROM m_one', ['abc'], [['1.0']]),
            ('SELECT ? = 1 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ? > 0 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ABS(?) = 1 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ? || 0 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT LOWER(?) || 0 FROM m_one', ['abc'], [['NULL']]),
            ("SELECT CONCAT(?, '') + 1 FROM m_one", ['abc'], [['NULL']]),
            ("SELECT -CONCAT(?, '') FROM m_one", ['abc'], [['NULL']]),
            ('SELECT CAST(? AS DATE) DIV 7 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ABS(CAST(? AS DATE)) FROM m_one', ['abc'], [['NULL']]),
            ('SELECT -CAST(? AS DATE) FROM m_one', ['abc'], [['NULL']]),
            ('SELECT CAST(? AS DATE) % 7 FROM m_one', ['abc'], [['NULL']]),
            ('SELECT DATE_ADD(?, INTERVAL 1 DAY) FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ABS(DATE_ADD(?, INTERVAL 1 DAY)) FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ? + INTERVAL 1 DAY FROM m_one', ['abc'], [['NULL']]),
            ('SELECT ABS(?) / 2 FROM m_one', [' 7 '], [['3.5']]),
            ('SELECT ABS(?) % 3 FROM m_one', [' 7 '], [['1.0']]),
            ('SELECT ABS(?) DIV 2 FROM m_one', [' 7 '], [['3']]),
            ('SELECT -ABS(?) FROM m_one', [' 7 '], [['-7.0']]),
            ('SELECT MOD(ABS(?), 3) FROM m_one', [' 7 '], [['1.0']]),
            ('SELECT (? + 1) / 2 FROM m_one', [' 7 '], "ERROR string literal ' 7 ' cannot be cast to double"),
            ('SELECT (? + 1) % 3 FROM m_one', [' 7 '], "ERROR string literal ' 7 ' cannot be cast to double"),
            ('SELECT (? + 1) DIV 2 FROM m_one', [' 7 '], "ERROR string literal ' 7 ' cannot be cast to double"),
            ('SELECT -(? + 1) FROM m_one', [' 7 '], "ERROR string literal ' 7 ' cannot be cast to double"),
            ('SELECT ((? + 1) * 2) % 3 FROM m_one', [' 7 '], "ERROR string literal ' 7 ' cannot be cast to double"),
            ('SELECT CAST(? AS BIGINT) / 2 FROM m_one', [' 7 '], [['3.5']]),
            ('SELECT CAST(? AS BIGINT) % 3 FROM m_one', [' 7 '], [['1']]),
            ('SELECT CAST(? AS BIGINT) DIV 2 FROM m_one', [' 7 '], [['3']]),
            ('SELECT -CAST(? AS BIGINT) FROM m_one', [' 7 '], [['-7']]),
            ('SELECT MOD(CAST(? AS BIGINT), 3) FROM m_one', [' 7 '], [['1']]),
            ('SELECT ABS(?) || 0 FROM m_one', [' 7 '], [['1']]),
            ('SELECT (? || 0) || 0 FROM m_one', [' 7 '], [['NULL']]),
            ('SELECT IF(1 = 1, ?, 0) + 0 FROM m_one', [' 7 '], [['7.0']]),
            ('SELECT IF(1 = 1, ?, 0) % 3 FROM m_one', [' 7 '], [['1.0']]),
            ('SELECT IF(1 = 1, ?, 0) DIV 2 FROM m_one', [' 7 '], [['3']]),
            ('SELECT ? DIV 2 FROM m_one', [' 7 '], [['3']]),
            ('SELECT ? % 3 FROM m_one', [' 7 '], "ERROR string literal ' 7 ' cannot be cast to double"),
            ('SELECT -? FROM m_one', [' 7 '], "ERROR string literal ' 7 ' cannot be cast to double"),
            ('SELECT ABS(?) + 1 FROM m_one', [' 7 '], [['8.0']]),
            ('SELECT ABS(?) * 2 FROM m_one', [' 7 '], [['14.0']]),
            ('SELECT ABS(?) - 1 FROM m_one', [' 7 '], [['6.0']]),
            ('SELECT ? / ABS(2) FROM m_one', [' 7 '], [['3.5']]),
            ('SELECT ROUND(?) % 3 FROM m_one', [' 7 '], [['1.0']]),
            ('SELECT ROUND(?) DIV 2 FROM m_one', [' 7 '], [['3']]),
            ('SELECT ROUND(?) / 2 FROM m_one', [' 7 '], [['3.5']]),
            ('SELECT -ROUND(?) FROM m_one', [' 7 '], [['-7.0']]),
            ('SELECT SQRT(?) / 2 FROM m_one', [' 7 '], [['1.3228756555322954']]),
            ('SELECT POW(?, 2) DIV 2 FROM m_one', [' 7 '], [['24']]),
            ('SELECT MOD(POW(?, 2), 3) FROM m_one', [' 7 '], [['1.0']]),
            ('SELECT COALESCE(?, 0) / 2 FROM m_one', [' 7 '], [['3.5']]),
            ('SELECT COALESCE(?, 0) % 3 FROM m_one', [' 7 '], [['1.0']]),
            ('SELECT COALESCE(?, 0) DIV 2 FROM m_one', [' 7 '], [['3']]),
            ('SELECT -COALESCE(?, 0) FROM m_one', [' 7 '], [['-7.0']]),
            ('SELECT MOD(COALESCE(?, 0), 3) FROM m_one', [' 7 '], [['1.0']]),
            ('SELECT ? + 1 FROM m_one', [' 7 '], "ERROR string literal ' 7 ' cannot be cast to double"),
            ('SELECT ? / 2 FROM m_one', [' 7 '], [['3.5']]),
            ('SELECT ? * 2 FROM m_one', [' 7 '], "ERROR string literal ' 7 ' cannot be cast to double"),
            ('SELECT ? - 1 FROM m_one', [' 7 '], "ERROR string literal ' 7 ' cannot be cast to double"),
            ('SELECT ? + ABS(1) FROM m_one', [' 7 '], "ERROR string literal ' 7 ' cannot be cast to double"),
            ('SELECT ABS(1) + ? FROM m_one', [' 7 '], "ERROR string literal ' 7 ' cannot be cast to double"),
            ('SELECT MOD(?, 2) FROM m_one', [' 7 '], "ERROR string literal ' 7 ' cannot be cast to double"),
            ('SELECT 7 % ? FROM m_one', [' 7 '], "ERROR string literal ' 7 ' cannot be cast to double"),
            ('SELECT 7 DIV ? FROM m_one', [' 7 '], [['1']]),
            ('SELECT 7 / ? FROM m_one', [' 7 '], [['1.0']]),
            ('SELECT ? % ABS(2) FROM m_one', [' 7 '], "ERROR string literal ' 7 ' cannot be cast to double"),
            ('SELECT ? DIV ABS(2) FROM m_one', [' 7 '], [['3']]),
            ('SELECT ABS(7) % ? FROM m_one', [' 7 '], "ERROR string literal ' 7 ' cannot be cast to double"),
            ('SELECT ABS(7) DIV ? FROM m_one', [' 7 '], [['1']]),
            ("SELECT CASE WHEN ? = 'x' THEN 7 ELSE 0 END % 3 FROM m_one", [' 7 '], [['0']]),
            ('SELECT IF(1 = 1, 7, ?) % 3 FROM m_one', [' 7 '], [['1.0']]),
            ('SELECT ? = 1 FROM m_one', [' 7 '], [['0']]),
            ('SELECT ? > 0 FROM m_one', [' 7 '], [['1']]),
            ('SELECT ABS(?) = 1 FROM m_one', [' 7 '], [['0']]),
            ('SELECT ? || 0 FROM m_one', [' 7 '], [['NULL']]),
            ('SELECT LOWER(?) || 0 FROM m_one', [' 7 '], [['NULL']]),
            ("SELECT CONCAT(?, '') + 1 FROM m_one", [' 7 '], [['8.0']]),
            ("SELECT -CONCAT(?, '') FROM m_one", [' 7 '], [['-7.0']]),
            ('SELECT CAST(? AS DATE) DIV 7 FROM m_one', [' 7 '], [['NULL']]),
            ('SELECT ABS(CAST(? AS DATE)) FROM m_one', [' 7 '], [['NULL']]),
            ('SELECT -CAST(? AS DATE) FROM m_one', [' 7 '], [['NULL']]),
            ('SELECT CAST(? AS DATE) % 7 FROM m_one', [' 7 '], [['NULL']]),
            ('SELECT DATE_ADD(?, INTERVAL 1 DAY) FROM m_one', [' 7 '], [['NULL']]),
            ('SELECT ABS(DATE_ADD(?, INTERVAL 1 DAY)) FROM m_one', [' 7 '], [['NULL']]),
            ('SELECT ? + INTERVAL 1 DAY FROM m_one', [' 7 '], [['NULL']]),
            ('SELECT ABS(?) / 2 FROM m_one', ['1.5'], [['0.75']]),
            ('SELECT ABS(?) % 3 FROM m_one', ['1.5'], [['1.5']]),
            ('SELECT ABS(?) DIV 2 FROM m_one', ['1.5'], [['0']]),
            ('SELECT -ABS(?) FROM m_one', ['1.5'], [['-1.5']]),
            ('SELECT MOD(ABS(?), 3) FROM m_one', ['1.5'], [['1.5']]),
            ('SELECT (? + 1) / 2 FROM m_one', ['1.5'], [['1.25']]),
            ('SELECT (? + 1) % 3 FROM m_one', ['1.5'], [['2.5']]),
            ('SELECT (? + 1) DIV 2 FROM m_one', ['1.5'], [['1']]),
            ('SELECT -(? + 1) FROM m_one', ['1.5'], [['-2.5']]),
            ('SELECT ((? + 1) * 2) % 3 FROM m_one', ['1.5'], [['2.0']]),
            ('SELECT CAST(? AS BIGINT) / 2 FROM m_one', ['1.5'], [['0.5']]),
            ('SELECT CAST(? AS BIGINT) % 3 FROM m_one', ['1.5'], [['1']]),
            ('SELECT CAST(? AS BIGINT) DIV 2 FROM m_one', ['1.5'], [['0']]),
            ('SELECT -CAST(? AS BIGINT) FROM m_one', ['1.5'], [['-1']]),
            ('SELECT MOD(CAST(? AS BIGINT), 3) FROM m_one', ['1.5'], [['1']]),
            ('SELECT ABS(?) || 0 FROM m_one', ['1.5'], [['1']]),
            ('SELECT (? || 0) || 0 FROM m_one', ['1.5'], [['NULL']]),
            ('SELECT IF(1 = 1, ?, 0) + 0 FROM m_one', ['1.5'], [['1.5']]),
            ('SELECT IF(1 = 1, ?, 0) % 3 FROM m_one', ['1.5'], [['1.5']]),
            ('SELECT IF(1 = 1, ?, 0) DIV 2 FROM m_one', ['1.5'], [['0']]),
            ('SELECT ? DIV 2 FROM m_one', ['1.5'], [['0']]),
            ('SELECT ? % 3 FROM m_one', ['1.5'], [['1.5']]),
            ('SELECT -? FROM m_one', ['1.5'], [['-1.5']]),
            ('SELECT ABS(?) + 1 FROM m_one', ['1.5'], [['2.5']]),
            ('SELECT ABS(?) * 2 FROM m_one', ['1.5'], [['3.0']]),
            ('SELECT ABS(?) - 1 FROM m_one', ['1.5'], [['0.5']]),
            ('SELECT ? / ABS(2) FROM m_one', ['1.5'], [['0.75']]),
            ('SELECT ROUND(?) % 3 FROM m_one', ['1.5'], [['2']]),
            ('SELECT ROUND(?) DIV 2 FROM m_one', ['1.5'], [['1']]),
            ('SELECT ROUND(?) / 2 FROM m_one', ['1.5'], [['1.0000']]),
            ('SELECT -ROUND(?) FROM m_one', ['1.5'], [['-2']]),
            ('SELECT SQRT(?) / 2 FROM m_one', ['1.5'], [['0.6123724356957945']]),
            ('SELECT POW(?, 2) DIV 2 FROM m_one', ['1.5'], [['1']]),
            ('SELECT MOD(POW(?, 2), 3) FROM m_one', ['1.5'], [['2.25']]),
            ('SELECT COALESCE(?, 0) / 2 FROM m_one', ['1.5'], [['0.75']]),
            ('SELECT COALESCE(?, 0) % 3 FROM m_one', ['1.5'], [['1.5']]),
            ('SELECT COALESCE(?, 0) DIV 2 FROM m_one', ['1.5'], [['0']]),
            ('SELECT -COALESCE(?, 0) FROM m_one', ['1.5'], [['-1.5']]),
            ('SELECT MOD(COALESCE(?, 0), 3) FROM m_one', ['1.5'], [['1.5']]),
            ('SELECT ? + 1 FROM m_one', ['1.5'], [['2.5']]),
            ('SELECT ? / 2 FROM m_one', ['1.5'], [['0.75']]),
            ('SELECT ? * 2 FROM m_one', ['1.5'], [['3.0']]),
            ('SELECT ? - 1 FROM m_one', ['1.5'], [['0.5']]),
            ('SELECT ? + ABS(1) FROM m_one', ['1.5'], [['2.5']]),
            ('SELECT ABS(1) + ? FROM m_one', ['1.5'], [['2.5']]),
            ('SELECT MOD(?, 2) FROM m_one', ['1.5'], [['1.5']]),
            ('SELECT 7 % ? FROM m_one', ['1.5'], [['1.0']]),
            ('SELECT 7 DIV ? FROM m_one', ['1.5'], [['7']]),
            ('SELECT 7 / ? FROM m_one', ['1.5'], [['4.666666666666667']]),
            ('SELECT ? % ABS(2) FROM m_one', ['1.5'], [['1.5']]),
            ('SELECT ? DIV ABS(2) FROM m_one', ['1.5'], [['0']]),
            ('SELECT ABS(7) % ? FROM m_one', ['1.5'], [['1.0']]),
            ('SELECT ABS(7) DIV ? FROM m_one', ['1.5'], [['7']]),
            ("SELECT CASE WHEN ? = 'x' THEN 7 ELSE 0 END % 3 FROM m_one", ['1.5'], [['0']]),
            ('SELECT IF(1 = 1, 7, ?) % 3 FROM m_one', ['1.5'], [['1.0']]),
            ('SELECT ? = 1 FROM m_one', ['1.5'], [['0']]),
            ('SELECT ? > 0 FROM m_one', ['1.5'], [['1']]),
            ('SELECT ABS(?) = 1 FROM m_one', ['1.5'], [['0']]),
            ('SELECT ? || 0 FROM m_one', ['1.5'], [['NULL']]),
            ('SELECT LOWER(?) || 0 FROM m_one', ['1.5'], [['NULL']]),
            ("SELECT CONCAT(?, '') + 1 FROM m_one", ['1.5'], [['2.5']]),
            ("SELECT -CONCAT(?, '') FROM m_one", ['1.5'], [['-1.5']]),
            ('SELECT CAST(? AS DATE) DIV 7 FROM m_one', ['1.5'], [['NULL']]),
            ('SELECT ABS(CAST(? AS DATE)) FROM m_one', ['1.5'], [['NULL']]),
            ('SELECT -CAST(? AS DATE) FROM m_one', ['1.5'], [['NULL']]),
            ('SELECT CAST(? AS DATE) % 7 FROM m_one', ['1.5'], [['NULL']]),
            ('SELECT DATE_ADD(?, INTERVAL 1 DAY) FROM m_one', ['1.5'], [['NULL']]),
            ('SELECT ABS(DATE_ADD(?, INTERVAL 1 DAY)) FROM m_one', ['1.5'], [['NULL']]),
            ('SELECT ? + INTERVAL 1 DAY FROM m_one', ['1.5'], [['NULL']]),
            ('SELECT ABS(?) / 2 FROM m_one', ['inf'], [['inf']]),
            ('SELECT ABS(?) % 3 FROM m_one', ['inf'], [['nan']]),
            ('SELECT ABS(?) DIV 2 FROM m_one', ['inf'], [['NULL']]),
            ('SELECT -ABS(?) FROM m_one', ['inf'], [['-inf']]),
            ('SELECT MOD(ABS(?), 3) FROM m_one', ['inf'], [['nan']]),
            ('SELECT (? + 1) / 2 FROM m_one', ['inf'], "ERROR string literal 'inf' cannot be cast to double"),
            ('SELECT (? + 1) % 3 FROM m_one', ['inf'], "ERROR string literal 'inf' cannot be cast to double"),
            ('SELECT (? + 1) DIV 2 FROM m_one', ['inf'], "ERROR string literal 'inf' cannot be cast to double"),
            ('SELECT -(? + 1) FROM m_one', ['inf'], "ERROR string literal 'inf' cannot be cast to double"),
            ('SELECT ((? + 1) * 2) % 3 FROM m_one', ['inf'], "ERROR string literal 'inf' cannot be cast to double"),
            ('SELECT CAST(? AS BIGINT) / 2 FROM m_one', ['inf'], [['NULL']]),
            ('SELECT CAST(? AS BIGINT) % 3 FROM m_one', ['inf'], [['NULL']]),
            ('SELECT CAST(? AS BIGINT) DIV 2 FROM m_one', ['inf'], [['NULL']]),
            ('SELECT -CAST(? AS BIGINT) FROM m_one', ['inf'], [['NULL']]),
            ('SELECT MOD(CAST(? AS BIGINT), 3) FROM m_one', ['inf'], [['NULL']]),
            ('SELECT ABS(?) || 0 FROM m_one', ['inf'], [['1']]),
            ('SELECT (? || 0) || 0 FROM m_one', ['inf'], [['NULL']]),
            ('SELECT IF(1 = 1, ?, 0) + 0 FROM m_one', ['inf'], [['inf']]),
            ('SELECT IF(1 = 1, ?, 0) % 3 FROM m_one', ['inf'], [['nan']]),
            ('SELECT IF(1 = 1, ?, 0) DIV 2 FROM m_one', ['inf'], [['NULL']]),
            ('SELECT ? DIV 2 FROM m_one', ['inf'], [['NULL']]),
            ('SELECT ? % 3 FROM m_one', ['inf'], "ERROR string literal 'inf' cannot be cast to double"),
            ('SELECT -? FROM m_one', ['inf'], "ERROR string literal 'inf' cannot be cast to double"),
            ('SELECT ABS(?) + 1 FROM m_one', ['inf'], [['inf']]),
            ('SELECT ABS(?) * 2 FROM m_one', ['inf'], [['inf']]),
            ('SELECT ABS(?) - 1 FROM m_one', ['inf'], [['inf']]),
            ('SELECT ? / ABS(2) FROM m_one', ['inf'], [['inf']]),
            ('SELECT ROUND(?) % 3 FROM m_one', ['inf'], [['NULL']]),
            ('SELECT ROUND(?) DIV 2 FROM m_one', ['inf'], [['NULL']]),
            ('SELECT ROUND(?) / 2 FROM m_one', ['inf'], [['NULL']]),
            ('SELECT -ROUND(?) FROM m_one', ['inf'], [['NULL']]),
            ('SELECT SQRT(?) / 2 FROM m_one', ['inf'], [['inf']]),
            ('SELECT POW(?, 2) DIV 2 FROM m_one', ['inf'], [['NULL']]),
            ('SELECT MOD(POW(?, 2), 3) FROM m_one', ['inf'], [['nan']]),
            ('SELECT COALESCE(?, 0) / 2 FROM m_one', ['inf'], [['inf']]),
            ('SELECT COALESCE(?, 0) % 3 FROM m_one', ['inf'], [['nan']]),
            ('SELECT COALESCE(?, 0) DIV 2 FROM m_one', ['inf'], [['NULL']]),
            ('SELECT -COALESCE(?, 0) FROM m_one', ['inf'], [['-inf']]),
            ('SELECT MOD(COALESCE(?, 0), 3) FROM m_one', ['inf'], [['nan']]),
            ('SELECT ? + 1 FROM m_one', ['inf'], "ERROR string literal 'inf' cannot be cast to double"),
            ('SELECT ? / 2 FROM m_one', ['inf'], [['inf']]),
            ('SELECT ? * 2 FROM m_one', ['inf'], "ERROR string literal 'inf' cannot be cast to double"),
            ('SELECT ? - 1 FROM m_one', ['inf'], "ERROR string literal 'inf' cannot be cast to double"),
            ('SELECT ? + ABS(1) FROM m_one', ['inf'], "ERROR string literal 'inf' cannot be cast to double"),
            ('SELECT ABS(1) + ? FROM m_one', ['inf'], "ERROR string literal 'inf' cannot be cast to double"),
            ('SELECT MOD(?, 2) FROM m_one', ['inf'], "ERROR string literal 'inf' cannot be cast to double"),
            ('SELECT 7 % ? FROM m_one', ['inf'], "ERROR string literal 'inf' cannot be cast to double"),
            ('SELECT 7 DIV ? FROM m_one', ['inf'], [['NULL']]),
            ('SELECT 7 / ? FROM m_one', ['inf'], [['0.0']]),
            ('SELECT ? % ABS(2) FROM m_one', ['inf'], "ERROR string literal 'inf' cannot be cast to double"),
            ('SELECT ? DIV ABS(2) FROM m_one', ['inf'], [['NULL']]),
            ('SELECT ABS(7) % ? FROM m_one', ['inf'], "ERROR string literal 'inf' cannot be cast to double"),
            ('SELECT ABS(7) DIV ? FROM m_one', ['inf'], [['NULL']]),
            ("SELECT CASE WHEN ? = 'x' THEN 7 ELSE 0 END % 3 FROM m_one", ['inf'], [['0']]),
            ('SELECT IF(1 = 1, 7, ?) % 3 FROM m_one', ['inf'], [['1.0']]),
            ('SELECT ? = 1 FROM m_one', ['inf'], [['NULL']]),
            ('SELECT ? > 0 FROM m_one', ['inf'], [['NULL']]),
            ('SELECT ABS(?) = 1 FROM m_one', ['inf'], [['0']]),
            ('SELECT ? || 0 FROM m_one', ['inf'], [['NULL']]),
            ('SELECT LOWER(?) || 0 FROM m_one', ['inf'], [['NULL']]),
            ("SELECT CONCAT(?, '') + 1 FROM m_one", ['inf'], [['inf']]),
            ("SELECT -CONCAT(?, '') FROM m_one", ['inf'], [['-inf']]),
            ('SELECT CAST(? AS DATE) DIV 7 FROM m_one', ['inf'], [['NULL']]),
            ('SELECT ABS(CAST(? AS DATE)) FROM m_one', ['inf'], [['NULL']]),
            ('SELECT -CAST(? AS DATE) FROM m_one', ['inf'], [['NULL']]),
            ('SELECT CAST(? AS DATE) % 7 FROM m_one', ['inf'], [['NULL']]),
            ('SELECT DATE_ADD(?, INTERVAL 1 DAY) FROM m_one', ['inf'], [['NULL']]),
            ('SELECT ABS(DATE_ADD(?, INTERVAL 1 DAY)) FROM m_one', ['inf'], [['NULL']]),
            ('SELECT ? + INTERVAL 1 DAY FROM m_one', ['inf'], [['NULL']]),
            ('SELECT ABS(?) / 2 FROM m_one', ['1e2'], [['50.0']]),
            ('SELECT ABS(?) % 3 FROM m_one', ['1e2'], [['1.0']]),
            ('SELECT ABS(?) DIV 2 FROM m_one', ['1e2'], [['50']]),
            ('SELECT -ABS(?) FROM m_one', ['1e2'], [['-100.0']]),
            ('SELECT MOD(ABS(?), 3) FROM m_one', ['1e2'], [['1.0']]),
            ('SELECT (? + 1) / 2 FROM m_one', ['1e2'], [['50.5']]),
            ('SELECT (? + 1) % 3 FROM m_one', ['1e2'], [['2.0']]),
            ('SELECT (? + 1) DIV 2 FROM m_one', ['1e2'], [['50']]),
            ('SELECT -(? + 1) FROM m_one', ['1e2'], [['-101.0']]),
            ('SELECT ((? + 1) * 2) % 3 FROM m_one', ['1e2'], [['1.0']]),
            ('SELECT CAST(? AS BIGINT) / 2 FROM m_one', ['1e2'], [['NULL']]),
            ('SELECT CAST(? AS BIGINT) % 3 FROM m_one', ['1e2'], [['NULL']]),
            ('SELECT CAST(? AS BIGINT) DIV 2 FROM m_one', ['1e2'], [['NULL']]),
            ('SELECT -CAST(? AS BIGINT) FROM m_one', ['1e2'], [['NULL']]),
            ('SELECT MOD(CAST(? AS BIGINT), 3) FROM m_one', ['1e2'], [['NULL']]),
            ('SELECT ABS(?) || 0 FROM m_one', ['1e2'], [['1']]),
            ('SELECT (? || 0) || 0 FROM m_one', ['1e2'], [['NULL']]),
            ('SELECT IF(1 = 1, ?, 0) + 0 FROM m_one', ['1e2'], [['100.0']]),
            ('SELECT IF(1 = 1, ?, 0) % 3 FROM m_one', ['1e2'], [['1.0']]),
            ('SELECT IF(1 = 1, ?, 0) DIV 2 FROM m_one', ['1e2'], [['50']]),
            ('SELECT ? DIV 2 FROM m_one', ['1e2'], [['50']]),
            ('SELECT ? % 3 FROM m_one', ['1e2'], [['1.0']]),
            ('SELECT -? FROM m_one', ['1e2'], [['-100.0']]),
            ('SELECT ABS(?) + 1 FROM m_one', ['1e2'], [['101.0']]),
            ('SELECT ABS(?) * 2 FROM m_one', ['1e2'], [['200.0']]),
            ('SELECT ABS(?) - 1 FROM m_one', ['1e2'], [['99.0']]),
            ('SELECT ? / ABS(2) FROM m_one', ['1e2'], [['50.0']]),
            ('SELECT ROUND(?) % 3 FROM m_one', ['1e2'], [['1.0']]),
            ('SELECT ROUND(?) DIV 2 FROM m_one', ['1e2'], [['50']]),
            ('SELECT ROUND(?) / 2 FROM m_one', ['1e2'], [['50.0']]),
            ('SELECT -ROUND(?) FROM m_one', ['1e2'], [['-100.0']]),
            ('SELECT SQRT(?) / 2 FROM m_one', ['1e2'], [['5.0']]),
            ('SELECT POW(?, 2) DIV 2 FROM m_one', ['1e2'], [['5000']]),
            ('SELECT MOD(POW(?, 2), 3) FROM m_one', ['1e2'], [['1.0']]),
            ('SELECT COALESCE(?, 0) / 2 FROM m_one', ['1e2'], [['50.0']]),
            ('SELECT COALESCE(?, 0) % 3 FROM m_one', ['1e2'], [['1.0']]),
            ('SELECT COALESCE(?, 0) DIV 2 FROM m_one', ['1e2'], [['50']]),
            ('SELECT -COALESCE(?, 0) FROM m_one', ['1e2'], [['-100.0']]),
            ('SELECT MOD(COALESCE(?, 0), 3) FROM m_one', ['1e2'], [['1.0']]),
            ('SELECT ? + 1 FROM m_one', ['1e2'], [['101.0']]),
            ('SELECT ? / 2 FROM m_one', ['1e2'], [['50.0']]),
            ('SELECT ? * 2 FROM m_one', ['1e2'], [['200.0']]),
            ('SELECT ? - 1 FROM m_one', ['1e2'], [['99.0']]),
            ('SELECT ? + ABS(1) FROM m_one', ['1e2'], [['101.0']]),
            ('SELECT ABS(1) + ? FROM m_one', ['1e2'], [['101.0']]),
            ('SELECT MOD(?, 2) FROM m_one', ['1e2'], [['0.0']]),
            ('SELECT 7 % ? FROM m_one', ['1e2'], [['7.0']]),
            ('SELECT 7 DIV ? FROM m_one', ['1e2'], [['0']]),
            ('SELECT 7 / ? FROM m_one', ['1e2'], [['0.07']]),
            ('SELECT ? % ABS(2) FROM m_one', ['1e2'], [['0.0']]),
            ('SELECT ? DIV ABS(2) FROM m_one', ['1e2'], [['50']]),
            ('SELECT ABS(7) % ? FROM m_one', ['1e2'], [['7.0']]),
            ('SELECT ABS(7) DIV ? FROM m_one', ['1e2'], [['0']]),
            ("SELECT CASE WHEN ? = 'x' THEN 7 ELSE 0 END % 3 FROM m_one", ['1e2'], [['0']]),
            ('SELECT IF(1 = 1, 7, ?) % 3 FROM m_one', ['1e2'], [['1.0']]),
            ('SELECT ? = 1 FROM m_one', ['1e2'], [['0']]),
            ('SELECT ? > 0 FROM m_one', ['1e2'], [['1']]),
            ('SELECT ABS(?) = 1 FROM m_one', ['1e2'], [['0']]),
            ('SELECT ? || 0 FROM m_one', ['1e2'], [['NULL']]),
            ('SELECT LOWER(?) || 0 FROM m_one', ['1e2'], [['NULL']]),
            ("SELECT CONCAT(?, '') + 1 FROM m_one", ['1e2'], [['101.0']]),
            ("SELECT -CONCAT(?, '') FROM m_one", ['1e2'], [['-100.0']]),
            ('SELECT CAST(? AS DATE) DIV 7 FROM m_one', ['1e2'], [['NULL']]),
            ('SELECT ABS(CAST(? AS DATE)) FROM m_one', ['1e2'], [['NULL']]),
            ('SELECT -CAST(? AS DATE) FROM m_one', ['1e2'], [['NULL']]),
            ('SELECT CAST(? AS DATE) % 7 FROM m_one', ['1e2'], [['NULL']]),
            ('SELECT DATE_ADD(?, INTERVAL 1 DAY) FROM m_one', ['1e2'], [['NULL']]),
            ('SELECT ABS(DATE_ADD(?, INTERVAL 1 DAY)) FROM m_one', ['1e2'], [['NULL']]),
            ('SELECT ? + INTERVAL 1 DAY FROM m_one', ['1e2'], [['NULL']]),
            ('SELECT ABS(?) / 2 FROM m_one', ['9007199254740993'], [['4503599627370496.0']]),
            ('SELECT ABS(?) % 3 FROM m_one', ['9007199254740993'], [['2.0']]),
            ('SELECT ABS(?) DIV 2 FROM m_one', ['9007199254740993'], [['4503599627370496']]),
            ('SELECT -ABS(?) FROM m_one', ['9007199254740993'], [['-9007199254740992.0']]),
            ('SELECT MOD(ABS(?), 3) FROM m_one', ['9007199254740993'], [['2.0']]),
            ('SELECT (? + 1) / 2 FROM m_one', ['9007199254740993'], [['4503599627370497.0']]),
            ('SELECT (? + 1) % 3 FROM m_one', ['9007199254740993'], [['1']]),
            ('SELECT (? + 1) DIV 2 FROM m_one', ['9007199254740993'], [['4503599627370497']]),
            ('SELECT -(? + 1) FROM m_one', ['9007199254740993'], [['-9007199254740994']]),
            ('SELECT ((? + 1) * 2) % 3 FROM m_one', ['9007199254740993'], [['2']]),
            ('SELECT CAST(? AS BIGINT) / 2 FROM m_one', ['9007199254740993'], [['4503599627370496.0']]),
            ('SELECT CAST(? AS BIGINT) % 3 FROM m_one', ['9007199254740993'], [['0']]),
            ('SELECT CAST(? AS BIGINT) DIV 2 FROM m_one', ['9007199254740993'], [['4503599627370496']]),
            ('SELECT -CAST(? AS BIGINT) FROM m_one', ['9007199254740993'], [['-9007199254740993']]),
            ('SELECT MOD(CAST(? AS BIGINT), 3) FROM m_one', ['9007199254740993'], [['0']]),
            ('SELECT ABS(?) || 0 FROM m_one', ['9007199254740993'], [['1']]),
            ('SELECT (? || 0) || 0 FROM m_one', ['9007199254740993'], [['NULL']]),
            ('SELECT IF(1 = 1, ?, 0) + 0 FROM m_one', ['9007199254740993'], [['9007199254740992.0']]),
            ('SELECT IF(1 = 1, ?, 0) % 3 FROM m_one', ['9007199254740993'], [['2.0']]),
            ('SELECT IF(1 = 1, ?, 0) DIV 2 FROM m_one', ['9007199254740993'], [['4503599627370496']]),
            ('SELECT ? DIV 2 FROM m_one', ['9007199254740993'], [['4503599627370496']]),
            ('SELECT ? % 3 FROM m_one', ['9007199254740993'], [['0']]),
            ('SELECT -? FROM m_one', ['9007199254740993'], [['-9007199254740993']]),
            ('SELECT ABS(?) + 1 FROM m_one', ['9007199254740993'], [['9007199254740992.0']]),
            ('SELECT ABS(?) * 2 FROM m_one', ['9007199254740993'], [['1.8014398509481984e+16']]),
            ('SELECT ABS(?) - 1 FROM m_one', ['9007199254740993'], [['9007199254740991.0']]),
            ('SELECT ? / ABS(2) FROM m_one', ['9007199254740993'], [['4503599627370496.0']]),
            ('SELECT ROUND(?) % 3 FROM m_one', ['9007199254740993'], [['0']]),
            ('SELECT ROUND(?) DIV 2 FROM m_one', ['9007199254740993'], [['4503599627370496']]),
            ('SELECT ROUND(?) / 2 FROM m_one', ['9007199254740993'], [['4503599627370496.5000']]),
            ('SELECT -ROUND(?) FROM m_one', ['9007199254740993'], [['-9007199254740993']]),
            ('SELECT SQRT(?) / 2 FROM m_one', ['9007199254740993'], [['47453132.81212578']]),
            ('SELECT POW(?, 2) DIV 2 FROM m_one', ['9007199254740993'], [['NULL']]),
            ('SELECT MOD(POW(?, 2), 3) FROM m_one', ['9007199254740993'], [['1.0']]),
            ('SELECT COALESCE(?, 0) / 2 FROM m_one', ['9007199254740993'], [['0.0']]),
            ('SELECT COALESCE(?, 0) % 3 FROM m_one', ['9007199254740993'], [['0']]),
            ('SELECT COALESCE(?, 0) DIV 2 FROM m_one', ['9007199254740993'], [['0']]),
            ('SELECT -COALESCE(?, 0) FROM m_one', ['9007199254740993'], [['0']]),
            ('SELECT MOD(COALESCE(?, 0), 3) FROM m_one', ['9007199254740993'], [['0']]),
            ('SELECT ? + 1 FROM m_one', ['9007199254740993'], [['9007199254740994']]),
            ('SELECT ? / 2 FROM m_one', ['9007199254740993'], [['4503599627370496.0']]),
            ('SELECT ? * 2 FROM m_one', ['9007199254740993'], [['18014398509481986']]),
            ('SELECT ? - 1 FROM m_one', ['9007199254740993'], [['9007199254740992']]),
            ('SELECT ? + ABS(1) FROM m_one', ['9007199254740993'], [['9007199254740994']]),
            ('SELECT ABS(1) + ? FROM m_one', ['9007199254740993'], [['9007199254740994']]),
            ('SELECT MOD(?, 2) FROM m_one', ['9007199254740993'], [['1']]),
            ('SELECT 7 % ? FROM m_one', ['9007199254740993'], [['7']]),
            ('SELECT 7 DIV ? FROM m_one', ['9007199254740993'], [['0']]),
            ('SELECT 7 / ? FROM m_one', ['9007199254740993'], [['7.771561172376096e-16']]),
            ('SELECT ? % ABS(2) FROM m_one', ['9007199254740993'], [['1']]),
            ('SELECT ? DIV ABS(2) FROM m_one', ['9007199254740993'], [['4503599627370496']]),
            ('SELECT ABS(7) % ? FROM m_one', ['9007199254740993'], [['7']]),
            ('SELECT ABS(7) DIV ? FROM m_one', ['9007199254740993'], [['0']]),
            ("SELECT CASE WHEN ? = 'x' THEN 7 ELSE 0 END % 3 FROM m_one", ['9007199254740993'], [['0']]),
            ('SELECT IF(1 = 1, 7, ?) % 3 FROM m_one', ['9007199254740993'], [['1.0']]),
            ('SELECT ? = 1 FROM m_one', ['9007199254740993'], [['0']]),
            ('SELECT ? > 0 FROM m_one', ['9007199254740993'], [['1']]),
            ('SELECT ABS(?) = 1 FROM m_one', ['9007199254740993'], [['0']]),
            ('SELECT ? || 0 FROM m_one', ['9007199254740993'], [['NULL']]),
            ('SELECT LOWER(?) || 0 FROM m_one', ['9007199254740993'], [['NULL']]),
            ("SELECT CONCAT(?, '') + 1 FROM m_one", ['9007199254740993'], [['9007199254740992.0']]),
            ("SELECT -CONCAT(?, '') FROM m_one", ['9007199254740993'], [['-9007199254740992.0']]),
            ('SELECT CAST(? AS DATE) DIV 7 FROM m_one', ['9007199254740993'], [['NULL']]),
            ('SELECT ABS(CAST(? AS DATE)) FROM m_one', ['9007199254740993'], [['NULL']]),
            ('SELECT -CAST(? AS DATE) FROM m_one', ['9007199254740993'], [['NULL']]),
            ('SELECT CAST(? AS DATE) % 7 FROM m_one', ['9007199254740993'], [['NULL']]),
            ('SELECT DATE_ADD(?, INTERVAL 1 DAY) FROM m_one', ['9007199254740993'], [['NULL']]),
            ('SELECT ABS(DATE_ADD(?, INTERVAL 1 DAY)) FROM m_one', ['9007199254740993'], [['NULL']]),
            ('SELECT ? + INTERVAL 1 DAY FROM m_one', ['9007199254740993'], [['NULL']]),
            ('SELECT ABS(?) / 2 FROM m_one', [''], [['NULL']]),
            ('SELECT ABS(?) % 3 FROM m_one', [''], [['NULL']]),
            ('SELECT ABS(?) DIV 2 FROM m_one', [''], [['NULL']]),
            ('SELECT -ABS(?) FROM m_one', [''], [['NULL']]),
            ('SELECT MOD(ABS(?), 3) FROM m_one', [''], [['NULL']]),
            ('SELECT (? + 1) / 2 FROM m_one', [''], "ERROR string literal '' cannot be cast to double"),
            ('SELECT (? + 1) % 3 FROM m_one', [''], "ERROR string literal '' cannot be cast to double"),
            ('SELECT (? + 1) DIV 2 FROM m_one', [''], "ERROR string literal '' cannot be cast to double"),
            ('SELECT -(? + 1) FROM m_one', [''], "ERROR string literal '' cannot be cast to double"),
            ('SELECT ((? + 1) * 2) % 3 FROM m_one', [''], "ERROR string literal '' cannot be cast to double"),
            ('SELECT CAST(? AS BIGINT) / 2 FROM m_one', [''], [['NULL']]),
            ('SELECT CAST(? AS BIGINT) % 3 FROM m_one', [''], [['NULL']]),
            ('SELECT CAST(? AS BIGINT) DIV 2 FROM m_one', [''], [['NULL']]),
            ('SELECT -CAST(? AS BIGINT) FROM m_one', [''], [['NULL']]),
            ('SELECT MOD(CAST(? AS BIGINT), 3) FROM m_one', [''], [['NULL']]),
            ('SELECT ABS(?) || 0 FROM m_one', [''], [['NULL']]),
            ('SELECT (? || 0) || 0 FROM m_one', [''], [['NULL']]),
            ('SELECT IF(1 = 1, ?, 0) + 0 FROM m_one', [''], [['NULL']]),
            ('SELECT IF(1 = 1, ?, 0) % 3 FROM m_one', [''], [['NULL']]),
            ('SELECT IF(1 = 1, ?, 0) DIV 2 FROM m_one', [''], [['NULL']]),
            ('SELECT ? DIV 2 FROM m_one', [''], [['NULL']]),
            ('SELECT ? % 3 FROM m_one', [''], "ERROR string literal '' cannot be cast to double"),
            ('SELECT -? FROM m_one', [''], "ERROR string literal '' cannot be cast to double"),
            ('SELECT ABS(?) + 1 FROM m_one', [''], [['NULL']]),
            ('SELECT ABS(?) * 2 FROM m_one', [''], [['NULL']]),
            ('SELECT ABS(?) - 1 FROM m_one', [''], [['NULL']]),
            ('SELECT ? / ABS(2) FROM m_one', [''], [['NULL']]),
            ('SELECT ROUND(?) % 3 FROM m_one', [''], [['NULL']]),
            ('SELECT ROUND(?) DIV 2 FROM m_one', [''], [['NULL']]),
            ('SELECT ROUND(?) / 2 FROM m_one', [''], [['NULL']]),
            ('SELECT -ROUND(?) FROM m_one', [''], [['NULL']]),
            ('SELECT SQRT(?) / 2 FROM m_one', [''], [['NULL']]),
            ('SELECT POW(?, 2) DIV 2 FROM m_one', [''], [['NULL']]),
            ('SELECT MOD(POW(?, 2), 3) FROM m_one', [''], [['NULL']]),
            ('SELECT COALESCE(?, 0) / 2 FROM m_one', [''], [['NULL']]),
            ('SELECT COALESCE(?, 0) % 3 FROM m_one', [''], [['NULL']]),
            ('SELECT COALESCE(?, 0) DIV 2 FROM m_one', [''], [['NULL']]),
            ('SELECT -COALESCE(?, 0) FROM m_one', [''], [['NULL']]),
            ('SELECT MOD(COALESCE(?, 0), 3) FROM m_one', [''], [['NULL']]),
            ('SELECT ? + 1 FROM m_one', [''], "ERROR string literal '' cannot be cast to double"),
            ('SELECT ? / 2 FROM m_one', [''], [['NULL']]),
            ('SELECT ? * 2 FROM m_one', [''], "ERROR string literal '' cannot be cast to double"),
            ('SELECT ? - 1 FROM m_one', [''], "ERROR string literal '' cannot be cast to double"),
            ('SELECT ? + ABS(1) FROM m_one', [''], "ERROR string literal '' cannot be cast to double"),
            ('SELECT ABS(1) + ? FROM m_one', [''], "ERROR string literal '' cannot be cast to double"),
            ('SELECT MOD(?, 2) FROM m_one', [''], "ERROR string literal '' cannot be cast to double"),
            ('SELECT 7 % ? FROM m_one', [''], "ERROR string literal '' cannot be cast to double"),
            ('SELECT 7 DIV ? FROM m_one', [''], [['NULL']]),
            ('SELECT 7 / ? FROM m_one', [''], [['NULL']]),
            ('SELECT ? % ABS(2) FROM m_one', [''], "ERROR string literal '' cannot be cast to double"),
            ('SELECT ? DIV ABS(2) FROM m_one', [''], [['NULL']]),
            ('SELECT ABS(7) % ? FROM m_one', [''], "ERROR string literal '' cannot be cast to double"),
            ('SELECT ABS(7) DIV ? FROM m_one', [''], [['NULL']]),
            ("SELECT CASE WHEN ? = 'x' THEN 7 ELSE 0 END % 3 FROM m_one", [''], [['0']]),
            ('SELECT IF(1 = 1, 7, ?) % 3 FROM m_one', [''], [['1.0']]),
            ('SELECT ? = 1 FROM m_one', [''], [['NULL']]),
            ('SELECT ? > 0 FROM m_one', [''], [['NULL']]),
            ('SELECT ABS(?) = 1 FROM m_one', [''], [['NULL']]),
            ('SELECT ? || 0 FROM m_one', [''], [['NULL']]),
            ('SELECT LOWER(?) || 0 FROM m_one', [''], [['NULL']]),
            ("SELECT CONCAT(?, '') + 1 FROM m_one", [''], [['NULL']]),
            ("SELECT -CONCAT(?, '') FROM m_one", [''], [['NULL']]),
            ('SELECT CAST(? AS DATE) DIV 7 FROM m_one', [''], [['NULL']]),
            ('SELECT ABS(CAST(? AS DATE)) FROM m_one', [''], [['NULL']]),
            ('SELECT -CAST(? AS DATE) FROM m_one', [''], [['NULL']]),
            ('SELECT CAST(? AS DATE) % 7 FROM m_one', [''], [['NULL']]),
            ('SELECT DATE_ADD(?, INTERVAL 1 DAY) FROM m_one', [''], [['NULL']]),
            ('SELECT ABS(DATE_ADD(?, INTERVAL 1 DAY)) FROM m_one', [''], [['NULL']]),
            ('SELECT ? + INTERVAL 1 DAY FROM m_one', [''], [['NULL']]),
            ('SELECT ABS(?) / 2 FROM m_one', ['true'], [['NULL']]),
            ('SELECT ABS(?) % 3 FROM m_one', ['true'], [['NULL']]),
            ('SELECT ABS(?) DIV 2 FROM m_one', ['true'], [['NULL']]),
            ('SELECT -ABS(?) FROM m_one', ['true'], [['NULL']]),
            ('SELECT MOD(ABS(?), 3) FROM m_one', ['true'], [['NULL']]),
            ('SELECT (? + 1) / 2 FROM m_one', ['true'], "ERROR string literal 'true' cannot be cast to double"),
            ('SELECT (? + 1) % 3 FROM m_one', ['true'], "ERROR string literal 'true' cannot be cast to double"),
            ('SELECT (? + 1) DIV 2 FROM m_one', ['true'], "ERROR string literal 'true' cannot be cast to double"),
            ('SELECT -(? + 1) FROM m_one', ['true'], "ERROR string literal 'true' cannot be cast to double"),
            ('SELECT ((? + 1) * 2) % 3 FROM m_one', ['true'], "ERROR string literal 'true' cannot be cast to double"),
            ('SELECT CAST(? AS BIGINT) / 2 FROM m_one', ['true'], [['NULL']]),
            ('SELECT CAST(? AS BIGINT) % 3 FROM m_one', ['true'], [['NULL']]),
            ('SELECT CAST(? AS BIGINT) DIV 2 FROM m_one', ['true'], [['NULL']]),
            ('SELECT -CAST(? AS BIGINT) FROM m_one', ['true'], [['NULL']]),
            ('SELECT MOD(CAST(? AS BIGINT), 3) FROM m_one', ['true'], [['NULL']]),
            ('SELECT ABS(?) || 0 FROM m_one', ['true'], [['NULL']]),
            ('SELECT (? || 0) || 0 FROM m_one', ['true'], [['1']]),
            ('SELECT IF(1 = 1, ?, 0) + 0 FROM m_one', ['true'], [['NULL']]),
            ('SELECT IF(1 = 1, ?, 0) % 3 FROM m_one', ['true'], [['NULL']]),
            ('SELECT IF(1 = 1, ?, 0) DIV 2 FROM m_one', ['true'], [['NULL']]),
            ('SELECT ? DIV 2 FROM m_one', ['true'], [['NULL']]),
            ('SELECT ? % 3 FROM m_one', ['true'], "ERROR string literal 'true' cannot be cast to double"),
            ('SELECT -? FROM m_one', ['true'], "ERROR string literal 'true' cannot be cast to double"),
            ('SELECT ABS(?) + 1 FROM m_one', ['true'], [['NULL']]),
            ('SELECT ABS(?) * 2 FROM m_one', ['true'], [['NULL']]),
            ('SELECT ABS(?) - 1 FROM m_one', ['true'], [['NULL']]),
            ('SELECT ? / ABS(2) FROM m_one', ['true'], [['NULL']]),
            ('SELECT ROUND(?) % 3 FROM m_one', ['true'], [['NULL']]),
            ('SELECT ROUND(?) DIV 2 FROM m_one', ['true'], [['NULL']]),
            ('SELECT ROUND(?) / 2 FROM m_one', ['true'], [['NULL']]),
            ('SELECT -ROUND(?) FROM m_one', ['true'], [['NULL']]),
            ('SELECT SQRT(?) / 2 FROM m_one', ['true'], [['NULL']]),
            ('SELECT POW(?, 2) DIV 2 FROM m_one', ['true'], [['NULL']]),
            ('SELECT MOD(POW(?, 2), 3) FROM m_one', ['true'], [['NULL']]),
            ('SELECT COALESCE(?, 0) / 2 FROM m_one', ['true'], [['NULL']]),
            ('SELECT COALESCE(?, 0) % 3 FROM m_one', ['true'], [['NULL']]),
            ('SELECT COALESCE(?, 0) DIV 2 FROM m_one', ['true'], [['NULL']]),
            ('SELECT -COALESCE(?, 0) FROM m_one', ['true'], [['NULL']]),
            ('SELECT MOD(COALESCE(?, 0), 3) FROM m_one', ['true'], [['NULL']]),
            ('SELECT ? + 1 FROM m_one', ['true'], "ERROR string literal 'true' cannot be cast to double"),
            ('SELECT ? / 2 FROM m_one', ['true'], [['NULL']]),
            ('SELECT ? * 2 FROM m_one', ['true'], "ERROR string literal 'true' cannot be cast to double"),
            ('SELECT ? - 1 FROM m_one', ['true'], "ERROR string literal 'true' cannot be cast to double"),
            ('SELECT ? + ABS(1) FROM m_one', ['true'], "ERROR string literal 'true' cannot be cast to double"),
            ('SELECT ABS(1) + ? FROM m_one', ['true'], "ERROR string literal 'true' cannot be cast to double"),
            ('SELECT MOD(?, 2) FROM m_one', ['true'], "ERROR string literal 'true' cannot be cast to double"),
            ('SELECT 7 % ? FROM m_one', ['true'], "ERROR string literal 'true' cannot be cast to double"),
            ('SELECT 7 DIV ? FROM m_one', ['true'], [['NULL']]),
            ('SELECT 7 / ? FROM m_one', ['true'], [['NULL']]),
            ('SELECT ? % ABS(2) FROM m_one', ['true'], "ERROR string literal 'true' cannot be cast to double"),
            ('SELECT ? DIV ABS(2) FROM m_one', ['true'], [['NULL']]),
            ('SELECT ABS(7) % ? FROM m_one', ['true'], "ERROR string literal 'true' cannot be cast to double"),
            ('SELECT ABS(7) DIV ? FROM m_one', ['true'], [['NULL']]),
            ("SELECT CASE WHEN ? = 'x' THEN 7 ELSE 0 END % 3 FROM m_one", ['true'], [['0']]),
            ('SELECT IF(1 = 1, 7, ?) % 3 FROM m_one', ['true'], [['1.0']]),
            ('SELECT ? = 1 FROM m_one', ['true'], [['NULL']]),
            ('SELECT ? > 0 FROM m_one', ['true'], [['NULL']]),
            ('SELECT ABS(?) = 1 FROM m_one', ['true'], [['NULL']]),
            ('SELECT ? || 0 FROM m_one', ['true'], [['1']]),
            ('SELECT LOWER(?) || 0 FROM m_one', ['true'], [['1']]),
            ("SELECT CONCAT(?, '') + 1 FROM m_one", ['true'], [['NULL']]),
            ("SELECT -CONCAT(?, '') FROM m_one", ['true'], [['NULL']]),
            ('SELECT CAST(? AS DATE) DIV 7 FROM m_one', ['true'], [['NULL']]),
            ('SELECT ABS(CAST(? AS DATE)) FROM m_one', ['true'], [['NULL']]),
            ('SELECT -CAST(? AS DATE) FROM m_one', ['true'], [['NULL']]),
            ('SELECT CAST(? AS DATE) % 7 FROM m_one', ['true'], [['NULL']]),
            ('SELECT DATE_ADD(?, INTERVAL 1 DAY) FROM m_one', ['true'], [['NULL']]),
            ('SELECT ABS(DATE_ADD(?, INTERVAL 1 DAY)) FROM m_one', ['true'], [['NULL']]),
            ('SELECT ? + INTERVAL 1 DAY FROM m_one', ['true'], [['NULL']]),
            ('SELECT ABS(?) / 2 FROM m_one', [7], [['3.5']]),
            ('SELECT ABS(?) % 3 FROM m_one', [7], [['1']]),
            ('SELECT ABS(?) DIV 2 FROM m_one', [7], [['3']]),
            ('SELECT -ABS(?) FROM m_one', [7], [['-7']]),
            ('SELECT MOD(ABS(?), 3) FROM m_one', [7], [['1']]),
            ('SELECT (? + 1) / 2 FROM m_one', [7], [['4.0']]),
            ('SELECT (? + 1) % 3 FROM m_one', [7], [['2']]),
            ('SELECT (? + 1) DIV 2 FROM m_one', [7], [['4']]),
            ('SELECT -(? + 1) FROM m_one', [7], [['-8']]),
            ('SELECT ((? + 1) * 2) % 3 FROM m_one', [7], [['1']]),
            ('SELECT CAST(? AS BIGINT) / 2 FROM m_one', [7], [['3.5']]),
            ('SELECT CAST(? AS BIGINT) % 3 FROM m_one', [7], [['1']]),
            ('SELECT CAST(? AS BIGINT) DIV 2 FROM m_one', [7], [['3']]),
            ('SELECT -CAST(? AS BIGINT) FROM m_one', [7], [['-7']]),
            ('SELECT MOD(CAST(? AS BIGINT), 3) FROM m_one', [7], [['1']]),
            ('SELECT ABS(?) || 0 FROM m_one', [7], [['1']]),
            ('SELECT (? || 0) || 0 FROM m_one', [7], [['1']]),
            ('SELECT IF(1 = 1, ?, 0) + 0 FROM m_one', [7], [['7']]),
            ('SELECT IF(1 = 1, ?, 0) % 3 FROM m_one', [7], [['1']]),
            ('SELECT IF(1 = 1, ?, 0) DIV 2 FROM m_one', [7], [['3']]),
            ('SELECT ? DIV 2 FROM m_one', [7], [['3']]),
            ('SELECT ? % 3 FROM m_one', [7], [['1']]),
            ('SELECT -? FROM m_one', [7], [['-7']]),
            ('SELECT ABS(?) + 1 FROM m_one', [7], [['8']]),
            ('SELECT ABS(?) * 2 FROM m_one', [7], [['14']]),
            ('SELECT ABS(?) - 1 FROM m_one', [7], [['6']]),
            ('SELECT ? / ABS(2) FROM m_one', [7], [['3.5']]),
            ('SELECT ROUND(?) % 3 FROM m_one', [7], [['1']]),
            ('SELECT ROUND(?) DIV 2 FROM m_one', [7], [['3']]),
            ('SELECT ROUND(?) / 2 FROM m_one', [7], [['3.5000']]),
            ('SELECT -ROUND(?) FROM m_one', [7], [['-7']]),
            ('SELECT SQRT(?) / 2 FROM m_one', [7], [['1.3228756555322954']]),
            ('SELECT POW(?, 2) DIV 2 FROM m_one', [7], [['24']]),
            ('SELECT MOD(POW(?, 2), 3) FROM m_one', [7], [['1.0']]),
            ('SELECT COALESCE(?, 0) / 2 FROM m_one', [7], [['3.5']]),
            ('SELECT COALESCE(?, 0) % 3 FROM m_one', [7], [['1']]),
            ('SELECT ? DIV ABS(2) FROM m_one', [7], [['3']]),
            ('SELECT ABS(7) % ? FROM m_one', [7], [['0']]),
            ('SELECT ABS(7) DIV ? FROM m_one', [7], [['1']]),
            ("SELECT CASE WHEN ? = 'x' THEN 7 ELSE 0 END % 3 FROM m_one", [7], [['0']]),
            ('SELECT IF(1 = 1, 7, ?) % 3 FROM m_one', [7], [['1']]),
            ('SELECT ? = 1 FROM m_one', [7], [['0']]),
            ('SELECT ? > 0 FROM m_one', [7], [['1']]),
            ('SELECT ABS(?) = 1 FROM m_one', [7], [['0']]),
            ('SELECT ? || 0 FROM m_one', [7], [['1']]),
            ('SELECT LOWER(?) || 0 FROM m_one', [7], [['NULL']]),
            ('SELECT ABS(?) / 2 FROM m_one', [-3], [['1.5']]),
            ('SELECT ABS(?) % 3 FROM m_one', [-3], [['0']]),
            ('SELECT ABS(?) DIV 2 FROM m_one', [-3], [['1']]),
            ('SELECT -ABS(?) FROM m_one', [-3], [['-3']]),
            ('SELECT MOD(ABS(?), 3) FROM m_one', [-3], [['0']]),
            ('SELECT (? + 1) / 2 FROM m_one', [-3], [['-1.0']]),
            ('SELECT (? + 1) % 3 FROM m_one', [-3], [['-2']]),
            ('SELECT (? + 1) DIV 2 FROM m_one', [-3], [['-1']]),
            ('SELECT -(? + 1) FROM m_one', [-3], [['2']]),
            ('SELECT ((? + 1) * 2) % 3 FROM m_one', [-3], [['-1']]),
            ('SELECT CAST(? AS BIGINT) / 2 FROM m_one', [-3], [['-1.5']]),
            ('SELECT CAST(? AS BIGINT) % 3 FROM m_one', [-3], [['0']]),
            ('SELECT CAST(? AS BIGINT) DIV 2 FROM m_one', [-3], [['-1']]),
            ('SELECT -CAST(? AS BIGINT) FROM m_one', [-3], [['3']]),
            ('SELECT MOD(CAST(? AS BIGINT), 3) FROM m_one', [-3], [['0']]),
            ('SELECT ABS(?) || 0 FROM m_one', [-3], [['1']]),
            ('SELECT (? || 0) || 0 FROM m_one', [-3], [['1']]),
            ('SELECT IF(1 = 1, ?, 0) + 0 FROM m_one', [-3], [['-3']]),
            ('SELECT IF(1 = 1, ?, 0) % 3 FROM m_one', [-3], [['0']]),
            ('SELECT IF(1 = 1, ?, 0) DIV 2 FROM m_one', [-3], [['-1']]),
            ('SELECT ? DIV 2 FROM m_one', [-3], [['-1']]),
            ('SELECT ? % 3 FROM m_one', [-3], [['0']]),
            ('SELECT -? FROM m_one', [-3], [['3']]),
            ('SELECT ABS(?) + 1 FROM m_one', [-3], [['4']]),
            ('SELECT ABS(?) * 2 FROM m_one', [-3], [['6']]),
            ('SELECT ABS(?) - 1 FROM m_one', [-3], [['2']]),
            ('SELECT ? / ABS(2) FROM m_one', [-3], [['-1.5']]),
            ('SELECT ROUND(?) % 3 FROM m_one', [-3], [['0']]),
            ('SELECT ROUND(?) DIV 2 FROM m_one', [-3], [['-1']]),
            ('SELECT ROUND(?) / 2 FROM m_one', [-3], [['-1.5000']]),
            ('SELECT -ROUND(?) FROM m_one', [-3], [['3']]),
            ('SELECT SQRT(?) / 2 FROM m_one', [-3], [['NULL']]),
            ('SELECT POW(?, 2) DIV 2 FROM m_one', [-3], [['4']]),
            ('SELECT MOD(POW(?, 2), 3) FROM m_one', [-3], [['0.0']]),
            ('SELECT COALESCE(?, 0) / 2 FROM m_one', [-3], [['-1.5']]),
            ('SELECT COALESCE(?, 0) % 3 FROM m_one', [-3], [['0']]),
            ('SELECT ? DIV ABS(2) FROM m_one', [-3], [['-1']]),
            ('SELECT ABS(7) % ? FROM m_one', [-3], [['1']]),
            ('SELECT ABS(7) DIV ? FROM m_one', [-3], [['-2']]),
            ("SELECT CASE WHEN ? = 'x' THEN 7 ELSE 0 END % 3 FROM m_one", [-3], [['0']]),
            ('SELECT IF(1 = 1, 7, ?) % 3 FROM m_one', [-3], [['1']]),
            ('SELECT ? = 1 FROM m_one', [-3], [['0']]),
            ('SELECT ? > 0 FROM m_one', [-3], [['0']]),
            ('SELECT ABS(?) = 1 FROM m_one', [-3], [['0']]),
            ('SELECT ? || 0 FROM m_one', [-3], [['1']]),
            ('SELECT LOWER(?) || 0 FROM m_one', [-3], [['NULL']]),
            ('SELECT ABS(?) / 2 FROM m_one', [0], [['0.0']]),
            ('SELECT ABS(?) % 3 FROM m_one', [0], [['0']]),
            ('SELECT ABS(?) DIV 2 FROM m_one', [0], [['0']]),
            ('SELECT -ABS(?) FROM m_one', [0], [['0']]),
            ('SELECT MOD(ABS(?), 3) FROM m_one', [0], [['0']]),
            ('SELECT (? + 1) / 2 FROM m_one', [0], [['0.5']]),
            ('SELECT (? + 1) % 3 FROM m_one', [0], [['1']]),
            ('SELECT (? + 1) DIV 2 FROM m_one', [0], [['0']]),
            ('SELECT -(? + 1) FROM m_one', [0], [['-1']]),
            ('SELECT ((? + 1) * 2) % 3 FROM m_one', [0], [['2']]),
            ('SELECT CAST(? AS BIGINT) / 2 FROM m_one', [0], [['0.0']]),
            ('SELECT CAST(? AS BIGINT) % 3 FROM m_one', [0], [['0']]),
            ('SELECT CAST(? AS BIGINT) DIV 2 FROM m_one', [0], [['0']]),
            ('SELECT -CAST(? AS BIGINT) FROM m_one', [0], [['0']]),
            ('SELECT MOD(CAST(? AS BIGINT), 3) FROM m_one', [0], [['0']]),
            ('SELECT ABS(?) || 0 FROM m_one', [0], [['0']]),
            ('SELECT (? || 0) || 0 FROM m_one', [0], [['0']]),
            ('SELECT IF(1 = 1, ?, 0) + 0 FROM m_one', [0], [['0']]),
            ('SELECT IF(1 = 1, ?, 0) % 3 FROM m_one', [0], [['0']]),
            ('SELECT IF(1 = 1, ?, 0) DIV 2 FROM m_one', [0], [['0']]),
            ('SELECT ? DIV 2 FROM m_one', [0], [['0']]),
            ('SELECT ? % 3 FROM m_one', [0], [['0']]),
            ('SELECT -? FROM m_one', [0], [['0']]),
            ('SELECT ABS(?) + 1 FROM m_one', [0], [['1']]),
            ('SELECT ABS(?) * 2 FROM m_one', [0], [['0']]),
            ('SELECT ABS(?) - 1 FROM m_one', [0], [['-1']]),
            ('SELECT ? / ABS(2) FROM m_one', [0], [['0.0']]),
            ('SELECT ROUND(?) % 3 FROM m_one', [0], [['0']]),
            ('SELECT ROUND(?) DIV 2 FROM m_one', [0], [['0']]),
            ('SELECT ROUND(?) / 2 FROM m_one', [0], [['0.0000']]),
            ('SELECT -ROUND(?) FROM m_one', [0], [['0']]),
            ('SELECT SQRT(?) / 2 FROM m_one', [0], [['0.0']]),
            ('SELECT POW(?, 2) DIV 2 FROM m_one', [0], [['0']]),
            ('SELECT MOD(POW(?, 2), 3) FROM m_one', [0], [['0.0']]),
            ('SELECT COALESCE(?, 0) / 2 FROM m_one', [0], [['0.0']]),
            ('SELECT COALESCE(?, 0) % 3 FROM m_one', [0], [['0']]),
            ('SELECT ? DIV ABS(2) FROM m_one', [0], [['0']]),
            ('SELECT ABS(7) % ? FROM m_one', [0], [['NULL']]),
            ('SELECT ABS(7) DIV ? FROM m_one', [0], [['NULL']]),
            ("SELECT CASE WHEN ? = 'x' THEN 7 ELSE 0 END % 3 FROM m_one", [0], [['0']]),
            ('SELECT IF(1 = 1, 7, ?) % 3 FROM m_one', [0], [['1']]),
            ('SELECT ? = 1 FROM m_one', [0], [['0']]),
            ('SELECT ? > 0 FROM m_one', [0], [['0']]),
            ('SELECT ABS(?) = 1 FROM m_one', [0], [['0']]),
            ('SELECT ? || 0 FROM m_one', [0], [['0']]),
            ('SELECT LOWER(?) || 0 FROM m_one', [0], [['0']]),
            ('SELECT ABS(?) / 2 FROM m_one', [1.5], [['0.75']]),
            ('SELECT ABS(?) % 3 FROM m_one', [1.5], [['1.5']]),
            ('SELECT ABS(?) DIV 2 FROM m_one', [1.5], [['0']]),
            ('SELECT -ABS(?) FROM m_one', [1.5], [['-1.5']]),
            ('SELECT MOD(ABS(?), 3) FROM m_one', [1.5], [['1.5']]),
            ('SELECT (? + 1) / 2 FROM m_one', [1.5], [['1.25']]),
            ('SELECT (? + 1) % 3 FROM m_one', [1.5], [['2.5']]),
            ('SELECT (? + 1) DIV 2 FROM m_one', [1.5], [['1']]),
            ('SELECT -(? + 1) FROM m_one', [1.5], [['-2.5']]),
            ('SELECT ((? + 1) * 2) % 3 FROM m_one', [1.5], [['2.0']]),
            ('SELECT CAST(? AS BIGINT) / 2 FROM m_one', [1.5], [['0.5']]),
            ('SELECT CAST(? AS BIGINT) % 3 FROM m_one', [1.5], [['1']]),
            ('SELECT CAST(? AS BIGINT) DIV 2 FROM m_one', [1.5], [['0']]),
            ('SELECT -CAST(? AS BIGINT) FROM m_one', [1.5], [['-1']]),
            ('SELECT MOD(CAST(? AS BIGINT), 3) FROM m_one', [1.5], [['1']]),
            ('SELECT ABS(?) || 0 FROM m_one', [1.5], [['1']]),
            ('SELECT (? || 0) || 0 FROM m_one', [1.5], [['1']]),
            ('SELECT IF(1 = 1, ?, 0) + 0 FROM m_one', [1.5], [['1.5']]),
            ('SELECT IF(1 = 1, ?, 0) % 3 FROM m_one', [1.5], [['1.5']]),
            ('SELECT IF(1 = 1, ?, 0) DIV 2 FROM m_one', [1.5], [['0']]),
            ('SELECT ? DIV 2 FROM m_one', [1.5], [['0']]),
            ('SELECT ? % 3 FROM m_one', [1.5], [['1.5']]),
            ('SELECT -? FROM m_one', [1.5], [['-1.5']]),
            ('SELECT ABS(?) + 1 FROM m_one', [1.5], [['2.5']]),
            ('SELECT ABS(?) * 2 FROM m_one', [1.5], [['3.0']]),
            ('SELECT ABS(?) - 1 FROM m_one', [1.5], [['0.5']]),
            ('SELECT ? / ABS(2) FROM m_one', [1.5], [['0.75']]),
            ('SELECT ROUND(?) % 3 FROM m_one', [1.5], [['2.0']]),
            ('SELECT ROUND(?) DIV 2 FROM m_one', [1.5], [['1']]),
            ('SELECT ROUND(?) / 2 FROM m_one', [1.5], [['1.0']]),
            ('SELECT -ROUND(?) FROM m_one', [1.5], [['-2.0']]),
            ('SELECT SQRT(?) / 2 FROM m_one', [1.5], [['0.6123724356957945']]),
            ('SELECT POW(?, 2) DIV 2 FROM m_one', [1.5], [['1']]),
            ('SELECT MOD(POW(?, 2), 3) FROM m_one', [1.5], [['2.25']]),
            ('SELECT COALESCE(?, 0) / 2 FROM m_one', [1.5], [['0.75']]),
            ('SELECT COALESCE(?, 0) % 3 FROM m_one', [1.5], [['1.5']]),
            ('SELECT ? DIV ABS(2) FROM m_one', [1.5], [['0']]),
            ('SELECT ABS(7) % ? FROM m_one', [1.5], [['1.0']]),
            ('SELECT ABS(7) DIV ? FROM m_one', [1.5], [['7']]),
            ("SELECT CASE WHEN ? = 'x' THEN 7 ELSE 0 END % 3 FROM m_one", [1.5], [['0']]),
            ('SELECT IF(1 = 1, 7, ?) % 3 FROM m_one', [1.5], [['1.0']]),
            ('SELECT ? = 1 FROM m_one', [1.5], [['0']]),
            ('SELECT ? > 0 FROM m_one', [1.5], [['1']]),
            ('SELECT ABS(?) = 1 FROM m_one', [1.5], [['0']]),
            ('SELECT ? || 0 FROM m_one', [1.5], [['1']]),
            ('SELECT LOWER(?) || 0 FROM m_one', [1.5], [['NULL']]),
            ('SELECT ABS(?) / 2, ABS(?) % 3, ABS(?) DIV 2, -ABS(?), MOD(ABS(?), 3) FROM m_one', ['7', '7', '7', '7', '7'], [['3.5', '1.0', '3', '-7.0', '1.0']]),
            ('SELECT id FROM m_s WHERE ABS(?) / 2 = 0.5 ORDER BY id', ['1'], [['1'], ['2'], ['3']]),
            ('SELECT id FROM m_s WHERE ABS(?) % 2 = 1 ORDER BY id', ['3'], [['1'], ['2'], ['3']]),
            ('SELECT id FROM m_s WHERE id DIV ? = 0 ORDER BY id', ['2'], [['1']]),
            ('SELECT id FROM m_s WHERE vc + 0 = ? ORDER BY id', ['1'], []),
            ('SELECT id FROM m_s WHERE vc * 2 IN (?, ?) ORDER BY id', ['2', '6'], []),
            ('SELECT id, ABS(?) + id FROM m_s ORDER BY id', ['1'], [['1', '2.0'], ['2', '3.0'], ['3', '4.0']]),
            ('SELECT id, IF(id = 1, ?, 0) % 3 FROM m_s ORDER BY id', ['7'], [['1', '1.0'], ['2', '0.0'], ['3', '0.0']]),
            ('SELECT SUM(ABS(?)), AVG(ABS(?)) FROM m_s', ['1', '2'], [['3.0', '2.0']]),
        ]
        self._check(cases)

    # ------------------------------------------------

    def test_g14_nesting(self) -> None:
        """g14 关键档位：带运算的括号链、扁平混合优先级长链（投影与 WHERE）。
        期望值取自真实 Doris 4.1.5（经理矩阵 g14 的 real 字段）。"""
        self.client.query("DROP TABLE IF EXISTS m_n")
        self.client.query(
            "CREATE TABLE m_n (id INT, n INT, vc VARCHAR(20))"
            " DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1"
            " PROPERTIES('replication_num'='1')")
        self.client.query("INSERT INTO m_n VALUES (3, 7, '5')")

        def chain(operators):
            units = ["+ 2 * 3", "- 1 % 5 * 2 DIV 3", "+ n % 4",
                     "- 7 DIV 2", " * 2 - 7 DIV 2", " + 6 / 3 - ABS(1)"]
            text, used, index = "n", 0, 0
            while used < operators:
                text += " " + units[index % len(units)]
                used += 3 if index % len(units) in (1, 4, 5) else 2
                index += 1
            return text

        cases = []
        # (x * 2 - 1) 递归链：≥ 31 层曾丢 2 个乘法（静态值错）
        for levels, expect in ((30, "6442450945"), (31, "12884901889"),
                               (32, "25769803777")):
            times = "n"
            for _ in range(levels):
                times = f"({times} * 2 - 1)"
            cases.append((f"SELECT {times} AS v FROM m_n", None, [[expect]]))
        # 扁平混合链 300 运算符：投影与 WHERE 两种位置
        cases.append((f"SELECT {chain(300)} AS v FROM m_n", None, [["27"]]))
        cases.append((f"SELECT id FROM m_n WHERE ({chain(300)}) = ({chain(300)})"
                      " ORDER BY id", None, [["3"]]))
        # 32 层带运算括号（每层一个运算符，恰好达到文档上限）
        plus = "n"
        for _ in range(32):
            plus = f"({plus} + 1)"
        cases.append((f"SELECT {plus} AS v FROM m_n", None, [["39"]]))
        self._check(cases)

    # ------------------------------------------------

    def test_g13_write(self) -> None:
        """g13 写入侧数值强制关键档位（期望值取自真实 Doris 4.1.5，
        经理矩阵 g13 的 real 字段）：INT/LARGEINT 向零截断与越界 NULL、
        DECIMAL(p, s) HALF_UP 带 scale、DOUBLE 文本严格解析。"""
        self.client.query("DROP TABLE IF EXISTS m_w")
        self.client.query(
            "CREATE TABLE m_w (id INT, ti TINYINT, si SMALLINT, bi BIGINT,"
            " li LARGEINT, dec2 DECIMAL(10,2), dec4 DECIMAL(12,4), dbl DOUBLE)"
            " UNIQUE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1"
            " PROPERTIES('replication_num'='1')")
        cases = [
            ('INSERT INTO m_w (id, ti, si, bi, li, dec2, dec4, dbl) VALUES'
             ' (1, 10 / 4, -10 / 4, 9223372036854775807 + 1, 1e20, 1 / 3,'
             ' 2 / 3, 10 / 4)', None, []),
            ('SELECT id, ti, si, bi, li, dec2, dec4, dbl FROM m_w'
             ' WHERE id = 1', None,
             [['1', '2', '-2', '-9223372036854775808',
               '100000000000000000000', '0.33', '0.6667', '2.5']]),
            ('INSERT INTO m_w (id, ti, si, bi, li, dec2, dec4, dbl) VALUES'
             ' (2, 128, -32769, 9223372036854775808, 1e39, 1234567.8,'
             ' 12345678.99999, 1e308 * 10)', None, []),
            ('SELECT id, ti, si, bi, li, dec2, dec4, dbl FROM m_w'
             ' WHERE id = 2', None,
             [['2', 'NULL', 'NULL', 'NULL', 'NULL', '1234567.80',
               '12345679.0000', 'Infinity']]),
            ('INSERT INTO m_w (id, ti, si, bi, li, dec2, dec4, dbl) VALUES'
             " (3, 2.9999, 127.9, '2.5', 9223372036854775806.9, 1.005,"
             " 0.00005, 'abc')", None, []),
            ('SELECT id, ti, si, bi, li, dec2, dec4, dbl FROM m_w'
             ' WHERE id = 3', None,
             [['3', '2', '127', '2', '9223372036854775806', '1.01',
               '0.0001', 'NULL']]),
            ('INSERT INTO m_w (id, li) VALUES (4, 123456789012345678901234567890 + 1)',
             None, []),
            ('SELECT li FROM m_w WHERE id = 4', None,
             [['123456789012345678901234567891']]),
            ('INSERT INTO m_w (id, ti, dec2) SELECT 5, 7 / 2, 7 / 2', None, []),
            ('SELECT ti, dec2 FROM m_w WHERE id = 5', None, [['3', '3.50']]),
        ]
        self._check(cases)

    # ------------------------------------------------

    def test_g15_labels(self) -> None:
        """g15 关键格（期望值取自真实 Doris 4.1.5，经理矩阵 g15 real 字段）：
        派生表/CTE 的 DATE/DATETIME 输出列类型传递、INTERVAL 写法、
        TIMESTAMPADD 列基座 DATE 输出、聚合量词。"""
        self.client.query("DROP TABLE IF EXISTS m_l")
        self.client.query(
            "CREATE TABLE m_l (id INT, d DATE, dt DATETIME, n INT, bi BIGINT,"
            " li LARGEINT) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id)"
            " BUCKETS 1 PROPERTIES('replication_num'='1')")
        self.client.query(
            "INSERT INTO m_l VALUES (1, '2024-01-31', '2024-01-31 10:20:30',"
            " 7, 9223372036854775807, 123456789012345678901234567890),"
            " (2, '2024-01-02', '2024-01-02 01:00:00', 8, 3, 7)")
        cases = [
            ('SELECT ADDDATE(d, INTERVAL 1 DAY) FROM m_l WHERE id = 1',
             None, [['2024-02-01']]),
            ('SELECT SUBDATE(d, INTERVAL 1 DAY) FROM m_l WHERE id = 1',
             None, [['2024-01-30']]),
            ('SELECT d + INTERVAL 1 WEEK, d + INTERVAL 1 YEAR,'
             ' d - INTERVAL 1 WEEK, INTERVAL 1 DAY + d,'
             ' DATE_ADD(DATE_ADD(d, INTERVAL 1 DAY), INTERVAL 1 DAY),'
             ' DATE_ADD(d, INTERVAL 1 DAY) + INTERVAL 1 DAY'
             ' FROM m_l WHERE id = 1', None,
             [['2024-02-07', '2025-01-31', '2024-01-24', '2024-02-01',
               '2024-02-02', '2024-02-02']]),
            ('SELECT TIMESTAMPADD(DAY, 3, d), TIMESTAMPDIFF(DAY, d, dt),'
             ' DATEDIFF(d, dt) FROM m_l WHERE id = 1', None,
             [['2024-02-03', '0', '0']]),
            ('SELECT ABS(q), q DIV 7 FROM (SELECT CAST(\'2024-01-31\' AS DATE)'
             ' AS q FROM m_l) t ORDER BY 1', None,
             [['20240131', '2891447'], ['20240131', '2891447']]),
            ('WITH c AS (SELECT d + INTERVAL 1 DAY AS nd, ABS(n) / 2 AS h'
             ' FROM m_l) SELECT nd, h, nd + 0 FROM c WHERE h > 0', None,
             [['2024-02-01', '3.5', '20240201'],
              ['2024-01-03', '4', '20240103']]),
            ('SELECT ABS(x.nd), x.nd DIV 7, ABS(x.nh) FROM (SELECT'
             ' d + INTERVAL 1 DAY AS nd, DATE_ADD(d, INTERVAL 1 HOUR) AS nh'
             ' FROM m_l) x ORDER BY 1', None,
             [['20240103', '2891443', '20240102010000'],
              ['20240201', '2891457', '20240131010000']]),
            ('SELECT SUM(ALL bi), SUM(DISTINCT bi), AVG(DISTINCT bi),'
             ' COUNT(ALL bi) FROM m_l', None,
             # AVG(DISTINCT bi) 实测 19030 为 +4.61…e+18（任务书 B 条的
             # 负值与实测不符，以真实为准；SUM(DISTINCT bi) 走 int64 回绕
             # 为 -9223372036854775806 ✓）。
             [['-9223372036854775806', '-9223372036854775806',
               '4.611686018427388e+18', '2']]),
        ]
        self._check(cases)

    # ------------------------------------------------

    def test_g14_deep_chain_limits(self) -> None:
        """扁平混合链深度分界（期望值取自真实 Doris 4.1.5 实测）：
        300 / 1000 / 1200 个运算符值一致；1495 起真实报 1105
        'The depth of the expression tree is too big, make it less than 600'
        （compat 按顶层运算符数 > 1494 同语义报错；真实限制是树深 <600，
        纯 ± 链的分界形状见 docs/doris.md）。"""
        from tests.mysql.helper import QueryError

        def chain(operators):
            units = ["+ 2 * 3", "- 1 % 5 * 2 DIV 3", "+ n % 4",
                     "- 7 DIV 2", " * 2 - 7 DIV 2", " + 6 / 3 - ABS(1)"]
            text, used, index = "n", 0, 0
            while used < operators:
                text += " " + units[index % len(units)]
                used += 3 if index % len(units) in (1, 4, 5) else 2
                index += 1
            return text

        self.client.query("DROP TABLE IF EXISTS m_n")
        self.client.query(
            "CREATE TABLE m_n (id INT, n INT) DUPLICATE KEY(id)"
            " DISTRIBUTED BY HASH(id) BUCKETS 1"
            " PROPERTIES('replication_num'='1')")
        self.client.query("INSERT INTO m_n VALUES (1, 7)")
        for operators, expected in ((300, "27"), (1000, "73"), (1200, "87")):
            result = self.client.query(f"SELECT {chain(operators)} AS v FROM m_n")
            self.assertEqual(result.rows, [[expected]], sql_hint(operators))
        with self.assertRaises(QueryError) as raised:
            self.client.query(f"SELECT {chain(1500)} AS v FROM m_n")
        self.assertEqual(raised.exception.code, 1105)
        self.assertIn("The depth of the expression tree is too big",
                      raised.exception.message)


def sql_hint(operators: int) -> str:
    return f"mixed chain with {operators} operators"


if __name__ == "__main__":
    unittest.main()
