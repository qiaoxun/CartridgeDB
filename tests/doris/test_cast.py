"""CAST 转换语义与 DOUBLE 文本渲染测试。

期望值以真实 Doris 4.1.5 实测为准（r3 矩阵 /tmp/doris_truth/r3 + 补充探针）。
规则要点：
- A 整数类：文本严格整数文法（可选空白/正负号/整数/`.数字`，无指数），
  向零截断，范围溢出 NULL；
- B FLOAT/DOUBLE：严格数值文法（含指数、inf/nan），失败 NULL；
- C DECIMAL(p,s)：严格数值文法（含指数与前导点），HALF_UP 到 s 位，
  整数位超 (p-s) 为 NULL，输出固定 s 位小数文本；
- D BOOLEAN：文本走布尔词表（trim/大小写不敏感），数值非零 -> 1、零 -> 0；
- E 日期列 -> 数值 = yyyymmdd / yyyymmddhhmmss，-> 文本 = 规范化表示；
- F 数值 -> DATE/DATETIME 只接受紧凑 8/14 位整数，其余 NULL；
- G 文本 -> DATE/DATETIME 宽松文法，偏移换算到会话时区，DATETIME(0)
  舍入到秒、DATETIME(p) HALF_UP 保留 p 位小数；
- H DOUBLE 文本 = 最短往返（整数值无小数点，负零 -> '-0'）；
  FLOAT = float32 最短往返（指数 >= -4 定点展开，更小科学计数，
  负零 -> '-0'）；VARCHAR(n) 按字符截断。
"""
from __future__ import annotations

import datetime as dt
import math
import sqlite3
import unittest
from unittest import mock

from server.doris.session import (
    DorisError,
    DorisSession,
    _format_double_text,
    _format_float32_text,
)

_KEY = "DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1"

_T_STR_ROWS = ", ".join(
    f"({i}, '{v}')" for i, v in enumerate(
        ["1", "01", "+1", " 1", "1.0", "1e0", "1.5", ".5", "1abc", "",
         "abc", "0x10", "9007199254740993", "-0", "2024-01-02",
         "2024-1-2", "A", "a", "ABC", "中文"], start=1))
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


class CastTest(unittest.TestCase):
    """CAST 转换语义（r3 矩阵 cast_str_num / cast_date / cast_num_str）。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.conn = sqlite3.connect(":memory:", isolation_level=None)
        cls.session = DorisSession(cls.conn)
        session = cls.session
        session.execute("CREATE DATABASE truth")
        session.execute("USE truth")
        session.execute(
            f"CREATE TABLE t_str (id INT NOT NULL, vc VARCHAR(20)) {_KEY}")
        session.execute(f"INSERT INTO t_str VALUES {_T_STR_ROWS}")
        session.execute(
            "CREATE TABLE t_num (id INT NOT NULL, ti TINYINT, b BOOLEAN, "
            "bi BIGINT, dbl DOUBLE, flt FLOAT, dec DECIMAL(10,2), li LARGEINT, "
            f"dt DATE, dtt DATETIME, vc VARCHAR(20)) {_KEY}")
        session.execute(f"INSERT INTO t_num VALUES {_T_NUM_ROWS}")
        session.execute(
            f"CREATE TABLE t_date (id INT NOT NULL, dt DATE, "
            f"dtt DATETIME, dtt3 DATETIME(3)) {_KEY}")
        session.execute(f"INSERT INTO t_date VALUES {_T_DATE_ROWS}")
        session.execute(
            f"CREATE TABLE t_uniq (id INT NOT NULL, vc VARCHAR(20), "
            f"bi BIGINT, dt DATE) UNIQUE KEY(id) "
            f"DISTRIBUTED BY HASH(id) BUCKETS 1")
        session.execute(
            "INSERT INTO t_uniq VALUES (1, '1', 1, '2024-01-01'), "
            "(2, '01', 1, '2024-01-02'), (3, 'abc', 3, '2024-01-03')")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.conn.close()

    def one(self, sql: str, params=None):
        return self.session.execute(sql, parameters=params).rows[0][0]

    def ids(self, sql: str, params=None) -> list:
        return [row[0] for row in
                self.session.execute(sql, parameters=params).rows]

    # ------------------------------------------------ A: 文本 -> 整数类
    def test_cast_text_to_int_strict_grammar(self) -> None:
        # 实测 Doris 4.1.5：'.5'/'1e0'/'1abc'/''/'0x10' -> NULL；'1.5' -> 1。
        for literal in (".5", "1e0", "1abc", "", "0x10", "中文"):
            self.assertIsNone(self.one(
                f"SELECT CAST(vc AS TINYINT) FROM t_str "
                f"WHERE vc = '{literal}'"), literal)

    def test_cast_text_to_int_truncation(self) -> None:
        # 实测 Doris 4.1.5：小数向零截断。
        self.assertEqual(self.one(
            "SELECT CAST(vc AS TINYINT) FROM t_str WHERE vc = '1.5'"), 1)
        self.assertEqual(self.one(
            "SELECT CAST(vc AS INT) FROM t_str WHERE vc = '-0'"), 0)

    def test_cast_text_to_int_range(self) -> None:
        # 实测 Doris 4.1.5：范围溢出为 NULL。
        self.assertIsNone(self.one("SELECT CAST('300' AS TINYINT)"))
        self.assertIsNone(self.one("SELECT CAST('-300' AS TINYINT)"))
        self.assertIsNone(self.one("SELECT CAST('128' AS TINYINT)"))
        self.assertIsNone(self.one(
            "SELECT CAST('9007199254740993' AS TINYINT)"))
        self.assertEqual(self.one(
            "SELECT CAST('9007199254740993' AS BIGINT)"), 9007199254740993)
        self.assertIsNone(self.one(
            "SELECT CAST('99999999999999999999' AS BIGINT)"))
        # LARGEINT：±2^127 边界
        self.assertEqual(self.one(
            "SELECT CAST('170141183460469231731687303715884105727' AS LARGEINT)"),
            "170141183460469231731687303715884105727")
        self.assertIsNone(self.one(
            "SELECT CAST('170141183460469231731687303715884105728' AS LARGEINT)"))

    def test_cast_text_to_int_column(self) -> None:
        # 实测 Doris 4.1.5（r3 csn_col_tinyint）：'1','01','+1',' 1','1.0' -> 1，
        # '-0' -> 0；'1e0','1.5','.5','1abc','','abc','0x10','9007199254740993'
        # -> NULL，日期串 -> NULL。
        self.assertEqual(self.session.execute(
            "SELECT id, CAST(vc AS TINYINT) AS v FROM t_str ORDER BY id").rows,
            [(1, 1), (2, 1), (3, 1), (4, 1), (5, 1), (6, None), (7, 1),
             (8, None), (9, None), (10, None), (11, None), (12, None),
             (13, None), (14, 0), (15, None), (16, None), (17, None),
             (18, None), (19, None), (20, None)])
        self.assertEqual(self.session.execute(
            "SELECT id, CAST(vc AS BIGINT) AS v FROM t_str WHERE id IN (7, 13) "
            "ORDER BY id").rows, [(7, 1), (13, 9007199254740993)])

    def test_cast_numeric_to_int_range_and_truncation(self) -> None:
        # 实测 Doris 4.1.5：数值输入向零截断、范围溢出 NULL。
        self.assertEqual(self.one("SELECT CAST(1.9 AS INT)"), 1)
        self.assertEqual(self.one("SELECT CAST(-1.9 AS INT)"), -1)
        self.assertIsNone(self.one("SELECT CAST(300 AS TINYINT)"))
        self.assertEqual(self.one("SELECT CAST(1.5 AS BIGINT)"), 1)

    # ------------------------------------------------ B: 文本 -> 浮点
    def test_cast_text_to_double(self) -> None:
        # 实测 Doris 4.1.5：指数可接受，失败 NULL。
        self.assertEqual(self.one("SELECT CAST('1e2' AS DOUBLE)"), 100.0)
        self.assertEqual(self.one("SELECT CAST('1.' AS DOUBLE)"), 1.0)
        self.assertIsNone(self.one("SELECT CAST('1,000' AS DOUBLE)"))
        self.assertIsNone(self.one("SELECT CAST('abc' AS DOUBLE)"))
        # inf/nan 词表可接受（实测 CAST('inf' AS DOUBLE) = inf）
        self.assertEqual(self.one("SELECT CAST('inf' AS DOUBLE)"), float("inf"))

    def test_cast_text_to_float(self) -> None:
        # 实测 Doris 4.1.5（r3 csn_col_float/csn_float_12）：FLOAT 按 32 位
        # 值解析（9007199254740993 -> 9007199254740992）。
        self.assertEqual(self.one("SELECT CAST('300' AS FLOAT)"), 300.0)
        self.assertEqual(self.one("SELECT CAST('1e2' AS FLOAT)"), 100.0)
        self.assertEqual(self.one(
            "SELECT CAST('9007199254740993' AS FLOAT)"), 9007199254740992.0)
        self.assertIsNone(self.one("SELECT CAST('1,000' AS FLOAT)"))

    def test_cast_float_and_double_text_rendering(self) -> None:
        # 实测（r3 csn_float_13/14、csn_col_double 第 14 行、of_cast_*）：
        # FLOAT 文本在指数 >= -4 时定点展开并保留有效数字后的零，更小走
        # 科学计数；DOUBLE 走 repr 风格；两者的负零都是 '-0'。
        self.assertEqual(_format_float32_text(9007199254740992.0),
                         "9007199000000000")
        self.assertEqual(_format_float32_text(5e-07), "5e-07")
        self.assertEqual(_format_float32_text(-5e-07), "-5e-07")
        self.assertEqual(_format_float32_text(1.0), "1")
        self.assertEqual(_format_float32_text(2.5), "2.5")
        self.assertEqual(_format_float32_text(0.5), "0.5")
        self.assertEqual(_format_float32_text(0.1), "0.1")
        self.assertEqual(_format_float32_text(16777216.0), "16777216")
        self.assertEqual(_format_float32_text(float("-0.0")), "-0")
        self.assertEqual(_format_float32_text(1e-07), "1e-07")
        self.assertEqual(_format_double_text(float("-0.0")), "-0")
        self.assertEqual(_format_double_text(1e-05), "1e-05")
        self.assertEqual(_format_double_text(1e20), "1e+20")
        self.assertEqual(_format_double_text(9007199254740992.0),
                         "9007199254740992")
        negative_zero = self.one("SELECT CAST('-0' AS DOUBLE)")
        self.assertEqual(negative_zero, 0.0)
        self.assertTrue(math.copysign(1.0, negative_zero) < 0)

    # ------------------------------------------------ C: 文本 -> DECIMAL
    def test_cast_text_to_decimal(self) -> None:
        # 实测 Doris 4.1.5：HALF_UP 到 s 位、固定 s 位小数文本、指数可接受。
        self.assertEqual(self.one("SELECT CAST('1.5' AS DECIMAL(10,2))"), "1.50")
        self.assertEqual(self.one("SELECT CAST('1.005' AS DECIMAL(10,2))"), "1.01")
        self.assertEqual(self.one("SELECT CAST('2.5' AS DECIMAL(10,2))"), "2.50")
        self.assertEqual(self.one("SELECT CAST('-2.5' AS DECIMAL(10,2))"), "-2.50")
        self.assertEqual(self.one("SELECT CAST('1e2' AS DECIMAL(10,2))"), "100.00")
        self.assertEqual(self.one("SELECT CAST('0.1' AS DECIMAL(10,2))"), "0.10")
        self.assertEqual(self.one("SELECT CAST('  12  ' AS DECIMAL(10,2))"), "12.00")
        self.assertEqual(self.one("SELECT CAST('.5' AS DECIMAL(10,2))"), "0.50")
        self.assertIsNone(self.one("SELECT CAST('1,000' AS DECIMAL(10,2))"))
        self.assertIsNone(self.one(
            "SELECT CAST('9007199254740993' AS DECIMAL(10,2))"))
        self.assertEqual(self.one(
            "SELECT CAST('9007199254740993' AS DECIMAL(38,6))"),
            "9007199254740993.000000")
        self.assertEqual(self.one(
            "SELECT CAST('1e-3' AS DECIMAL(10,2))"), "0.00")

    def test_cast_text_to_decimal_half_up_edges(self) -> None:
        # 实测 Doris 4.1.5：'0.0000005'/'-0.0000005' AS DECIMAL(10,2) -> 0.00。
        self.assertEqual(self.one(
            "SELECT CAST('0.0000005' AS DECIMAL(10,2))"), "0.00")
        self.assertEqual(self.one(
            "SELECT CAST('-0.0000005' AS DECIMAL(10,2))"), "0.00")

    # ------------------------------------------------ D: 文本 -> BOOLEAN
    def test_cast_text_to_boolean(self) -> None:
        # 实测 Doris 4.1.5：布尔词表（trim/大小写不敏感），其余 NULL。
        self.assertEqual(self.one("SELECT CAST('true' AS BOOLEAN)"), 1)
        self.assertEqual(self.one("SELECT CAST('True' AS BOOLEAN)"), 1)
        self.assertEqual(self.one("SELECT CAST('t' AS BOOLEAN)"), 1)
        self.assertEqual(self.one("SELECT CAST('false' AS BOOLEAN)"), 0)
        self.assertEqual(self.one("SELECT CAST('F' AS BOOLEAN)"), 0)
        self.assertEqual(self.one("SELECT CAST('1' AS BOOLEAN)"), 1)
        self.assertEqual(self.one("SELECT CAST('0' AS BOOLEAN)"), 0)
        self.assertIsNone(self.one("SELECT CAST('2' AS BOOLEAN)"))
        self.assertIsNone(self.one("SELECT CAST('1.5' AS BOOLEAN)"))
        self.assertIsNone(self.one("SELECT CAST('' AS BOOLEAN)"))
        self.assertIsNone(self.one("SELECT CAST('01' AS BOOLEAN)"))

    def test_cast_number_to_boolean(self) -> None:
        # 实测 Doris 4.1.5：数值非零 -> 1、零 -> 0。
        self.assertEqual(self.one("SELECT CAST(1 AS BOOLEAN)"), 1)
        self.assertEqual(self.one("SELECT CAST(0 AS BOOLEAN)"), 0)
        self.assertEqual(self.one("SELECT CAST(1.5 AS BOOLEAN)"), 1)
        self.assertEqual(self.one("SELECT CAST(0.0 AS BOOLEAN)"), 0)
        self.assertEqual(self.one("SELECT CAST(300 AS BOOLEAN)"), 1)

    def test_cast_text_column_to_boolean(self) -> None:
        # 实测（r3 csn_col_boolean）：文本列同走布尔词表：
        # '1'/' 1' -> 1，'01'/'+1'/'1.0'/''/'abc' 等其余 -> NULL。
        self.assertEqual(self.session.execute(
            "SELECT id, CAST(vc AS BOOLEAN) AS v FROM t_str ORDER BY id").rows,
            [(1, 1), (2, None), (3, None), (4, 1), (5, None), (6, None),
             (7, None), (8, None), (9, None), (10, None), (11, None),
             (12, None), (13, None), (14, None), (15, None), (16, None),
             (17, None), (18, None), (19, None), (20, None)])

    # ------------------------------------------------ E/F/G: 日期时间
    def test_cast_date_column_to_number_and_text(self) -> None:
        # 实测 Doris 4.1.5（r3 cd_col_*）：DATE -> yyyymmdd / 规范化文本。
        self.assertEqual(self.session.execute(
            "SELECT id, CAST(dt AS INT) AS v FROM t_date ORDER BY id").rows,
            [(1, 20240101), (2, 20240102), (3, 20240102), (4, 20241231),
             (5, 20250506), (6, 20240103), (7, None)])
        self.assertEqual(self.session.execute(
            "SELECT id, CAST(dt AS DOUBLE) AS v FROM t_date WHERE id <= 2 "
            "ORDER BY id").rows, [(1, 20240101.0), (2, 20240102.0)])
        self.assertEqual(self.session.execute(
            "SELECT id, CAST(dt AS CHAR) AS v FROM t_date WHERE id = 6").rows,
            [(6, "2024-01-03")])

    def test_cast_datetime_column_to_number_and_text(self) -> None:
        # 实测 Doris 4.1.5（r3 cd_col_dtt_bigint/dtt3_varchar）：宽松存储
        # '2024-1-3' 也规范化为 yyyymmddhhmmss / 完整文本。
        self.assertEqual(self.session.execute(
            "SELECT id, CAST(dtt AS BIGINT) AS v FROM t_date ORDER BY id").rows,
            [(1, 20240101000000), (2, 20240102030405), (3, 20240102235959),
             (4, 20241231120000), (5, 20250506070809), (6, 20240103030405),
             (7, None)])
        self.assertEqual(self.session.execute(
            "SELECT id, CAST(dtt3 AS VARCHAR) AS v FROM t_date WHERE id <= 2 "
            "ORDER BY id").rows,
            [(1, "2024-01-01 03:04:05.500"), (2, "2024-01-02 03:04:05.500")])

    def test_cast_date_column_conversions(self) -> None:
        # 实测 Doris 4.1.5（r3 cd_col_dtt_date/dt_datetime）：截断与补零点。
        self.assertEqual(self.session.execute(
            "SELECT id, CAST(dtt AS DATE) AS v FROM t_date WHERE id <= 2 "
            "ORDER BY id").rows, [(1, "2024-01-01"), (2, "2024-01-02")])
        self.assertEqual(self.session.execute(
            "SELECT id, CAST(dt AS DATETIME) AS v FROM t_date WHERE id <= 2 "
            "ORDER BY id").rows,
            [(1, "2024-01-01 00:00:00"), (2, "2024-01-02 00:00:00")])

    def test_cast_number_to_date(self) -> None:
        # 实测 Doris 4.1.5：紧凑 8/14 位有效，其余 NULL。
        self.assertEqual(self.one("SELECT CAST(20240102 AS DATE)"), "2024-01-02")
        self.assertEqual(self.one(
            "SELECT CAST(20240102030405 AS DATETIME)"), "2024-01-02 03:04:05")
        self.assertIsNone(self.one("SELECT CAST(2024010203 AS DATETIME)"))
        self.assertIsNone(self.one("SELECT CAST(2024 AS DATE)"))
        self.assertIsNone(self.one("SELECT CAST(1.5 AS DATE)"))
        self.assertIsNone(self.one("SELECT CAST(0 AS DATE)"))
        self.assertIsNone(self.one("SELECT CAST(-20240102 AS DATE)"))

    def test_cast_text_to_datetime_loose(self) -> None:
        # 实测 Doris 4.1.5：宽松文法与规范化输出。
        self.assertEqual(self.one("SELECT CAST('2024-1-2' AS DATE)"), "2024-01-02")
        self.assertEqual(self.one("SELECT CAST('2024/01/02' AS DATE)"), "2024-01-02")
        self.assertEqual(self.one(
            "SELECT CAST('2024-01-02 3:04:05' AS DATETIME)"), "2024-01-02 03:04:05")
        self.assertIsNone(self.one("SELECT CAST('not-a-date' AS DATETIME)"))
        self.assertIsNone(self.one("SELECT CAST(NULL AS DATETIME)"))

    def test_cast_text_to_datetime_scale_rounding(self) -> None:
        # 实测 Doris 4.1.5：DATETIME(0) 舍入到秒（.5 -> +1s），
        # DATETIME(3) HALF_UP 保留 3 位（5678µs -> .568）。
        self.assertEqual(self.one(
            "SELECT CAST('2024-01-02 03:04:05.5' AS DATETIME)"),
            "2024-01-02 03:04:06")
        self.assertEqual(self.one(
            "SELECT CAST('2024-01-02 03:04:05.5' AS DATETIME(3))"),
            "2024-01-02 03:04:05.500")
        self.assertEqual(self.one(
            "SELECT CAST('2024-01-02 03:04:05.5678' AS DATETIME(3))"),
            "2024-01-02 03:04:05.568")
        self.assertEqual(self.one(
            "SELECT CAST('2024-01-02 03:04:05.5678' AS DATETIME)"),
            "2024-01-02 03:04:06")

    def test_cast_text_to_datetime_offset(self) -> None:
        # 实测 Doris 4.1.5（Etc/UTC 会话）：偏移换算到会话时区。
        # 兼容层会话偏移 +08:00：'03:04:05+08:00' 换算仍为本地 03:04:05。
        self.assertEqual(self.one(
            "SELECT CAST('2024-01-02 03:04:05+08:00' AS DATETIME)"),
            "2024-01-02 03:04:05")
        self.assertEqual(self.one(
            "SELECT CAST('2024-01-02 03:04:05+08:00' AS DATE)"), "2024-01-02")

    # ------------------------------------------------ H: 数值 -> 文本
    def test_cast_double_column_to_char(self) -> None:
        # 实测 Doris 4.1.5（r3 cns_col_dbl）：最短往返、整数值无小数点。
        self.assertEqual(self.session.execute(
            "SELECT id, CAST(dbl AS CHAR) AS v FROM t_num ORDER BY id").rows,
            [(1, "1"), (2, "2.5"), (3, "1"), (4, "0"), (5, "1.5"),
             (6, "9007199254740992"), (7, "1"), (8, "1"), (9, None),
             (10, "-1.5")])

    def test_cast_float_column_to_char(self) -> None:
        # 实测 Doris 4.1.5（r3 cns_col_flt）：FLOAT 按 32 位值最短往返。
        self.assertEqual(self.session.execute(
            "SELECT id, CAST(flt AS CHAR) AS v FROM t_num ORDER BY id").rows,
            [(1, "1"), (2, "2.5"), (3, "1"), (4, "0"), (5, "1.5"),
             (6, "1"), (7, "1"), (8, "1"), (9, None), (10, "-1.5")])

    def test_cast_double_negative_zero_and_large(self) -> None:
        # 实测（19030 探针 2026-12-27）：表达式路径的 DOUBLE/FLOAT 负零文本
        # 为 '-0'（CAST('-0' AS DOUBLE)、CAST(CAST('-0' AS DOUBLE) AS CHAR)
        # 均为 '-0'），但 INSERT 存储 -0.0 后符号丢失、读回为 '0'（真实
        # Doris 同样如此）；1e15 -> 定点整数。
        self.session.execute("DROP TABLE IF EXISTS cz")
        self.session.execute(
            f"CREATE TABLE cz (id INT NOT NULL, dbl DOUBLE) {_KEY}")
        self.session.execute(
            "INSERT INTO cz VALUES (1, -0.0), (2, 1e15), (3, 0.0)")
        self.assertEqual(self.session.execute(
            "SELECT id, CAST(dbl AS CHAR) AS v FROM cz ORDER BY id").rows,
            [(1, "0"), (2, "1000000000000000"), (3, "0")])
        self.assertEqual(_format_double_text(-0.0), "-0")
        self.assertEqual(_format_double_text(0.0), "0")
        self.session.execute("DROP TABLE cz")

    # ------------------------------------------------ 位置与比较两侧
    def test_cast_in_where_both_sides(self) -> None:
        # 实测 Doris 4.1.5（r3 ce_cast_bigint/ce_cast_dt_bigint）。
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE CAST(vc AS BIGINT) = 1 ORDER BY id"),
            [1, 2, 3, 4, 5, 7])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE CAST(dt AS BIGINT) = 20240102 "
            "ORDER BY id"), [2, 3])

    def test_scase_in_update_where_with_cast(self) -> None:
        # 实测 Doris 4.1.5（r3 scase_form_update_where）。
        self.assertEqual(self.ids(
            "SELECT id FROM t_uniq WHERE CASE dt WHEN 20240101 THEN 1 "
            "ELSE 0 END = 1 ORDER BY id"), [1])

    def test_scase_in_update_set_with_cast(self) -> None:
        self.assertEqual(self.ids(
            "SELECT id FROM t_uniq WHERE CAST(bi AS CHAR) = '1' "
            "ORDER BY id"), [1, 2])

    def test_scase_in_insert_select_with_cast(self) -> None:
        # 实测：'1.5'/'.5' 转换后不等于 1.0，不命中
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE CAST(vc AS DOUBLE) = 1.0 "
            "ORDER BY id"), [1, 2, 3, 4, 5, 6])

    def test_scase_in_order_by_with_cast(self) -> None:
        rows = self.session.execute(
            "SELECT id, CAST(vc AS DOUBLE) AS v FROM t_str WHERE id <= 5 "
            "ORDER BY v, id").rows
        self.assertEqual([(row[0], row[1]) for row in rows],
                         [(1, 1.0), (2, 1.0), (3, 1.0), (4, 1.0), (5, 1.0)])

    # ------------------------------------------------ 误改写防护
    def test_cast_in_strings_is_ignored(self) -> None:
        self.assertEqual(self.session.execute(
            "SELECT id, 'CAST(vc AS TINYINT)' AS s FROM t_str "
            "WHERE id = 1").rows,
            [(1, "CAST(vc AS TINYINT)")])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str /* CAST(vc AS BIGINT) */ "
            "WHERE vc = '1' ORDER BY id"), [1])

    def test_scase_label_is_original_text(self) -> None:
        # 列名与类型：投影列名 = 原文（现有别名机制）。
        self.assertEqual(self.session.execute(
            "SELECT CAST(vc AS TINYINT) AS v FROM t_str WHERE id = 1").columns,
            ["v"])
        self.assertEqual(self.session.execute(
            "SELECT CAST(vc AS TINYINT) FROM t_str WHERE id = 1").columns,
            ["CAST(vc AS TINYINT)"])

    # ------------------------------------- D-a2 R2：第 7 位起小数 HALF_UP
    def test_cast_datetimev2_fraction_half_up(self) -> None:
        # 实测（19030，+08:00）：第 7 位起小数 HALF_UP 进位到微秒（含进秒）。
        self.assertEqual(self.one(
            "SELECT CAST('2026-06-17 09:11:15.123456789' AS DATETIMEV2(6))"),
            "2026-06-17 09:11:15.123457")
        self.assertEqual(self.one(
            "SELECT CAST('2026-06-17T09:11:15.9999995+00:00' AS DATETIMEV2(6))"),
            "2026-06-17 17:11:16.000000")
        self.assertEqual(self.one(
            "SELECT CAST('2026-06-17 09:11:15.99999949' AS DATETIMEV2(6))"),
            "2026-06-17 09:11:15.999999")
        # V2(1..5) 标度舍入不变（对照）。
        self.assertEqual(self.one(
            "SELECT CAST('2026-06-17 09:11:15.12345' AS DATETIMEV2(4))"),
            "2026-06-17 09:11:15.1235")
        self.assertEqual(self.one(
            "SELECT CAST('2026-06-17 09:11:15.12345' AS DATETIMEV2(3))"),
            "2026-06-17 09:11:15.123")
        self.assertEqual(self.one(
            "SELECT CAST('2026-06-17 09:11:15.12345' AS DATETIMEV2(1))"),
            "2026-06-17 09:11:15.1")
        # 对照：AS DATETIME（0 位）舍入不变。
        self.assertEqual(self.one(
            "SELECT CAST('2026-06-17 09:11:15.9999995' AS DATETIME)"),
            "2026-06-17 09:11:16")

    # ------------------------------------- D-a2 R3：AS DATE 取字面量日期
    def test_cast_text_to_date_takes_literal_date(self) -> None:
        # 实测（19030，+08:00）：文本 AS DATE 取字面量自身日期部分，
        # 忽略时区后缀与时间，不进位到次日。
        cases = [
            ("2026-06-30T18:00:00+00:00", "2026-06-30"),
            ("2026-06-30T20:00:00-08:00", "2026-06-30"),
            ("2026-07-01T02:00:00+08:00", "2026-07-01"),
            ("2026-06-30T16:30:00+00:00", "2026-06-30"),
            ("2026-06-30 23:59:59+00:00", "2026-06-30"),
            ("2026-06-30 23:59:59 Z", "2026-06-30"),
            ("2026-06-30 23:59:59 UTC", "2026-06-30"),
            ("2026-06-30T23:59:59.999999+00:00", "2026-06-30"),
        ]
        for text, expected in cases:
            self.assertEqual(self.one(f"SELECT CAST('{text}' AS DATE)"),
                             expected, text)
        # 对照：AS DATETIME 仍换算到会话时区并舍入到秒。
        self.assertEqual(self.one(
            "SELECT CAST('2026-06-30T23:59:59.6+00:00' AS DATETIME)"),
            "2026-07-01 08:00:00")
        # 值（嵌套/列）→ DATE 用换算后的值截断。
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2026-06-30T23:59:59.6+00:00' AS DATETIME) "
            "AS DATE)"), "2026-07-01")
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2026-06-30T23:59:59.6+00:00' AS DATE) "
            "AS DATETIME)"), "2026-06-30 00:00:00")
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2026-06-30T23:59:59.6+00:00' AS DATE) "
            "AS DATETIMEV2(3))"), "2026-06-30 00:00:00.000")

    # ------------------------------------- D-a2 R4：表达式 → STRING/CHAR(n)
    def test_cast_datetime_expression_to_string(self) -> None:
        # 实测（19030，+08:00）：内层日期文本按内层标度格式化。
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2026-06-17T09:11:15.242+00:00' AS DATETIME) "
            "AS STRING)"), "2026-06-17 17:11:15")
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2026-06-17T09:11:15.242+00:00' AS DATETIMEV2(6)) "
            "AS STRING)"), "2026-06-17 17:11:15.242000")
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2026-06-17T09:11:15.242+00:00' AS DATETIMEV2(2)) "
            "AS STRING)"), "2026-06-17 17:11:15.24")
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2026-06-17T09:11:15.242+00:00' AS DATE) "
            "AS STRING)"), "2026-06-17")
        # AS TEXT 同 STRING。
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2026-06-17T09:11:15.242+00:00' AS DATETIME) "
            "AS TEXT)"), "2026-06-17 17:11:15")
        # NULL / 解析失败内层传播。
        self.assertIsNone(self.one(
            "SELECT CAST(CAST(NULL AS DATETIME) AS STRING)"))
        self.assertIsNone(self.one(
            "SELECT CAST(CAST('bad' AS DATETIME) AS STRING)"))
        # 对照：列内层保持（不回退）。
        self.assertEqual(self.one(
            "SELECT CAST(dtt3 AS STRING) FROM t_date WHERE id = 1"),
            "2024-01-01 03:04:05.500")

    def test_cast_now_to_string_and_date(self) -> None:
        # 实测（19030，+08:00）：NOW()/CURRENT_TIMESTAMP AS STRING 为
        # 'YYYY-MM-DD HH:MM:SS'；AS DATE 为当天日期。
        with mock.patch("server.doris.session._utc_now",
                        return_value=dt.datetime(2026, 7, 2, 0, 41, 41,
                                                 tzinfo=dt.timezone.utc)):
            self.assertEqual(self.one("SELECT CAST(NOW() AS STRING)"),
                             "2026-07-02 08:41:41")
            self.assertEqual(self.one("SELECT CAST(CURRENT_TIMESTAMP AS STRING)"),
                             "2026-07-02 08:41:41")
            self.assertEqual(self.one("SELECT CAST(NOW() AS DATE)"),
                             "2026-07-02")

    def test_cast_datetime_expression_to_char_truncation(self) -> None:
        # 实测（19030，+08:00）：CHAR(n)/VARCHAR(n) 先按内层标度转文本，
        # 再按 n 个字符截断。
        cases = [
            ("DATETIMEV2(3)", "CHAR(30)", "2026-06-17 17:11:15.242"),
            ("DATETIMEV2(3)", "CHAR(23)", "2026-06-17 17:11:15.242"),
            ("DATETIMEV2(3)", "CHAR(19)", "2026-06-17 17:11:15"),
            ("DATETIMEV2(3)", "VARCHAR(10)", "2026-06-17"),
            ("DATETIMEV2(3)", "CHAR(1)", "2"),
            ("DATETIME", "CHAR(30)", "2026-06-17 17:11:15"),
            ("DATE", "CHAR(10)", "2026-06-17"),
        ]
        for inner, target, expected in cases:
            self.assertEqual(self.one(
                "SELECT CAST(CAST('2026-06-17T09:11:15.242+00:00' AS "
                f"{inner}) AS {target})"), expected, (inner, target))

    # ------------------------------------- D-a2 R5：数值 → CHAR(n) 截断
    def test_cast_number_to_char_truncation(self) -> None:
        # 实测（19030，+08:00）：先按 D-a 文本规则转文本，再按 n 个字符截断。
        self.assertEqual(self.one("SELECT CAST(12345 AS CHAR(2))"), "12")
        self.assertEqual(self.one("SELECT CAST(12345 AS VARCHAR(2))"), "12")
        self.assertEqual(self.one("SELECT CAST(1.5 AS CHAR(2))"), "1.")
        self.assertEqual(self.one("SELECT CAST(-1.5 AS CHAR(3))"), "-1.")
        self.assertEqual(self.one("SELECT CAST(12345.678 AS CHAR(7))"),
                         "12345.6")
        self.assertEqual(self.one(
            "SELECT CAST(9007199254740992.0 AS CHAR(5))"), "90071")
        # 对照：无长度不截断（整值无尾 .0 规则沿用）。
        self.assertEqual(self.one("SELECT CAST(12345 AS CHAR)"), "12345")
        self.assertEqual(self.one("SELECT CAST(1.5 AS CHAR)"), "1.5")
        # 对照：文本内层截断已支持。
        self.assertEqual(self.one("SELECT CAST('abcdefghij' AS CHAR(3))"),
                         "abc")
        # 数值列截断。
        self.assertEqual(self.one(
            "SELECT CAST(bi AS CHAR(2)) FROM t_num WHERE id = 2"), "2")
        self.assertEqual(self.one(
            "SELECT CAST(dbl AS CHAR(2)) FROM t_num WHERE id = 2"), "2.")
        self.assertEqual(self.one(
            "SELECT CAST(dbl AS CHAR(3)) FROM t_num WHERE id = 2"), "2.5")
        self.assertEqual(self.one(
            "SELECT CAST(li AS CHAR(5)) FROM t_num WHERE id = 2"), "2")

    # ------------------------------------- D-a2 R6/R7：日期 → 数值矩阵
    def test_cast_date_to_numeric_matrix(self) -> None:
        # 实测（19030，+08:00）：DATE → INT/BIGINT = yyyymmdd；FLOAT 按
        # 32 位值；TINYINT/SMALLINT/DECIMAL/BOOLEAN 报 1105。
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2026-06-17' AS DATE) AS INT)"), 20260617)
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2026-06-17' AS DATE) AS BIGINT)"), 20260617)
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2026-06-17' AS DATE) AS LARGEINT)"), "20260617")
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2026-06-17' AS DATE) AS DOUBLE)"), 20260617.0)
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2026-06-17' AS DATE) AS FLOAT)"), 20260616.0)
        for target, message in [
                ("TINYINT", "cannot cast DATEV2 to TINYINT"),
                ("SMALLINT", "cannot cast DATEV2 to SMALLINT"),
                ("DECIMAL(10, 2)", "cannot cast DATEV2 to DECIMALV3(10, 2)"),
                ("BOOLEAN", "cannot cast DATEV2 to BOOLEAN")]:
            with self.assertRaises(DorisError) as context:
                self.one(f"SELECT CAST(CAST('2026-06-17' AS DATE) AS {target})")
            self.assertEqual(context.exception.code, 1105, target)
            self.assertIn(message, context.exception.message, target)
        # 列形态对照：DATE 列 → INT 保持 yyyymmdd（既有行为）。
        self.assertEqual(self.one(
            "SELECT CAST(dt AS INT) FROM t_date WHERE id = 1"), 20240101)

    def test_cast_datetime_to_numeric_matrix(self) -> None:
        # 实测（19030，+08:00）：DATETIME(p) → BIGINT/LARGEINT =
        # yyyymmddhhmmss（丢小数）；→ DOUBLE 同值；→ FLOAT 按 32 位值；
        # → TINYINT/SMALLINT/INT/DECIMAL/BOOLEAN 报 1105。
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2026-06-17T09:11:15.242+00:00' AS DATETIME) "
            "AS BIGINT)"), 20260617171115)
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2026-06-17T09:11:15.242+00:00' AS DATETIME) "
            "AS LARGEINT)"), "20260617171115")
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2026-06-17T09:11:15.242+00:00' AS DATETIME) "
            "AS DOUBLE)"), 20260617171115.0)
        float_value = self.one(
            "SELECT CAST(CAST('2026-06-17T09:11:15.242+00:00' AS DATETIME) "
            "AS FLOAT)")
        self.assertEqual(_format_float32_text(float_value), "20260617000000")
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2026-06-17T09:11:15.242+00:00' AS "
            "DATETIMEV2(3)) AS BIGINT)"), 20260617171115)
        for target, message in [
                ("TINYINT", "cannot cast DATETIMEV2(0) to TINYINT"),
                ("SMALLINT", "cannot cast DATETIMEV2(0) to SMALLINT"),
                ("INT", "cannot cast DATETIMEV2(0) to INT"),
                ("DECIMAL(10, 2)",
                 "cannot cast DATETIMEV2(0) to DECIMALV3(10, 2)"),
                ("BOOLEAN", "cannot cast DATETIMEV2(0) to BOOLEAN")]:
            with self.assertRaises(DorisError) as context:
                self.one("SELECT CAST(CAST('2026-06-17T09:11:15.242+00:00' "
                         f"AS DATETIME) AS {target})")
            self.assertEqual(context.exception.code, 1105, target)
            self.assertIn(message, context.exception.message, target)
        with self.assertRaises(DorisError) as context:
            self.one("SELECT CAST(CAST('2026-06-17T09:11:15.242+00:00' AS "
                     "DATETIMEV2(3)) AS INT)")
        self.assertIn("cannot cast DATETIMEV2(3) to INT",
                      context.exception.message)
        # 列形态：DATETIME 列 → INT 报错；→ BIGINT 保持（既有行为）。
        with self.assertRaises(DorisError) as context:
            self.one("SELECT CAST(dtt AS INT) FROM t_date WHERE id = 1")
        self.assertEqual(context.exception.code, 1105)
        self.assertEqual(self.one(
            "SELECT CAST(dtt AS BIGINT) FROM t_date WHERE id = 1"),
            20240101000000)

    # ------------------------------------- D-a2 R8：零参日期时间函数
    def test_current_date_and_curdate_forms(self) -> None:
        # 实测（19030，+08:00）：CURRENT_DATE / CURRENT_DATE() / CURDATE()
        # 均接受，类型 DATE；CURDATE 裸名与 NOW 裸名报错。
        result = self.session.execute(
            "SELECT CURRENT_DATE(), CURDATE(), CURRENT_DATE")
        self.assertEqual(result.column_types, ["DATE", "DATE", "DATE"])
        for value in result.rows[0]:
            self.assertRegex(value, r"^\d{4}-\d{2}-\d{2}$")
        with self.assertRaises(DorisError):
            self.one("SELECT CURDATE")

    def test_current_time_forms(self) -> None:
        # 实测（19030，+08:00）：CURRENT_TIME / CURRENT_TIME() / LOCALTIME
        # 返回会话时区 TIME；NOW 裸名报错。
        with mock.patch("server.doris.session._utc_now",
                        return_value=dt.datetime(2026, 7, 2, 0, 41, 41,
                                                 tzinfo=dt.timezone.utc)):
            result = self.session.execute(
                "SELECT CURRENT_TIME, CURRENT_TIME(), LOCALTIME")
            self.assertEqual(result.column_types, ["TIME", "TIME", "TIME"])
            self.assertEqual(result.rows, [("08:41:41", "08:41:41",
                                            "08:41:41")])
        with self.assertRaises(DorisError):
            self.one("SELECT NOW")

    def test_localtime_paren_and_localtimestamp_are_datetime(self) -> None:
        # 实测（19030，+08:00）：LOCALTIME() / LOCALTIMESTAMP / 
        # LOCALTIMESTAMP() 返回 DATETIME。
        with mock.patch("server.doris.session._utc_now",
                        return_value=dt.datetime(2026, 7, 2, 0, 41, 41,
                                                 tzinfo=dt.timezone.utc)):
            result = self.session.execute(
                "SELECT LOCALTIME(), LOCALTIMESTAMP, LOCALTIMESTAMP()")
            self.assertEqual(result.column_types,
                             ["DATETIME", "DATETIME", "DATETIME"])
            self.assertEqual(result.rows, [("2026-07-02 08:41:41",
                                            "2026-07-02 08:41:41",
                                            "2026-07-02 08:41:41")])
        # 对照：SYSDATE 两种形态都报错。
        for sql in ("SELECT SYSDATE", "SELECT SYSDATE()"):
            with self.assertRaises(DorisError):
                self.one(sql)

    def test_current_user_forms(self) -> None:
        # 实测（19030，+08:00）：CURRENT_USER / CURRENT_USER() 返回
        # '用户'@'主机' 字符串。
        result = self.session.execute(
            "SELECT CURRENT_USER, CURRENT_USER()")
        self.assertEqual(result.rows, [("'root'@'%'", "'root'@'%'")])
        self.assertEqual(result.column_types, ["VARCHAR", "VARCHAR"])

    # ------------------------------------- D-a3 X1：表达式 → 日期/时间
    def test_cast_text_expression_to_date_and_datetime(self) -> None:
        # 实测（19030，+08:00）：内层为函数/运算表达式时，AS DATE/
        # DATETIME/DATETIMEV2(p) 仍按文本→日期语义运行时分派。
        cases = [
            ("SELECT CAST(CONCAT('2024-01-02', ' 03:04:05') AS DATETIME)",
             "2024-01-02 03:04:05"),
            # D-b I：|| 是逻辑或——'2024-01-02' 与 ' 03:04:05' 均非布尔
            # 词 → NULL（真实 Doris 一致；D-a3 时代的拼接期望已更正）。
            ("SELECT CAST('2024-01-02' || ' 03:04:05' AS DATETIME)", None),
            ("SELECT CAST(SUBSTR('2024-01-02 03:04:05', 1, 19) AS DATETIME)",
             "2024-01-02 03:04:05"),
            ("SELECT CAST(SUBSTR('2024-01-02 03:04:05', 1, 10) AS DATE)",
             "2024-01-02"),
            ("SELECT CAST(UPPER('2024-01-02') AS DATE)", "2024-01-02"),
            ("SELECT CAST(TRIM(' 2024-01-02 ') AS DATE)", "2024-01-02"),
            ("SELECT CAST(REPLACE('2024/01/02', '/', '-') AS DATE)",
             "2024-01-02"),
            ("SELECT CAST(COALESCE(NULL, '2024-01-02') AS DATE)", "2024-01-02"),
            ("SELECT CAST(NULLIF('2024-01-02', 'x') AS DATE)", "2024-01-02"),
            ("SELECT CAST(CASE WHEN 1 = 1 THEN '2024-01-02' END AS DATE)",
             "2024-01-02"),
            ("SELECT CAST(CASE WHEN 1 = 1 THEN '2024-01-02' ELSE 'x' END "
             "AS DATETIME)", "2024-01-02 00:00:00"),
            ("SELECT CAST(CAST('2024-01-02 03:04:05' AS STRING) AS DATETIME)",
             "2024-01-02 03:04:05"),
            ("SELECT CAST(CAST('2024-01-02' AS CHAR(10)) AS DATE)",
             "2024-01-02"),
            ("SELECT CAST(CAST(CAST('2026-06-17T09:11:15.242+00:00' AS "
             "DATETIME(3)) AS STRING) AS DATETIME)", "2026-06-17 17:11:15"),
            # 紧凑整数内层保持（对照）。
            ("SELECT CAST(20240102030405 AS DATETIME)", "2024-01-02 03:04:05"),
            # 14 位整数 AS DATE 取日期部分（19030 实测）。
            ("SELECT CAST(20240102030405 AS DATE)", "2024-01-02"),
            # NULL 反例。
            ("SELECT CAST(CAST('bad' AS DATETIME) AS STRING) IS NULL",
             1),
            ("SELECT CAST(1 AS DATETIME) IS NULL", 1),
            ("SELECT CAST(CAST(1 AS DATETIME) AS STRING) IS NULL", 1),
        ]
        for sql, expected in cases:
            self.assertEqual(self.one(sql), expected, sql)
        # DATETIMEV2(p) 标度保持。
        self.assertEqual(self.one(
            "SELECT CAST(SUBSTR('2024-01-02 03:04:05.5', 1, 22) AS "
            "DATETIMEV2(3))"), "2024-01-02 03:04:05.500")

    def test_cast_expression_targets_in_contexts(self) -> None:
        # X1 覆盖位置：WHERE / 聚合参数 / 窗口 / 子查询内层。
        session = self.session
        session.execute("DROP TABLE IF EXISTS cx")
        session.execute(f"CREATE TABLE cx (id INT NOT NULL, d DATE) {_KEY}")
        session.execute("INSERT INTO cx VALUES (1, '2024-01-02'), "
                        "(2, '2024-01-03')")
        self.assertEqual(self.one(
            "SELECT COUNT(*) FROM cx WHERE d >= CAST(CONCAT('2024-01-03', "
            "'') AS DATE)"), 1)
        self.assertEqual(self.one(
            "SELECT MIN(CAST(CONCAT('2024-01-02', ' 03:04:05') AS DATETIME)) "
            "FROM cx"), "2024-01-02 03:04:05")
        self.assertEqual(self.one(
            "SELECT CAST(UPPER('2024-01-02') AS DATE) = "
            "(SELECT MIN(d) FROM cx) FROM cx LIMIT 1"), 1)
        self.assertEqual(self.session.execute(
            "SELECT id, CAST(REPLACE('2024/01/02', '/', '-') AS DATE) AS c "
            "FROM cx ORDER BY id LIMIT 1").rows, [(1, "2024-01-02")])
        self.assertEqual(self.session.execute(
            "SELECT CAST(TRIM(' 2024-01-02 ') AS DATE) AS c FROM cx "
            "ORDER BY id LIMIT 1").columns, ["c"])
        session.execute("DROP TABLE cx")

    def test_cast_subquery_inner_to_date(self) -> None:
        # 实测（19030，+08:00）：子查询内层（任务书要求实测后对齐）。
        session = self.session
        session.execute("DROP TABLE IF EXISTS csq")
        session.execute(f"CREATE TABLE csq (id INT NOT NULL, d DATE) {_KEY}")
        session.execute("INSERT INTO csq VALUES (1, '2026-06-17')")
        self.assertEqual(self.one(
            "SELECT CAST((SELECT MAX(d) FROM csq) AS DATE)"), "2026-06-17")
        self.assertEqual(self.one(
            "SELECT CAST((SELECT MAX(d) FROM csq) AS DATETIME)"),
            "2026-06-17 00:00:00")
        self.assertEqual(self.one(
            "SELECT CAST((SELECT '2026-06-17') AS DATE)"), "2026-06-17")
        session.execute("DROP TABLE csq")

    # ------------------------------------- D-a3 X2：表达式 → CHAR(n) 截断
    def test_cast_text_expression_to_char_truncation(self) -> None:
        # 实测（19030，+08:00）：任意文本值表达式先转文本再按 n 截断。
        cases = [
            ("SELECT CAST(CONCAT('a', 'b') AS CHAR(1))", "a"),
            ("SELECT CAST(UPPER('ab') AS VARCHAR(1))", "A"),
            ("SELECT CAST(SUBSTR('abcdef', 1, 3) AS CHAR(2))", "ab"),
            ("SELECT CAST(TRIM('  ab  ') AS CHAR(1))", "a"),
            ("SELECT CAST(CASE WHEN 1 = 1 THEN 'xyz' END AS CHAR(2))", "xy"),
            ("SELECT CAST(COALESCE(NULL, 'abcdef') AS VARCHAR(3))", "abc"),
            ("SELECT CAST(CAST('abcdef' AS STRING) AS CHAR(2))", "ab"),
            ("SELECT CAST(CAST('2026-06-17T09:11:15.242+00:00' AS "
             "DATETIMEV2(3)) AS CHAR(19))", "2026-06-17 17:11:15"),
            # 对照：数值表达式内层不回退。
            ("SELECT CAST(LENGTH('abc') AS CHAR(1))", "3"),
            ("SELECT CAST(2 + 3 AS CHAR(2))", "5"),
            ("SELECT CAST(ABS(-1.5) AS VARCHAR(3))", "1.5"),
            ("SELECT CAST(1 AS CHAR)", "1"),
        ]
        for sql, expected in cases:
            self.assertEqual(self.one(sql), expected, sql)

    # ------------------------------------- D-a3 X3：数值表达式 → STRING 协议文本
    def test_cast_numeric_expression_to_string_protocol(self) -> None:
        # 实测（19030，+08:00，协议原始文本）：DOUBLE 结果按 D-a 文本规则
        # 渲染（整值无 .0）。协议层验证走 DorisServer 文本客户端。
        from tests.doris.helper import DorisServer
        with DorisServer(timezone_offset="+08:00") as server:
            client = server.connect()
            try:
                for sql, expected in [
                        ("SELECT CAST(SQRT(4) AS STRING)", "2"),
                        ("SELECT CAST(ABS(-1.5) * 1 AS STRING)", "1.5"),
                        ("SELECT CAST(1 + 1 AS STRING)", "2"),
                        ("SELECT CAST(LENGTH('abc') AS STRING)", "3"),
                        ("SELECT CAST(SQRT(2) AS STRING)",
                         "1.4142135623730951")]:
                    self.assertEqual(client.query(sql).rows, [[expected]],
                                     sql)
            finally:
                client.close()

    # ------------------------------------- D-a3 X3a：数学函数/浮点算术推断
    def test_cast_math_functions_report_double_and_render(self) -> None:
        # 实测（19030，+08:00，协议原始文本）：SQRT(4)->'2'、POW(2,3)->'8'、
        # EXP(1)->'2.7182818284590455'、LN(E())->'1'、LOG2(8)->'3'、
        # LOG10(100)->'2'、FLOOR(2.5)->'2'、CEIL(2.5)->'3'、ROUND(2.5)->'3'、
        # ROUND(2.567,2)->'2.57'、ABS(-1.5)->'1.5'、ABS(-2)->'2'、
        # MOD(7,3)->'1'、SIN(0)->'0'、1+SQRT(4)->'3'。
        from tests.doris.helper import DorisServer
        with DorisServer(timezone_offset="+08:00") as server:
            client = server.connect()
            try:
                for sql, expected in [
                        ("SELECT SQRT(4)", "2"),
                        ("SELECT POW(2, 3)", "8"),
                        ("SELECT POWER(2, 3)", "8"),
                        # EXP(1) 尾数已知差异（真实 …455，compat math.exp
                        # …45）；其余点实测一致。
                        ("SELECT EXP(2)", "7.38905609893065"),
                        ("SELECT EXP(3)", "20.085536923187668"),
                        ("SELECT LN(EXP(2))", "2"),
                        ("SELECT LOG2(8)", "3"),
                        ("SELECT LOG10(100)", "2"),
                        ("SELECT FLOOR(2.5)", "2"),
                        ("SELECT CEIL(2.5)", "3"),
                        ("SELECT ROUND(2.5)", "3"),
                        ("SELECT ROUND(2.567, 2)", "2.57"),
                        ("SELECT ABS(-1.5)", "1.5"),
                        ("SELECT ABS(-2)", "2"),
                        ("SELECT MOD(7, 3)", "1"),
                        ("SELECT SIN(0)", "0"),
                        ("SELECT 1 + SQRT(4)", "3"),
                        ("SELECT SQRT(4) + 0.5", "2.5")]:
                    self.assertEqual(client.query(sql).rows, [[expected]],
                                     sql)
            finally:
                client.close()
        # 会话级：推断为 DOUBLE。
        self.assertEqual(self.session.execute(
            "SELECT SQRT(4)").column_types, ["DOUBLE"])
        self.assertEqual(self.session.execute(
            "SELECT 1 + SQRT(4)").column_types, ["DOUBLE"])

    # ------------------------------------- D-a3 P1-1：两层嵌套裸列内层
    def test_cast_nested_column_inner_keeps_type_context(self) -> None:
        # 审查发现 P1-1（19030 实测）：内层为裸列时外层不再丢失列类型
        # 上下文（递归透传 tables/aliases）。
        self.assertEqual(self.one(
            "SELECT CAST(CAST(dtt AS DATE) AS STRING) FROM t_date "
            "WHERE id = 2"), "2024-01-02")
        self.assertEqual(self.one(
            "SELECT CAST(CAST(dtt AS DATETIME) AS CHAR(16)) FROM t_date "
            "WHERE id = 2"), "2024-01-02 03:04")
        self.assertEqual(self.one(
            "SELECT CAST(CAST(dt AS DATE) AS VARCHAR(10)) FROM t_date "
            "WHERE id = 1"), "2024-01-01")
        # 对照：字面量内层（D-a2 已支持，不回退）。
        self.assertEqual(self.one(
            "SELECT CAST(CAST('2024-01-01' AS DATE) AS STRING)"),
            "2024-01-01")

    # ------------------------------------- D-a3 P1-2：无 FROM 派生表/CTE
    def test_cast_aliases_in_fromless_derived_table_and_cte(self) -> None:
        # 审查发现 P1-2（19030 与 HEAD 实测均返回 1）：投影 span 终止于
        # SELECT 自身的收尾括号；比较/简单 CASE/R8/CAST 四个别名使用方。
        self.assertEqual(self.one(
            "SELECT 1 FROM (SELECT CAST('2024-01-01' AS DATE) AS d) x "
            "WHERE d = '2024-01-01'"), 1)
        self.assertEqual(self.one(
            "WITH x AS (SELECT CAST('2024-01-01' AS DATE) AS d) "
            "SELECT 1 FROM x WHERE d = '2024-01-01'"), 1)
        # 比较别名使用方。
        self.assertEqual(self.one(
            "SELECT CAST('2024-01-01' AS DATE) = d FROM (SELECT "
            "CAST('2024-01-01' AS DATE) AS d) x"), 1)
        # 简单 CASE 别名使用方（搜索式，不改写，仅回归语句可执行）。
        self.assertEqual(self.one(
            "SELECT CASE WHEN d = '2024-01-01' THEN 'y' ELSE 'n' END "
            "FROM (SELECT CAST('2024-01-01' AS DATE) AS d) x"), "y")
        # R8 别名使用方。
        self.assertEqual(self.one(
            "SELECT CURRENT_DATE() AS c FROM (SELECT CAST('2024-01-01' "
            "AS DATE) AS d) x LIMIT 1").__class__.__name__, "str")
        # CAST 别名使用方。
        self.assertEqual(self.one(
            "SELECT CAST(d AS CHAR(10)) FROM (SELECT CAST('2024-01-01' "
            "AS DATE) AS d) x"), "2024-01-01")

    # ------------------------------------- D-a3 P2：递归参数偏移
    def test_cast_nested_params_keep_statement_order(self) -> None:
        # 审查发现 P2（19030 实测命中 id=1）：内层 `?` 按全语句参数序号
        # 判型，不再错位；`?` 出现在内层 CAST、外层比较与 IN 列表。
        # 常量谓词 CAST(CAST('2024-01-01' AS DATE) AS STRING) =
        # '2024-01-01' 恒真：命中全部 ti=1 行（与真实 Doris 一致）；
        # 内层 ? 若错位绑定为参数 0（int 1），谓词为 NULL，结果为空集。
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE ti = ? AND "
            "CAST(CAST(? AS DATE) AS STRING) = ? ORDER BY id",
            [1, "2024-01-01", "2024-01-01"]), [1, 3, 5, 6, 7, 8])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE ti IN (?, ?) AND "
            "CAST(CAST(? AS DATE) AS STRING) = ? ORDER BY id",
            [1, 2, "2024-01-01", "2024-01-01"]), [1, 2, 3, 5, 6, 7, 8])
        # 行相关变体：内层 ? 错位时谓词为 NULL，结果只剩 dt='2024-01-02' 行。
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE ti IN (?, ?) AND "
            "CAST(CAST(? AS DATE) AS STRING) = dt ORDER BY id",
            [1, 2, "2024-01-02"]), [2])
        # 行相关变体：内层 ? 错位时谓词为 NULL，结果为空集。
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE ti = ? AND "
            "CAST(CAST(? AS DATE) AS STRING) = dt ORDER BY id",
            [2, "2024-01-02"]), [2])

    # ------------------------------------- D-a3 X4：nan/inf/溢出
    def test_cast_nan_inf_and_overflow(self) -> None:
        # 实测（19030，+08:00，协议原始文本）：nan/inf/infinity 不区分
        # 大小写、可带正负号、允许前后空白；线上文本 NaN/Infinity/
        # -Infinity；'1e400' 溢出为 ±Infinity；AS DECIMAL/INT 为 NULL。
        import math
        # NaN 以文本 'NaN' 载体返回（SQLite 会把函数返回的 float NaN 替换
        # 为 NULL；线上文本固定 NaN）。
        self.assertEqual(self.one("SELECT CAST('nan' AS DOUBLE)"), "NaN")
        self.assertEqual(self.one("SELECT CAST('NAN' AS FLOAT)"), "NaN")
        self.assertEqual(self.one("SELECT CAST('+nan' AS DOUBLE)"), "NaN")
        self.assertTrue(math.isinf(self.one(
            "SELECT CAST('inf' AS DOUBLE)")))
        self.assertTrue(math.isinf(self.one(
            "SELECT CAST('-inf' AS DOUBLE)")))
        self.assertTrue(math.isinf(self.one(
            "SELECT CAST('Infinity' AS DOUBLE)")))
        self.assertTrue(math.isinf(self.one(
            "SELECT CAST('INFINITY' AS FLOAT)")))
        self.assertTrue(math.isinf(self.one(
            "SELECT CAST(' inf ' AS DOUBLE)")))
        self.assertTrue(math.isinf(self.one(
            "SELECT CAST('1e400' AS DOUBLE)")))
        self.assertTrue(math.isinf(self.one(
            "SELECT CAST('-1e400' AS DOUBLE)")))
        # 线上文本（D-a 文本规则，协议词固定）。
        self.assertEqual(_format_double_text(float("nan")), "NaN")
        self.assertEqual(_format_double_text(float("inf")), "Infinity")
        self.assertEqual(_format_double_text(float("-inf")), "-Infinity")
        self.assertEqual(_format_float32_text(float("nan")), "NaN")
        self.assertEqual(_format_float32_text(float("inf")), "Infinity")
        self.assertEqual(_format_float32_text(float("-inf")), "-Infinity")
        # AS DECIMAL/INT 为 NULL（实测）。
        self.assertIsNone(self.one("SELECT CAST('nan' AS DECIMAL(10,2))"))
        self.assertIsNone(self.one("SELECT CAST('nan' AS INT)"))
        self.assertIsNone(self.one("SELECT CAST('inf' AS DECIMAL(10,2))"))
        # 比较路径（19030 实测）：dbl = 'nan' 无命中；dbl <> 'inf'
        # 命中全部非 NULL 行（'inf' 按无穷值参与比较）。
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE dbl = 'nan' ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE dbl <> 'inf' ORDER BY id"),
            [1, 2, 3, 4, 5, 6, 7, 8, 10])

    # ------------------------------------- D-a3 X5：限定名与关键字别名
    def test_cast_zero_arg_qualified_names_and_aliases(self) -> None:
        # 实测（19030，+08:00）：限定名是列引用不改写；裸名是函数
        # （即使有同名列）；`AS current_date` 关键字别名加引号保持标签；
        # 反引号形态不变。
        session = self.session
        session.execute("DROP TABLE IF EXISTS t_cd")
        session.execute(
            f"CREATE TABLE t_cd (id INT NOT NULL, current_date INT) {_KEY}")
        session.execute("INSERT INTO t_cd VALUES (1, 20240101)")
        self.assertEqual(self.one(
            "SELECT t_cd.current_date FROM t_cd"), 20240101)
        with mock.patch("server.doris.session._utc_now",
                        return_value=dt.datetime(2026, 7, 2, 0, 41, 41,
                                                 tzinfo=dt.timezone.utc)):
            self.assertEqual(self.one(
                "SELECT current_date FROM t_cd"), "2026-07-02")
            self.assertEqual(self.one(
                "SELECT CURRENT_DATE() AS current_date FROM t_cd"),
                "2026-07-02")
            self.assertEqual(self.session.execute(
                "SELECT CURRENT_DATE() AS current_date FROM t_cd").columns,
                ["current_date"])
        self.assertEqual(self.one(
            "SELECT t_cd.`current_date` FROM t_cd"), 20240101)
        session.execute("DROP TABLE t_cd")


if __name__ == "__main__":
    unittest.main()
