"""跨类型比较谓词的隐式转换一致性测试。

全部期望值均以真实 Apache Doris 4.1.5（127.0.0.1:19030）实测为准，
夹具 DDL 与数据复用行为矩阵 /tmp/doris_truth/run_matrix.py 的定义。
"""
from __future__ import annotations

import sqlite3
import unittest

from server.doris.session import DorisError, DorisSession

_KEY = "DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1"
_KEY_UNIQUE = "UNIQUE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1"

_VARIANTS = ["1", "01", "+1", " 1", "1.0", "1e0", "1.5", ".5", "1abc", "",
             "abc", "0x10", "9007199254740993", "-0", "2024-01-02",
             "2024-1-2", "A", "a", "ABC", "中文"]
_T_STR_ROWS = ", ".join(
    f"({index}, '{value}', '{value}', '{value}')"
    for index, value in enumerate(_VARIANTS, start=1))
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
_T_JOIN_ROWS = ("(1, '1', 1), (2, '01', 1), (3, '1.0', 1), (4, '1e0', 1), "
                "(5, ' 1', 1), (6, '1abc', 1), (7, '', 1), (8, 'abc', 1), "
                "(9, '1', 2), (10, '9007199254740993', 1)")
_T_PROBE_ROWS = ("(1, '{\"a\":1}', '1.2.3.4', '{\"x\":1}'), (2, NULL, NULL, NULL)")
_T_UNIQ_ROWS = ("(1, '1', 1, '2024-01-01'), (2, '01', 1, '2024-01-02'), "
                "(3, 'abc', 3, '2024-01-03')")


class CoercionTest(unittest.TestCase):
    """文本/数值/日期/布尔/浮点/LARGEINT 跨类型比较与 Doris 4.1.5 对齐。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.conn = sqlite3.connect(":memory:", isolation_level=None)
        cls.session = DorisSession(cls.conn)
        session = cls.session
        session.execute("CREATE DATABASE truth")
        session.execute("USE truth")
        session.execute(
            f"CREATE TABLE t_str (id INT NOT NULL, vc VARCHAR(20), ch CHAR(20), "
            f"st STRING) {_KEY}")
        session.execute(f"INSERT INTO t_str VALUES {_T_STR_ROWS}")
        session.execute(
            "CREATE TABLE t_num (id INT NOT NULL, ti TINYINT, b BOOLEAN, "
            "bi BIGINT, dbl DOUBLE, flt FLOAT, dec DECIMAL(10,2), li LARGEINT, "
            f"dt DATE, dtt DATETIME, vc VARCHAR(20)) {_KEY}")
        session.execute(f"INSERT INTO t_num VALUES {_T_NUM_ROWS}")
        session.execute(
            f"CREATE TABLE t_date (id INT NOT NULL, dt DATE, dtt DATETIME, "
            f"dtt3 DATETIME(3)) {_KEY}")
        session.execute(f"INSERT INTO t_date VALUES {_T_DATE_ROWS}")
        session.execute(
            f"CREATE TABLE t_join (id INT NOT NULL, k VARCHAR(20), k2 BIGINT) {_KEY}")
        session.execute(f"INSERT INTO t_join VALUES {_T_JOIN_ROWS}")
        session.execute(
            f"CREATE TABLE t_probe (id INT NOT NULL, j JSON, ip IPV4, "
            f"tv VARIANT) {_KEY}")
        session.execute(f"INSERT INTO t_probe VALUES {_T_PROBE_ROWS}")
        session.execute(
            f"CREATE TABLE t_li (id INT NOT NULL, li LARGEINT) {_KEY}")
        session.execute(
            "INSERT INTO t_li VALUES (1, 9007199254740995), "
            "(2, 9007199254740997), (3, 9007199254740993), (4, 1)")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.conn.close()

    def ids(self, sql: str, params=None) -> list:
        return [row[0] for row in
                self.session.execute(sql, parameters=params).rows]

    # ---------------------------------------------------------------- R1
    def test_text_column_vs_numeric_literals_all_operators(self) -> None:
        # 实测 Doris 4.1.5：字符串整串严格转数值（失败为 NULL），精确十进制比较。
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc = 1 ORDER BY id"), [1, 2, 3, 4, 5, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc = 1.0 ORDER BY id"), [1, 2, 3, 4, 5, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc = 1e0 ORDER BY id"), [1, 2, 3, 4, 5, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc <> 1 ORDER BY id"), [7, 8, 13, 14])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc != 1 ORDER BY id"), [7, 8, 13, 14])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc < 1 ORDER BY id"), [8, 14])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc > 1 ORDER BY id"), [7, 13])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc <= 1 ORDER BY id"),
            [1, 2, 3, 4, 5, 6, 8, 14])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc >= 1 ORDER BY id"),
            [1, 2, 3, 4, 5, 6, 7, 13])
        # 反向操作数顺序
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE 1 = vc ORDER BY id"), [1, 2, 3, 4, 5, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE 1 <> vc ORDER BY id"), [7, 8, 13, 14])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE 1 > vc ORDER BY id"), [8, 14])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE 9007199254740993 = vc ORDER BY id"), [13])
        # 精确十进制：'9007199254740993' 行不等于 9007199254740992（实测 Doris）
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc = 9007199254740992 ORDER BY id"), [])

    def test_text_column_char_and_string_types(self) -> None:
        # 实测 Doris 4.1.5：CHAR/STRING 列与 VARCHAR 行为一致。
        for column in ("vc", "ch", "st"):
            self.assertEqual(self.ids(
                f"SELECT id FROM t_str WHERE {column} = 1 ORDER BY id"),
                [1, 2, 3, 4, 5, 6], column)
            self.assertEqual(self.ids(
                f"SELECT id FROM t_str WHERE {column} <> 1 ORDER BY id"),
                [7, 8, 13, 14], column)

    def test_text_column_vs_numeric_columns(self) -> None:
        # 实测 Doris 4.1.5（矩阵 xcol_*）。
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE dbl = vc ORDER BY id"),
            [1, 3, 4, 5, 6, 7, 8])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE li = vc ORDER BY id"),
            [1, 2, 3, 4, 6, 7, 10])
        self.assertEqual(self.session.execute(
            "SELECT a.id, b.id FROM t_join a JOIN t_join b ON a.k = b.k2 "
            "WHERE b.k2 = 1 ORDER BY a.id, b.id").rows,
            [(a, b) for a in (1, 2, 3, 4, 5, 9)
             for b in (1, 2, 3, 4, 5, 6, 7, 8, 10)])

    def test_text_column_in_and_not_in(self) -> None:
        # 实测 Doris 4.1.5：列表中出现数值元素时整列表数值化，字符串元素失败为 NULL。
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc IN (1, 'abc') ORDER BY id"),
            [1, 2, 3, 4, 5, 6])
        # 实测：列表含不可转换元素（'abc' -> NULL）时 NOT IN 无命中（标准语义）
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc NOT IN (1, 'abc') ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc IN (?, ?) ORDER BY id",
            [1, "abc"]), [1, 2, 3, 4, 5, 6])
        # 纯字符串列表保持文本比较（实测：'1' 只命中 '1' 行，不命中 '01'）
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc IN ('1', 'abc') ORDER BY id"), [1, 11])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc IN (?, ?) ORDER BY id",
            ["1", "abc"]), [1, 11])

    def test_text_column_between_is_per_side_coerced(self) -> None:
        # 实测 Doris 4.1.5（t_num 与 cb_t 探针证实）：BETWEEN 展开为两个
        # 独立比较，每侧按各自的操作数对分别转换。
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE vc BETWEEN 1 AND 2 ORDER BY id"),
            [1, 2, 3, 5, 7, 8])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE vc BETWEEN 1 AND '2' ORDER BY id"),
            [1, 2, 3, 5, 7, 8])
        # lo 为字符串 → 该侧文本比较，'01' 行不命中（数值列 hi 侧）
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE vc BETWEEN '1' AND 2 ORDER BY id"),
            [1, 2, 5, 7, 8])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE vc NOT BETWEEN 1 AND 2 ORDER BY id"),
            [4, 6, 10])

    # ---------------------------------------------------------------- R3
    def test_date_column_vs_integer_literals(self) -> None:
        # 实测 Doris 4.1.5：整数按 8 位日期 / 14 位日期时间紧凑解析，其余 NULL。
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = 20240101 ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = '20240101' ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = 20240101000000 ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = 20240102030405 ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = 2024 ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = 0 ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = -1 ORDER BY id"), [])

    def test_date_column_range_operators(self) -> None:
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt > 20240101 ORDER BY id"),
            [2, 3, 4, 5, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt >= 20240102 ORDER BY id"),
            [2, 3, 4, 5, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt < 20240102 ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt <= 20240102 ORDER BY id"), [1, 2, 3])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt <> 20240101 ORDER BY id"),
            [2, 3, 4, 5, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt BETWEEN 20240101 AND 20240202 "
            "ORDER BY id"), [1, 2, 3, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE 20240102 > dt ORDER BY id"), [1])

    def test_date_column_vs_string_literals(self) -> None:
        # 实测 Doris 4.1.5：宽松日期文法（多分隔符/单位数月日/T 分隔）。
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = '2024-1-2' ORDER BY id"), [2, 3])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = '2024/01/02' ORDER BY id"), [2, 3])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = 'abc' ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = '' ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = NULL ORDER BY id"), [])
        # DATE 提升为当天零点 DATETIME（实测）
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt >= '2024-01-02 00:00:00' ORDER BY id"),
            [2, 3, 4, 5, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE '2024-01-02' >= dt ORDER BY id"),
            [1, 2, 3])
        # 回归：该用例在修复前已一致
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt BETWEEN '2024-01-01' AND '2024-01-02' "
            "ORDER BY id"), [1, 2, 3])

    def test_datetime_column_cases(self) -> None:
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt = 20240101 ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt = 20240102030405 ORDER BY id"), [2])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt = '2024-01-02T03:04:05' ORDER BY id"),
            [2])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt = '2024-01-02 3:04:05' ORDER BY id"),
            [2])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt = '2024-01-02' ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt > 20240101 ORDER BY id"),
            [2, 3, 4, 5, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt < 20240102030405 ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt >= '2024-01-02 03:04:05' ORDER BY id"),
            [2, 3, 4, 5, 6])
        # DATETIME(3)：毫秒等值与小数位补齐（实测 .5 与 .500 相等，.4999 不等）
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt3 = '2024-01-02 03:04:05.5' ORDER BY id"),
            [2])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt3 = '2024-01-02 03:04:05.500' ORDER BY id"),
            [2])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt3 = '2024-01-02 03:04:05.4999' "
            "ORDER BY id"), [])

    def test_date_column_vs_columns_and_join(self) -> None:
        # 实测 Doris 4.1.5：DATE 与 DATETIME 列互比按零点提升（t_date 夹具）。
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = dtt ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE dt = dtt ORDER BY id"),
            [1, 4, 5, 6, 7, 8, 10])
        self.assertEqual(self.session.execute(
            "SELECT a.id, b.id FROM t_date a JOIN t_date b ON a.dt > 20240102 "
            "ORDER BY a.id, b.id").rows,
            [(a, b) for a in (4, 5, 6) for b in (1, 2, 3, 4, 5, 6, 7)])

    def test_date_column_vs_bound_parameters(self) -> None:
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt > ? ORDER BY id", [20240101]),
            [2, 3, 4, 5, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt > ? ORDER BY id", ["2024-01-01"]),
            [2, 3, 4, 5, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt > ? ORDER BY id", [None]), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt IN (?, '2024-01-02') ORDER BY id",
            [20240101]), [1, 2, 3])

    # ------------------------------------------------ R9(a)：零点+偏移字面量
    def test_date_column_zero_time_offset_literal_is_pure_date(self) -> None:
        # 实测（19030，+08:00）：DATE 列 × 时间恰为零点且带时区后缀的字面量
        # 当作纯 DATE（字面量自身日期），忽略后缀；不换算到会话时区。
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = '2024-01-02T00:00:00+00:00' "
            "ORDER BY id"), [2, 3])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = '2024-01-02T00:00:00+01:00' "
            "ORDER BY id"), [2, 3])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt >= '2024-01-02T00:00:00+00:00' "
            "ORDER BY id"), [2, 3, 4, 5, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt <= '2024-01-02T00:00:00+00:00' "
            "ORDER BY id"), [1, 2, 3])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt > '2024-01-02T00:00:00+00:00' "
            "ORDER BY id"), [4, 5, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt BETWEEN "
            "'2024-01-02T00:00:00+00:00' AND '2024-01-02T18:00:00+00:00' "
            "ORDER BY id"), [2, 3, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt IN ('2024-01-02T00:00:00+00:00') "
            "ORDER BY id"), [2, 3])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt NOT IN "
            "('2024-01-02T00:00:00+00:00') ORDER BY id"), [1, 4, 5, 6])

    def test_date_column_zero_time_offset_bound_parameters(self) -> None:
        # 实测（19030，+08:00，COM_STMT 参数）：零点+偏移的绑定参数同字面量。
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = ? ORDER BY id",
            ["2024-01-02T00:00:00+00:00"]), [2, 3])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt >= ? ORDER BY id",
            ["2024-01-02T00:00:00+00:00"]), [2, 3, 4, 5, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt BETWEEN ? AND ? ORDER BY id",
            ["2024-01-02T00:00:00+00:00", "2024-01-02T18:00:00+00:00"]),
            [2, 3, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt IN (?) ORDER BY id",
            ["2024-01-02T00:00:00+00:00"]), [2, 3])

    def test_date_column_nonzero_offset_literals_convert(self) -> None:
        # 实测（19030，+08:00）对照：非零点带后缀字面量仍换算到会话时区
        # 再按微秒键比较（规则 (b)，与现有模型等价，不改变）。
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt <= '2024-01-02T16:30:00+00:00' "
            "ORDER BY id"), [1, 2, 3, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt >= '2024-01-02T16:30:00+00:00' "
            "ORDER BY id"), [4, 5])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = '2024-01-02T18:00:00+00:00' "
            "ORDER BY id"), [])
        # 对照：DATETIME 列没有零点特例（+08:00 零点=本地零点命中，
        # +00:00 零点换算为 08:00 不命中）。
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt = '2024-01-01T00:00:00+08:00' "
            "ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt = '2024-01-01T00:00:00+00:00' "
            "ORDER BY id"), [])
        # 对照：无后缀零点行为不变。
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = '2024-01-02' ORDER BY id"),
            [2, 3])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt >= '2024-01-02 00:00:00' "
            "ORDER BY id"), [2, 3, 4, 5, 6])

    # ---------------------------------------------------------------- R4
    def test_boolean_column_vs_string_literals(self) -> None:
        # 实测 Doris 4.1.5：'true'/'false' 词表（trim 后不区分大小写），
        # 词表为 1/0/t/f/true/false/yes/no/on/off；'01'/'+1'/'1.0' 均为 NULL。
        true_rows = [1, 4, 6, 8]
        false_rows = [2, 3, 5, 7, 10]
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE b = 'true' ORDER BY id"), true_rows)
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE b = 'TRUE' ORDER BY id"), true_rows)
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE b = 'false' ORDER BY id"), false_rows)
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE b = ' 1' ORDER BY id"), true_rows)
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE b = '01' ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE b <> 'true' ORDER BY id"), false_rows)
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE b IN ('true', 'false') ORDER BY id"),
            sorted(true_rows + false_rows))

    # ---------------------------------------------------------------- R5
    def test_json_and_ipv4_columns_raise_like_doris(self) -> None:
        # 实测 Doris 4.1.5：JSON 列参与比较谓词 / IPV4 列与数值比较均报错。
        for sql in ("SELECT id FROM t_probe WHERE j = '{\"a\":1}' ORDER BY id",
                    "SELECT id FROM t_probe WHERE '{\"a\":1}' = j ORDER BY id",
                    "SELECT id FROM t_probe WHERE j = 1 ORDER BY id",
                    "SELECT id FROM t_probe WHERE j BETWEEN 'a' AND 'b' ORDER BY id",
                    "SELECT id FROM t_probe WHERE ip = 16909060 ORDER BY id",
                    "SELECT id FROM t_probe WHERE ip <> 1 ORDER BY id",
                    "SELECT id FROM t_probe WHERE ip IN (1) ORDER BY id"):
            with self.assertRaises(DorisError, msg=sql) as raised:
                self.session.execute(sql)
            self.assertEqual(raised.exception.code, 1235, sql)
            self.assertEqual(raised.exception.sqlstate, "42000", sql)
        # IS NULL 不受影响（实测可用）；字符串比较与 JSON IN 数值列表不报错。
        self.assertEqual(self.ids(
            "SELECT id FROM t_probe WHERE j IS NULL ORDER BY id"), [2])
        self.assertEqual(self.ids(
            "SELECT id FROM t_probe WHERE ip IS NULL ORDER BY id"), [2])
        self.assertEqual(self.ids(
            "SELECT id FROM t_probe WHERE ip = '1.2.3.4' ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_probe WHERE j IN (1, 2) ORDER BY id"), [])

    # ---------------------------------------------------------------- R6
    def test_double_column_vs_integer_precision(self) -> None:
        # 实测 Doris 4.1.5：两侧都转 DOUBLE，9007199254740993 与该列存储值相等。
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE dbl = 9007199254740993 ORDER BY id"), [6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE dbl = '9007199254740993' ORDER BY id"), [6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE dbl = 9007199254740992 ORDER BY id"), [6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE dbl = 9007199254740994 ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE dbl = 'abc' ORDER BY id"), [])
        # 实测 Doris 4.1.5：整数列与 DOUBLE 列互比转 DOUBLE（2^53 邻域）
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE bi = dbl ORDER BY id"), [1, 3, 4, 7, 8])

    # ---------------------------------------------------------------- R7
    def test_largeint_column_exact_decimal_semantics(self) -> None:
        # 实测 Doris 4.1.5：LARGEINT 与字符串/整数字面量按精确十进制比较。
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE li = '1.0' ORDER BY id"), [1, 3, 5, 7])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE li = '1e0' ORDER BY id"), [1, 3, 5, 7])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE li = '01' ORDER BY id"), [1, 3, 5, 7])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE li = '9007199254740993' ORDER BY id"), [6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE li = 9007199254740993 ORDER BY id"), [6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE "
            "li = 170141183460469231731687303715884105727 ORDER BY id"), [8])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE li = 'abc' ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE li IN (1, 'abc') ORDER BY id"),
            [1, 3, 5, 7])
        # 精确性：相邻 2^53 附近的值不因浮点舍入而互相命中（cb_li 探针）
        self.assertEqual(self.ids(
            "SELECT id FROM t_li WHERE li = 9007199254740996 ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_li WHERE li = '9007199254740996' ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_li WHERE li > 9007199254740996 ORDER BY id"), [2])

    # ---------------------------------------------------------------- R8
    def test_coercion_in_case_when_having_projection_and_windows(self) -> None:
        # 实测 Doris 4.1.5（矩阵 pos_*）。
        expected_case = [(index, "num") for index in (1, 2, 3, 4, 5, 6)]
        expected_case += [(index, "txt") for index in
                          (7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20)]
        self.assertEqual(self.session.execute(
            "SELECT id, CASE WHEN vc = 1 THEN 'num' ELSE 'txt' END AS c "
            "FROM t_str ORDER BY id").rows, expected_case)
        self.assertEqual(self.session.execute(
            "SELECT b, COUNT(*) AS n FROM t_num GROUP BY b HAVING b = 'true' "
            "ORDER BY b").rows, [(1, 4)])
        self.assertEqual(self.session.execute(
            "SELECT vc, COUNT(*) AS n FROM t_str GROUP BY vc HAVING vc = 1 "
            "ORDER BY vc").rows,
            [(" 1", 1), ("+1", 1), ("01", 1), ("1", 1), ("1.0", 1), ("1e0", 1)])
        self.assertEqual(self.session.execute(
            "SELECT id, vc = 1 AS eq1 FROM t_str WHERE id <= 5 ORDER BY id").rows,
            [(1, 1), (2, 1), (3, 1), (4, 1), (5, 1)])
        expected_partition = (
            [(index, index) for index in (1, 2, 3, 4, 5, 6)]
            + [(7, 1), (8, 2), (9, 1), (10, 2), (11, 3), (12, 4), (13, 3),
               (14, 4), (15, 5), (16, 6), (17, 7), (18, 8), (19, 9), (20, 10)])
        self.assertEqual(self.session.execute(
            "SELECT id, ROW_NUMBER() OVER (PARTITION BY vc = 1 ORDER BY id) AS rn "
            "FROM t_str ORDER BY id").rows, expected_partition)
        expected_order = (
            [(index, index) for index in (1, 2, 3, 4, 5, 6, 7, 8)]
            + [(9, 11), (10, 12), (11, 13), (12, 14), (13, 9), (14, 10)]
            + [(index, index) for index in (15, 16, 17, 18, 19, 20)])
        self.assertEqual(self.session.execute(
            "SELECT id, ROW_NUMBER() OVER (ORDER BY vc = 1 DESC, id) AS rn "
            "FROM t_str ORDER BY id").rows, expected_order)

    def _make_uniq(self) -> None:
        self.session.execute("DROP TABLE IF EXISTS t_uniq")
        self.session.execute(
            f"CREATE TABLE t_uniq (id INT NOT NULL, vc VARCHAR(20), bi BIGINT, "
            f"dt DATE) {_KEY_UNIQUE}")
        self.session.execute(f"INSERT INTO t_uniq VALUES {_T_UNIQ_ROWS}")

    def test_update_delete_where_coercion(self) -> None:
        # 实测 Doris 4.1.5（矩阵 dml_*）：UPDATE WHERE vc = 1 影响 2 行。
        self._make_uniq()
        self.assertEqual(self.session.execute(
            "UPDATE t_uniq SET bi = 9 WHERE vc = 1").affected_rows, 2)
        self.assertEqual(self.session.execute(
            "SELECT id, vc, bi, dt FROM t_uniq ORDER BY id").rows,
            [(1, "1", 9, "2024-01-01"), (2, "01", 9, "2024-01-02"),
             (3, "abc", 3, "2024-01-03")])
        self._make_uniq()
        self.assertEqual(self.session.execute(
            "DELETE FROM t_uniq WHERE vc = 1").affected_rows, 2)
        self.assertEqual(self.session.execute(
            "SELECT id FROM t_uniq ORDER BY id").rows, [(3,)])
        self._make_uniq()
        self.assertEqual(self.session.execute(
            "UPDATE t_uniq SET bi = 9 WHERE dt = 20240102").affected_rows, 1)
        self.assertEqual(self.session.execute(
            "SELECT id, bi FROM t_uniq ORDER BY id").rows,
            [(1, 1), (2, 9), (3, 3)])

    def test_update_set_expression_comparisons_are_rewritten(self) -> None:
        # 实测 Doris 4.1.5：SET 表达式内部的比较谓词按数值转换
        # （裸 CASE 与带括号 CASE 行为一致：vc=1 行 -> THEN 值）。
        self._make_uniq()
        self.session.execute(
            "UPDATE t_uniq SET bi = CASE WHEN vc = 1 THEN 9 ELSE 7 END")
        self.assertEqual(self.session.execute(
            "SELECT id, bi FROM t_uniq ORDER BY id").rows,
            [(1, 9), (2, 9), (3, 7)])
        self._make_uniq()
        self.session.execute(
            "UPDATE t_uniq SET bi = (CASE WHEN vc = 1 THEN 5 ELSE 6 END)")
        self.assertEqual(self.session.execute(
            "SELECT id, bi FROM t_uniq ORDER BY id").rows,
            [(1, 5), (2, 5), (3, 6)])

    def test_insert_select_ctas_and_overwrite_where_coercion(self) -> None:
        self.session.execute("DROP TABLE IF EXISTS t_dest")
        self.session.execute(
            f"CREATE TABLE t_dest (id INT NOT NULL, vc VARCHAR(20)) {_KEY}")
        self.session.execute(
            "INSERT INTO t_dest (id, vc) SELECT id, vc FROM t_str WHERE vc = 1")
        self.assertEqual(self.session.execute(
            "SELECT COUNT(*) FROM t_dest").rows, [(6,)])
        self.session.execute("DROP TABLE IF EXISTS t_ctas")
        self.session.execute(
            "CREATE TABLE t_ctas AS SELECT id, vc FROM t_str WHERE vc = 1")
        self.assertEqual(self.session.execute(
            "SELECT COUNT(*) FROM t_ctas").rows, [(6,)])
        self.session.execute("DELETE FROM t_dest WHERE id > 0")
        self.session.execute(
            "INSERT OVERWRITE t_dest (id, vc) "
            "SELECT id, vc FROM t_str WHERE vc IN (1, '01')")
        self.assertEqual(self.session.execute(
            "SELECT COUNT(*) FROM t_dest").rows, [(6,)])
        self.session.execute("DROP TABLE t_dest")
        self.session.execute("DROP TABLE t_ctas")

    # ---------------------------------------------------------------- R9
    def test_bound_parameter_runtime_types(self) -> None:
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc = ? ORDER BY id", [1]),
            [1, 2, 3, 4, 5, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc = ? ORDER BY id", [1.0]),
            [1, 2, 3, 4, 5, 6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc = ? ORDER BY id", ["1"]), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc = ? ORDER BY id", [None]), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc = ? ORDER BY id", [b"1"]), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE dbl = ? ORDER BY id",
            [9007199254740993]), [6])

    # ---------------------------------------------------------------- P1-1
    def test_non_ascii_digits_are_never_coerced(self) -> None:
        # 实测 Doris 4.1.5：全角/阿拉伯-印度/天城文数字不参与数值转换
        # （严格文法只接受 ASCII 数字，失败为 NULL，含 IN/BETWEEN/参数路径）。
        self.session.execute("DROP TABLE IF EXISTS t_digit")
        self.session.execute(
            f"CREATE TABLE t_digit (id INT NOT NULL, vc VARCHAR(40), dt DATE, "
            f"dtt DATETIME) {_KEY}")
        self.session.execute(
            "INSERT INTO t_digit VALUES "
            "(1, '123', '2024-01-01', '2024-01-01 00:00:00'), "
            "(2, '１２３', '２０２４-０１-０２', '２０２４-０１-０１ ００:００:００'), "
            "(3, '١٢٣', NULL, NULL), (4, '१२३', NULL, NULL)")
        self.assertEqual(self.ids(
            "SELECT id FROM t_digit WHERE vc = 123 ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_digit WHERE vc IN (123) ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_digit WHERE vc BETWEEN 122 AND 124 ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_digit WHERE vc = ? ORDER BY id", [123]), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_digit WHERE vc = '１２３' ORDER BY id"), [2])
        self.assertEqual(self.ids(
            "SELECT id FROM t_digit WHERE dt = '2024-01-01' ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_digit WHERE dt = '２０２４-０１-０１' ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_digit WHERE dtt = '２０２４-０１-０１ ００:００:００' "
            "ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_digit WHERE dt = 20240101 ORDER BY id"), [1])
        self.session.execute("DROP TABLE t_digit")

    # ---------------------------------------------------------------- P1-3
    def test_decimalv3_rounding_semantics(self) -> None:
        # 实测 Doris 4.1.5（EXPLAIN：CAST(vc AS decimalv3(38,6))）：
        # ROUND_HALF_UP 到 6 位小数；整数部分超过 32 位时 cast 溢出，
        # 该字面量的比较恒不命中（= 与 <> 均无行）；|值| >= 2^127 的字面量
        # 转 double 语义（EXPLAIN：CAST(vc AS double)）。
        self.session.execute("DROP TABLE IF EXISTS t_round")
        self.session.execute(
            f"CREATE TABLE t_round (id INT NOT NULL, vc VARCHAR(40)) {_KEY}")
        self.session.execute(
            "INSERT INTO t_round VALUES (1, '0.9999999994'), (2, '-0.0000005'), "
            "(3, '0.0000015'), (4, '0.123456789'), (5, '1e-38'), "
            "(6, '1.4999999999'), (7, '1.0000004'), (8, '0.10000000001'), "
            "(9, '1e39')")
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE vc = 1 ORDER BY id"), [1, 7])
        # '-0.0000005' HALF_UP -> -0.000001，不命中 0（实测）
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE vc = 0 ORDER BY id"), [5])
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE vc = 0.000002 ORDER BY id"), [3])
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE vc = 0.123457 ORDER BY id"), [4])
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE vc = 0.1 ORDER BY id"), [8])
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE vc = 1.5 ORDER BY id"), [6])
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE vc = 1.000000 ORDER BY id"), [1, 7])
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE vc = 1.000001 ORDER BY id"), [])
        # 量化语义：'1.0000004' -> 1.000000 命中（EXPLAIN 证实的 cast）
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE vc IN (1, 'abc') ORDER BY id"), [1, 7])
        # 1e32 元素溢出为 NULL（实测 EXPLAIN：IN (1.000000, NULL)），
        # 其余元素仍按量化语义命中
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE vc IN (1, 1e32) ORDER BY id"), [1, 7])
        # 33 位整数：规划期恒假（= 与 <> 均无行，实测 VEMPTYSET）
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE "
            "vc = 123456789012345678901234567890123 ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE "
            "vc <> 123456789012345678901234567890123 ORDER BY id"), [])
        # 实测（EXPLAIN 二分）：|值| >= 1e38 转 double；9.99e37/5e37 恒假
        self.session.execute("INSERT INTO t_round VALUES "
            "(10, '1e38'), (11, '9.99e37'), (12, '-1e38'), (13, '1.2e38')")
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE vc = 1e39 ORDER BY id"), [9])
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE vc IN (1, 1e39) ORDER BY id"), [9])
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE vc = 1e38 ORDER BY id"), [10])
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE vc = -1e38 ORDER BY id"), [12])
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE vc = 1.2e38 ORDER BY id"), [13])
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE vc = 1e127 ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE vc = 9.99e37 ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_round WHERE "
            "vc <> 123456789012345678901234567890123 ORDER BY id"), [])
        self.session.execute("DROP TABLE t_round")

    def test_largeint_decimal_cast_semantics(self) -> None:
        # 实测 Doris 4.1.5（EXPLAIN）：LARGEINT x 整数字面量/整数列无 cast
        # （精确 128 位：`li <> bi` 对 2^127-1 行命中）；x 字符串时双方
        # CAST(... AS decimalv3(38,6))：2^127-1 行 cast 溢出，<> 也不命中。
        self.session.execute("DROP TABLE IF EXISTS t_lid")
        self.session.execute(
            f"CREATE TABLE t_lid (id INT NOT NULL, li LARGEINT, bi BIGINT) {_KEY}")
        self.session.execute(
            "INSERT INTO t_lid VALUES (1, 1, 1), "
            "(2, 170141183460469231731687303715884105727, 5)")
        self.assertEqual(self.ids(
            "SELECT id FROM t_lid WHERE li <> '1.5' ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_lid WHERE li <> bi ORDER BY id"), [2])
        self.assertEqual(self.ids(
            "SELECT id FROM t_lid WHERE li = '1.0000004' ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_lid WHERE li = '0.9999996' ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_lid WHERE li = 1.0000004 ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_lid WHERE li = 1 ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_lid WHERE li IN (1, 'abc') ORDER BY id"), [1])
        self.session.execute("DROP TABLE t_lid")

    def test_date_columns_vs_numeric_and_li_columns(self) -> None:
        # 实测 Doris 4.1.5（EXPLAIN）：DATE/DATETIME 列与 DOUBLE/LARGEINT 列
        # 比较时对方 cast datetimev2（紧凑数字解释），键函数可直接表达。
        self.session.execute("DROP TABLE IF EXISTS t_dtl")
        self.session.execute(
            f"CREATE TABLE t_dtl (id INT NOT NULL, dt DATE, dtt DATETIME, "
            f"li LARGEINT, dbl DOUBLE) {_KEY}")
        self.session.execute(
            "INSERT INTO t_dtl VALUES (1, '2024-01-01', '2024-01-01 00:00:00', "
            "20240101, 20240101.0), (2, '2024-01-02', '2024-01-02 03:04:05', "
            "170141183460469231731687303715884105727, NULL)")
        self.assertEqual(self.ids(
            "SELECT id FROM t_dtl WHERE dt = li ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_dtl WHERE dtt = li ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_dtl WHERE li = dt ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_dtl WHERE dt = dbl ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_dtl WHERE dtt = dbl ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_dtl WHERE dbl = dt ORDER BY id"), [1])
        # 2^127-1 的 LARGEINT 值 cast datetimev2 溢出为 NULL，不命中任何行
        self.assertEqual(self.ids(
            "SELECT id FROM t_dtl WHERE li = '2024-01-01' ORDER BY id"), [])
        self.session.execute("DROP TABLE t_dtl")

    def test_datetime_offset_and_zone_suffixes(self) -> None:
        # 实测 Doris 4.1.5（Etc/UTC 会话）+ SET time_zone='Asia/Shanghai' 第二组：
        # 带偏移字符串换算到会话时区后与 naive 列值比较；字母时区词
        # Z/UTC/GMT（大小写不敏感，Z 可无空白前缀）按零偏移换算；
        # 白名单以外的尾部词（FOO）解析失败。
        # DorisCompat 的会话时区是其固定偏移配置（默认 +08:00），换算规则
        # 在固定偏移模型下可精确表达，故按本地时间断言：
        # 本地 2024-01-02 03:04:05 == UTC 2024-01-01 19:04:05。
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt = '2024-01-01 19:04:05+00:00' "
            "ORDER BY id"), [2])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt = '2024-01-01 19:04:05 GMT' "
            "ORDER BY id"), [2])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt = '2024-01-01 19:04:05Z' "
            "ORDER BY id"), [2])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt = '2024-01-01 19:04:05 utc' "
            "ORDER BY id"), [2])
        # 11:04:05+08:00 -> 本地 11:04:05，无该行
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt = '2024-01-02 11:04:05+08:00' "
            "ORDER BY id"), [])
        # '03:04:05+08:00' 换算到本地 (+08) 仍为 03:04:05，命中 row2
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt = '2024-01-02 03:04:05+08:00' "
            "ORDER BY id"), [2])
        # DATE 列：换算后的完整时间与 DATE 提升零点比较
        # 本地 2024-01-02 00:00:00 == UTC 2024-01-01 16:00:00
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = '2024-01-01 16:00:00+00:00' "
            "ORDER BY id"), [2, 3])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = '2024-01-02 03:04:05+00:00' "
            "ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = '2024-01-02 11:04:05+08:00' "
            "ORDER BY id"), [])
        # 白名单以外尾部词解析失败
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt = '2024-01-02 03:04:05 FOO' "
            "ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dt = '2024-01-02 03:04:05 FOO' "
            "ORDER BY id"), [])
        # 实测 Doris 4.1.5（UTC 会话）：|偏移| >= 24 小时（'+24:00'/'+2400'）
        # 或分钟非法（'+99:99'）的字面量解析失败（比较无命中，不报错）；
        # '+14:01'（1441 分钟）兼容层按解析失败处理（该值在真实 Doris 上
        # 无区分度：换算与否均不命中测试行）。
        for literal in ("+24:00", "-24:00", "+99:99", "+2400", "+14:01"):
            self.assertEqual(self.ids(
                f"SELECT id FROM t_date WHERE dtt = '2024-01-02 03:04:05{literal}' "
                "ORDER BY id"), [], literal)
        # 实测 ±14:00 边界内照常换算（UTC 会话：'17:04:05+14:00' ->
        # UTC 03:04:05 命中）；兼容层会话偏移 +08:00，同一字面量换算为
        # 本地 07:04:05，无命中（两侧按各自会话偏移换算，行为对称）
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt = '2024-01-02 17:04:05+14:00' "
            "ORDER BY id"), [])
        # 无偏移行为不变
        self.assertEqual(self.ids(
            "SELECT id FROM t_date WHERE dtt = '2024-01-02 03:04:05' "
            "ORDER BY id"), [2])

    def test_float_column_infinity_from_string(self) -> None:
        # 实测 Doris 4.1.5：FLOAT 列存 1e40 后为 inf；'1e40'/'inf' 按
        # FLOAT32 解析命中 inf 行，数值字面量 1e40 按 DOUBLE 比较不命中。
        self.session.execute("DROP TABLE IF EXISTS t_inf")
        self.session.execute(
            f"CREATE TABLE t_inf (id INT NOT NULL, flt FLOAT, dbl DOUBLE) {_KEY}")
        self.session.execute("INSERT INTO t_inf VALUES (1, 1e40, 1e40)")
        self.assertEqual(self.ids(
            "SELECT id FROM t_inf WHERE flt = '1e40' ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_inf WHERE flt = 'inf' ORDER BY id"), [1])
        self.assertEqual(self.ids(
            "SELECT id FROM t_inf WHERE flt = 1e40 ORDER BY id"), [])
        self.assertEqual(self.ids(
            "SELECT id FROM t_inf WHERE dbl = '1e40' ORDER BY id"), [1])
        self.session.execute("DROP TABLE t_inf")

    # ---------------------------------------------------------------- P1-2
    def test_projection_comparison_labels_are_preserved(self) -> None:
        # P1-2：投影列表中被改写的比较列名与 HEAD/真实 Doris 一致
        # （改写前表达式原文；真实 Doris 实测同为原文，含原始空格）。
        cases = [
            ("SELECT vc = 1 FROM t_str", "vc = 1"),
            ("SELECT 1 = vc FROM t_str", "1 = vc"),
            ("SELECT (vc = 1) FROM t_str", "(vc = 1)"),
            ("SELECT COUNT(vc = 1) FROM t_str", "COUNT(vc = 1)"),
            ("SELECT dt > 20240101 FROM t_date", "dt > 20240101"),
            ("SELECT vc IN (1, 'abc') FROM t_str", "vc IN (1, 'abc')"),
            ('SELECT "vc" = 1 FROM t_str', '"vc" = 1'),
            ("SELECT vc = 1 AS eq1 FROM t_str", "eq1"),
            ("SELECT vc = 1 eq1 FROM t_str", "eq1"),
            ("SELECT b.vc = 1 FROM t_str b", "b.vc = 1"),
        ]
        for sql, expected in cases:
            self.assertEqual(self.session.execute(sql).columns, [expected], sql)
        self.assertEqual(self.session.execute(
            "SELECT vc = 1 FROM t_str UNION SELECT vc = 2 FROM t_str").columns,
            ["vc = 1"])
        self.assertEqual(self.session.execute(
            "SELECT vc = ? FROM t_str", parameters=[1]).columns, ["vc = ?"])
        self.assertEqual(self.session.execute(
            "SELECT dt BETWEEN 20240101 AND 20240102 FROM t_date").columns,
            ["dt BETWEEN 20240101 AND 20240102"])
        # P2-A：投影表达式内嵌的改写同样保留原表达式列名
        self.assertEqual(self.session.execute(
            "SELECT CASE WHEN vc = 1 THEN 'n' ELSE 't' END FROM t_str").columns,
            ["CASE WHEN vc = 1 THEN 'n' ELSE 't' END"])
        self.assertEqual(self.session.execute(
            "SELECT ROW_NUMBER() OVER (PARTITION BY vc = 1 ORDER BY id) "
            "FROM t_str").columns,
            ["ROW_NUMBER() OVER (PARTITION BY vc = 1 ORDER BY id)"])
        self.assertEqual(self.session.execute(
            "SELECT COALESCE(vc = 1, 0) FROM t_str").columns,
            ["COALESCE(vc = 1, 0)"])
        self.assertEqual(self.session.execute(
            "SELECT CASE WHEN vc = 1 THEN 'n' ELSE 't' END AS flag "
            "FROM t_str").columns, ["flag"])
        # 非投影位置不改列名，且改写结果正确
        self.assertEqual([row[0] for row in self.session.execute(
            "SELECT id FROM t_str WHERE vc = 1 ORDER BY id").rows],
            [1, 2, 3, 4, 5, 6])

    # ---------------------------------------------------------------- 回归
    def test_unchanged_cases(self) -> None:
        # DECIMAL 列比较、数值列 vs 规范数字字符串、文本 vs 文本保持原行为。
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE dec = 1.5 ORDER BY id"), [5])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE dec = '1.5' ORDER BY id"), [5])
        self.assertEqual(self.ids(
            "SELECT id FROM t_num WHERE bi = '01' ORDER BY id"),
            [1, 3, 5, 6, 7, 8])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc = '01' ORDER BY id"), [2])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc = ' 1' ORDER BY id"), [4])
        self.assertEqual(self.session.execute(
            "SELECT 'a' = 'A', 'abc' = 'ABC'").rows, [(0, 0)])
        # 类型未知/表达式操作数不改写
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE UPPER(vc) = 'ABC' ORDER BY id"), [11, 19])
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc IN (SELECT 1) ORDER BY id"), [1])
        # D-b C 后表达式算术（vc + 0）按运行时严格解析：'1abc' 为 NULL
        # 不再命中；'1e0' 仍命中（1.0 = 1）。
        self.assertEqual(self.ids(
            "SELECT id FROM t_str WHERE vc + 0 = 1 ORDER BY id"),
            [1, 2, 3, 4, 5, 6])

    def test_literals_and_comments_with_operators_are_untouched(self) -> None:
        # 字符串/注释里的 = 与 ? 不参与改写，语句行为不变。
        self.assertEqual(self.session.execute(
            "SELECT 'a=b' AS s, id FROM t_str WHERE id = 1").rows, [("a=b", 1)])
        self.assertEqual(self.session.execute(
            "SELECT id /* vc = 1 ? */ FROM t_str WHERE vc = '01'").rows, [(2,)])
        self.assertEqual(self.session.execute(
            "SELECT id FROM t_str WHERE vc = 'a ? b = c' OR id = 2").rows,
            [(2,)])

    def test_token_heavy_statement_stays_linear(self) -> None:
        predicate = " OR ".join(f"vc = {index}" for index in range(1, 400))
        rows = self.ids(f"SELECT id FROM t_str WHERE {predicate} ORDER BY id")
        self.assertEqual(rows[:6], [1, 2, 3, 4, 5, 6])


class CoercionProtocolTest(unittest.TestCase):
    """协议级 prepared 语句的参数类型感知改写（MySQL 二进制协议）。"""

    def setUp(self) -> None:
        from tests.doris.helper import DorisServer
        self.server = DorisServer()
        client = self.server.connect()
        client.query("CREATE DATABASE truth")
        client.init_db("truth")
        client.query(
            f"CREATE TABLE t_str (id INT NOT NULL, vc VARCHAR(20), "
            f"ch CHAR(20), st STRING) {_KEY}")
        client.query(f"INSERT INTO t_str VALUES {_T_STR_ROWS}")
        client.query(
            f"CREATE TABLE t_date (id INT NOT NULL, dt DATE) {_KEY}")
        client.query(
            "INSERT INTO t_date VALUES (1, '2024-01-01'), (2, '2024-01-02')")
        self.client = client

    def tearDown(self) -> None:
        self.client.close()
        self.server.stop()

    def test_prepared_parameter_types_match_doris(self) -> None:
        statement_id, count = self.client.prepare(
            "SELECT id FROM t_str WHERE vc = ? ORDER BY id")
        self.assertEqual(count, 1)
        # 实测 Doris 4.1.5：int/float 参数数值化，str 参数文本比较，None 为 NULL。
        self.assertEqual(self.client.execute(statement_id, [1]).rows,
                         [[1], [2], [3], [4], [5], [6]])
        self.assertEqual(self.client.execute(statement_id, [1.0]).rows,
                         [[1], [2], [3], [4], [5], [6]])
        self.assertEqual(self.client.execute(statement_id, ["1"]).rows, [[1]])
        self.assertEqual(self.client.execute(statement_id, [None]).rows, [])

    def test_prepared_parameter_order_is_preserved(self) -> None:
        statement_id, count = self.client.prepare(
            "SELECT id FROM t_str WHERE vc = ? AND id > ? ORDER BY id")
        self.assertEqual(count, 2)
        self.assertEqual(self.client.execute(statement_id, [1, 2]).rows,
                         [[3], [4], [5], [6]])
        self.assertEqual(self.client.execute(statement_id, ["01", 1]).rows,
                         [[2]])

    def test_prepared_date_parameter_types(self) -> None:
        statement_id, _count = self.client.prepare(
            "SELECT id FROM t_date WHERE dt > ? ORDER BY id")
        self.assertEqual(self.client.execute(statement_id, [20240101]).rows,
                         [[2]])
        self.assertEqual(self.client.execute(statement_id, ["2024-01-01"]).rows,
                         [[2]])

    def test_prepared_float_parameter_double_fallback(self) -> None:
        # P1-B：COM_STMT_EXECUTE 绑定 float 2e38（>= 1e38）走 double 语义，
        # 实测 Doris 命中存储 '2e38' 的行。
        self.client.query(
            f"CREATE TABLE t_huge (id INT NOT NULL, vc VARCHAR(40)) {_KEY}")
        self.client.query("INSERT INTO t_huge VALUES (1, '2e38'), (2, 'abc')")
        statement_id, count = self.client.prepare(
            "SELECT id FROM t_huge WHERE vc = ? ORDER BY id")
        self.assertEqual(count, 1)
        self.assertEqual(self.client.execute(statement_id, [2e38]).rows, [[1]])
        self.assertEqual(self.client.execute(statement_id, [1.5]).rows, [])

    def test_prepared_projection_labels_match_head(self) -> None:
        # P1-2：COM_STMT_PREPARE 列元数据与 COM_STMT_EXECUTE 结果的列名
        # 均以改写前文本为准（与 HEAD 一致）。
        statement_id, count = self.client.prepare(
            "SELECT vc = ?, id FROM t_str WHERE vc = ? ORDER BY id")
        self.assertEqual(count, 2)
        self.assertEqual(client_columns(self.client, statement_id),
                         ["vc = ?", "id"])
        result = self.client.execute(statement_id, [1, 1])
        self.assertEqual(result.columns, ["vc = ?", "id"])
        # WHERE 的 ? 绑定 int 1 -> 数值语义命中 vc 可转换行（实测行为）
        self.assertEqual(result.rows,
                         [[1, 1], [1, 2], [1, 3], [1, 4], [1, 5], [1, 6]])
        text_result = self.client.query("SELECT vc = 1 FROM t_str")
        self.assertEqual(text_result.columns, ["vc = 1"])
        union_result = self.client.query(
            "SELECT dt > 20240101 FROM t_date UNION SELECT dt > 20240102 FROM t_date")
        self.assertEqual(union_result.columns, ["dt > 20240101"])

    def test_prepared_json_comparison_raises(self) -> None:
        self.client.query(
            f"CREATE TABLE t_j (id INT NOT NULL, j JSON) {_KEY}")
        self.client.query("INSERT INTO t_j VALUES (1, '{\"a\":1}')")
        with self.assertRaises(Exception) as raised:
            self.client.query("SELECT id FROM t_j WHERE j = '{\"a\":1}'")
        self.assertEqual(getattr(raised.exception, "code", None), 1235)


def client_columns(client, statement_id: int) -> list[str]:
    """COM_STMT_PREPARE 的结果列名（ prepared_result_metadata 的列名部分）。"""
    return [name for name, _kind in client.prepared_result_metadata]


if __name__ == "__main__":
    unittest.main()
