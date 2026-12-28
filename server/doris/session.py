"""Per-client Doris session state and execution entry point."""
from __future__ import annotations

import calendar
import datetime as dt
import hashlib
import json
import math
import re
import sqlite3
import struct
import threading
import time
from decimal import (ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_UP,
                     Decimal, InvalidOperation, localcontext)

from .catalog import Catalog, ColumnMetadata, TableMetadata
from .external import (
    ExternalCatalogSecrets,
    external_table,
    get_live_catalog,
    has_snapshot_catalog,
    is_pg_host_allowed,
    iter_external_tables,
    normalize_allowed_pg_hosts,
)
from .functions import (
    BitmapAggregate,
    bitmap_contains,
    bitmap_valid,
    doris_length,
    left,
    murmur_hash3_64,
    right,
)
from .memory_block import MemoryBlockError, MemoryBlockStore
from .pg_client import (
    DEFAULT_MAX_BYTES as PG_MAX_BYTES,
    DEFAULT_MAX_ROWS as PG_MAX_ROWS,
    DEFAULT_TIMEOUT as PG_TIMEOUT,
    PgClient,
    PgClientError,
    redact_secrets,
    sqlite_type_for_doris,
)
from .sql import (
    MAX_RESULT_COLUMNS,
    MAX_SQL_NESTING,
    MAX_SQL_TOKENS,
    DorisError,
    Result,
    _table_comment,
    _value_size,
    execute,
    first_keyword,
    is_sqlite_busy_error,
    with_sql_limits,
)

_WRITE_KEYWORDS = frozenset({
    "INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER", "TRUNCATE", "REFRESH",
})

INFORMATION_SCHEMA = "information_schema"
MAX_SQLITE_VALUE_BYTES = 8 * 1024 * 1024
MAX_INFORMATION_SCHEMA_ROWS = 100_000
MAX_INFORMATION_SCHEMA_BYTES = 64 * 1024 * 1024
_MIN_LARGEINT = -(1 << 127)
_MAX_LARGEINT = (1 << 127) - 1


def _largeint_valid(value) -> int:
    if value is None or isinstance(value, bool):
        return int(value is None)
    text = str(value)
    if not re.fullmatch(r"[+-]?[0-9]{1,39}", text):
        return 0
    try:
        number = int(text)
    except ValueError:
        return 0
    return int(_MIN_LARGEINT <= number <= _MAX_LARGEINT)


def _largeint_compare(left: str, right: str) -> int:
    try:
        first, second = int(left), int(right)
        return (first > second) - (first < second)
    except (TypeError, ValueError):
        return (left > right) - (left < right)


DEFAULT_TIMEZONE_OFFSET = "+08:00"


def _parse_timezone_offset(value: str) -> dt.timezone:
    if not isinstance(value, str) or not re.fullmatch(r"[+-](?:0\d|1[0-4]):[0-5]\d", value):
        raise ValueError("Doris timezone_offset must be a fixed +HH:MM/-HH:MM offset")
    hours, minutes = int(value[1:3]), int(value[4:6])
    if hours == 14 and minutes:
        raise ValueError("Doris timezone_offset cannot exceed 14:00")
    delta = dt.timedelta(hours=hours, minutes=minutes)
    return dt.timezone(-delta if value[0] == "-" else delta)


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _format_datetime(value: dt.datetime) -> str:
    result = value.strftime("%Y-%m-%d %H:%M:%S")
    return f"{result}.{value.microsecond:06d}" if value.microsecond else result


def _parse_datetime(value, timezone: dt.timezone) -> dt.datetime | None:
    if value is None:
        return None
    try:
        if isinstance(value, dt.datetime):
            parsed = value
        elif isinstance(value, dt.date):
            parsed = dt.datetime.combine(value, dt.time())
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            if not math.isfinite(value):
                return None
            parsed = dt.datetime.fromtimestamp(value, timezone)
        elif isinstance(value, (str, bytes)):
            text = value.decode("utf-8") if isinstance(value, bytes) else value
            parsed = dt.datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
        else:
            return None
    except (OverflowError, OSError, TypeError, ValueError):
        return None
    try:
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone).replace(tzinfo=None)
    except (OverflowError, ValueError):
        return None
    return parsed


def _cast_to_int(value, lo, hi):
    """DORIS_CAST_INT(value, lo, hi)：CAST 到整数族的 Doris 语义。

    实测 Doris 4.1.5：文本走严格整数文法（可选空白/正负号/整数/`.数字`，
    不接受指数，'.5' 因无整数部分失败），向零截断，范围溢出为 NULL；
    数值输入向零截断后校验范围。lo/hi 为数值边界（D-b5：改写产物里
    -2^63 可经 DORIS_LI_SUB 文本载体生成，文本边界按整数解析）。"""
    if isinstance(lo, str) or isinstance(hi, str):
        try:
            lo = int(str(lo))
            hi = int(str(hi))
        except ValueError:
            return None
    if value is None:
        return None
    if isinstance(value, bool):
        raw = int(value)
    elif isinstance(value, int):
        raw = value
    elif isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        raw = math.trunc(value)
    else:
        text = _decode_text(value)
        if text is None:
            return None
        stripped = text.strip()
        if not _CAST_INT_TEXT_GRAMMAR.fullmatch(stripped):
            return None
        raw = math.trunc(Decimal(stripped))
    return raw if lo <= raw <= hi else None


def _cast_to_largeint(value):
    """DORIS_CAST_LARGEINT(value)：CAST 到 LARGEINT，输出文本（实测）。"""
    if value is None:
        return None
    if isinstance(value, bool):
        raw = int(value)
    elif isinstance(value, int):
        raw = value
    elif isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        raw = math.trunc(value)
    else:
        text = _decode_text(value)
        if text is None:
            return None
        stripped = text.strip()
        if not _CAST_INT_TEXT_GRAMMAR.fullmatch(stripped):
            return None
        raw = math.trunc(Decimal(stripped))
    limit = 2 ** 127  # 整数边界（Decimal 会在 28 位精度下舍入失真）
    if not (-limit <= raw < limit):
        return None
    return str(raw)


def _cast_to_decimal(value, precision: int, scale: int):
    """DORIS_CAST_DECIMAL(value, p, s)：CAST 到 DECIMAL(p, s)。

    实测 Doris 4.1.5：严格数值文法（含指数与前导点），HALF_UP 到 s 位，
    整数位超过 (p - s) 时溢出为 NULL，输出固定 s 位小数文本。"""
    if value is None:
        return None
    if isinstance(value, bool):
        exact = Decimal(int(value))
    elif isinstance(value, int):
        exact = Decimal(value)
    elif isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        exact = Decimal(repr(value))
    else:
        text = _decode_text(value)
        if text is None:
            return None
        stripped = text.strip()
        if not _NUMBER_GRAMMAR.fullmatch(stripped):
            return None
        exact = Decimal(stripped)
    try:
        with localcontext() as context:
            context.prec = max(precision + scale, 80)
            quantized = exact.quantize(
                Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None
    if quantized.copy_abs().adjusted() >= precision - scale:
        return None
    if not quantized:
        quantized = abs(quantized)  # 负零量化（-0.0000005 -> '0.00'）
    # D-b5 C（实测 19030）：DECIMAL 文本恒为定点渲染（scale ≥ 7 的
    # 小值也是 '0.0000001'，Python str 的 '1E-7' 科学计数不符合）。
    return format(quantized, "f")


def _cast_to_bool(value):
    """DORIS_CAST_BOOL(value)：CAST 到 BOOLEAN。

    实测 Doris 4.1.5：文本走布尔词表（trim/大小写不敏感），数值非零 -> 1、
    零 -> 0（1.5 -> 1、0.0 -> 0、300 -> 1），NaN 为 NULL。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return 1 if value else 0
    if isinstance(value, float):
        if math.isnan(value):
            return None
        return 1 if value != 0.0 else 0
    return _coerce_bool(value)


def _date_to_number(value, timezone: dt.timezone):
    """DORIS_DATE_TO_NUMBER(value)：DATE 列 -> yyyymmdd（实测 20240101）。"""
    moment = _datetime_moment(value, timezone=timezone)
    if moment is None:
        return None
    return moment.year * 10000 + moment.month * 100 + moment.day


def _datetime_to_number(value, timezone: dt.timezone):
    """DORIS_DATETIME_TO_NUMBER(value)：DATETIME 列 -> yyyymmddhhmmss。"""
    moment = _datetime_moment(value, timezone=timezone)
    if moment is None:
        return None
    return (moment.year * 10000 + moment.month * 100 + moment.day) * 1000000 \
        + moment.hour * 10000 + moment.minute * 100 + moment.second


def _format_date_text(value, timezone: dt.timezone):
    """DORIS_FORMAT_DATE(value)：规范化为 'YYYY-MM-DD' 文本。"""
    moment = _datetime_moment(value, timezone=timezone)
    return None if moment is None else moment.strftime("%Y-%m-%d")


def _format_datetime_text(value, scale: int, timezone: dt.timezone):
    """DORIS_FORMAT_DATETIME(value, scale)：规范化文本，HALF_UP 舍入。

    实测 Doris 4.1.5：CAST AS DATETIME 舍入到 0 位（'.5' -> +1s），
    DATETIME(3) HALF_UP 保留 3 位（5678µs -> .568）且尾零保留（.500）；
    第 7 位起小数 HALF_UP 进位到微秒（D-a2 R2）。"""
    moment = _datetime_moment(value, timezone=timezone, round_fraction=True)
    if moment is None:
        return None
    unit = 10 ** (6 - scale)
    total = (moment - _EPOCH) // dt.timedelta(microseconds=1)
    sign = -1 if total < 0 else 1
    quotient, remainder = divmod(abs(total), unit)
    if remainder * 2 >= unit:
        quotient += 1
    moment = _EPOCH + dt.timedelta(microseconds=sign * quotient * unit)
    text = moment.strftime("%Y-%m-%d %H:%M:%S")
    if scale:
        text += "." + f"{moment.microsecond:06d}"[:scale]
    return text


def _int_to_date_text(value):
    """DORIS_INT_TO_DATE(value)：紧凑 8 位整数 -> 'YYYY-MM-DD'。

    实测 Doris 4.1.5：只接受恰好 8 位，1.5/0/负数 -> NULL。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value) or value != int(value):
            return None
        value = int(value)
    if not isinstance(value, int):
        return None
    digits = str(value)
    if len(digits) != 8 or not all(ch in "0123456789" for ch in digits):
        return None
    try:
        return dt.date(int(digits[:4]), int(digits[4:6]),
                       int(digits[6:8])).isoformat()
    except ValueError:
        return None


def _int_to_datetime_text(value):
    """DORIS_INT_TO_DATETIME(value)：紧凑 14 位整数 -> 完整文本。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value) or value != int(value):
            return None
        value = int(value)
    if not isinstance(value, int):
        return None
    digits = str(value)
    if len(digits) != 14 or not all(ch in "0123456789" for ch in digits):
        return None
    try:
        moment = dt.datetime(int(digits[:4]), int(digits[4:6]),
                             int(digits[6:8]), int(digits[8:10]),
                             int(digits[10:12]), int(digits[12:14]))
    except ValueError:
        return None
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _format_double_text(value):
    """DOUBLE -> 文本（实测 Doris 4.1.5）：最短往返、整数值无小数点
    （1.0 -> '1'、9007199254740992.0 -> '9007199254740992'）、负零 -> '-0'
    （r3 csn_col_double 第 14 行：CAST('-0' AS DOUBLE) -> '-0'）、
    超大/超小走科学计数（repr 风格 '1e+20'、'1e-05'）。"""
    if value is None:
        return None
    if isinstance(value, str):
        # CAST('nan' AS DOUBLE) 的 NaN 以文本载体返回（SQLite 会把函数
        # 返回的 float NaN 替换为 NULL），已是文本则直通。
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if math.isnan(value):
        # 实测（D-a3 X4，19030 协议原始文本）：特殊值线上文本固定为
        # NaN / Infinity / -Infinity（区分于 repr 的 nan/inf）。
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    if value == 0.0:
        return "-0" if math.copysign(1.0, value) < 0 else "0"
    # D-b2 Z3 实测：整值在 < 1e16 时按整数文本（4503599627370496），
    # >= 1e16 走科学计数（4.611686018427388e+18）。
    if value == int(value) and abs(value) < 1e16:
        return str(int(value))
    return repr(value)


def _format_float32_text(value):
    """FLOAT -> 文本（实测 Doris 4.1.5）：按 32 位值的最短往返表示。
    指数 >= -4 时展开为定点并保留有效数字后的零（r3 csn_float_12：
    CAST('9007199254740993' AS FLOAT) -> '9007199000000000'、整数值无小数点
    1.0 -> '1'、负零 -> '-0'）；更小的值保持科学计数（r3 csn_float_13：
    CAST('0.0000005' AS FLOAT) -> '5e-07'）。"""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    try:
        value32 = struct.unpack("<f", struct.pack("<f", value))[0]
    except (OverflowError, struct.error):
        return "Infinity" if value > 0 else "-Infinity"
    if value32 == 0.0:
        return "-0" if math.copysign(1.0, value32) < 0 else "0"
    for precision in range(1, 10):
        text = f"{value32:.{precision}g}"
        try:
            if struct.unpack(
                    "<f", struct.pack("<f", float(text)))[0] == value32:
                if Decimal(text).adjusted() >= -4:
                    # 定点风格展开并保留有效数字后的零
                    # （9.007199e+15 -> '9007199000000000'）。
                    return format(Decimal(text), "f")
                return text  # 科学计数（5e-07）。
        except (OverflowError, struct.error, ValueError, InvalidOperation):
            continue
    return repr(value32)


# ---------------------------------------------------------------------------
# 跨类型比较的隐式转换函数（语义以真实 Doris 4.1.5 实测为准）。
# 全部为确定性纯函数：任意输入不抛异常，转换失败返回 NULL。
# ---------------------------------------------------------------------------

# 字符串 -> 数值的严格文法：允许前后空白、正负号、小数与指数；
# 十六进制、下划线、全角/非 ASCII 数字、符号后空白等一律失败为 NULL
# （实测 Doris 4.1.5：'１２３'、'١٢٣' 等 Unicode 数字不参与数值转换）。
# 文法只接受 ASCII 数字，保证进入 int()/float()/Decimal() 的文本都已校验。
_NUMBER_GRAMMAR = re.compile(
    r"[+-]?(?:(?:[0-9]+(?:\.[0-9]*)?)|(?:\.[0-9]+))(?:[eE][+-]?[0-9]+)?")
_INF_WORDS = frozenset({
    "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"})
_NUMBER_TRUE_WORDS = frozenset({"1", "t", "true", "yes", "on"})
_NUMBER_FALSE_WORDS = frozenset({"0", "f", "false", "no", "off"})
_EPOCH = dt.datetime(1970, 1, 1)
# Doris decimalv3(38,6)：6 位小数、32 位整数部分；比较时 ROUND_HALF_UP
# （实测 '0.0000005' -> 0.000001、'-0.0000005' -> -0.000001）。
_DECIMALV3_SCALE = 6
_DECIMALV3_INTEGER_DIGITS = 32
_DECIMALV3_QUANTUM = Decimal("0.000001")
_QUANTIZE_PRECISION = 80
_LARGEINT_LIMIT = Decimal(2) ** 127
_INTEGER_TEXT_GRAMMAR = re.compile(r"[+-]?[0-9]+")
# 实测：'2024-01-02  03:04:05'（多空白）、'2024-1-2'、'24-01-02'、
# '2024-01-02T03:04'、'.4999'（截断）均被接受；'2024-13-02'、
# '2024-01-02x'、紧凑 10 位（'0020240102'）、全角/非 ASCII 数字失败为 NULL。
# 文法只接受 ASCII 数字。
_DATETIME_TEXT_GRAMMAR = re.compile(
    r"([0-9]{4}|[0-9]{2})[-/. ]([0-9]{1,2})[-/. ]([0-9]{1,2})"
    r"(?:[T ]+([0-9]{1,2}):([0-9]{1,2})(?::([0-9]{1,2}))?(?:\.([0-9]+))?)?")
_COMPACT_DATETIME_GRAMMAR = re.compile(r"([0-9]+)(?:\.([0-9]+))?")
# 实测 Doris 4.1.5（Etc/UTC 会话 + SET time_zone='Asia/Shanghai' 两组探针）：
# 带数字时区偏移（'+08:00'/'+08'/'+0800'）或零偏移时区词（Z/UTC/GMT，
# 大小写不敏感，Z 可无空白前缀）的字符串，先按字面偏移换算到会话时区
# 再与 naive 列值比较；白名单以外的尾部词（'FOO'）解析失败为 NULL。
# 偏移的前一字符必须是 ASCII 数字（秒）或空白，避免误剥 '2024-01-02' 的 '-02'。
_DATETIME_OFFSET_SUFFIX = re.compile(r"[+-][0-9]{2}(?::?[0-9]{2})?$")
_CAST_INT_TEXT_GRAMMAR = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?")
_DATETIME_ZONE_WORD = re.compile(r"\s?(?:Z|UTC|GMT)$", re.IGNORECASE)


def _decode_text(value) -> str | None:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", "replace")
    if isinstance(value, str):
        return value
    return None


def _parse_strict_number(text: str):
    """按 Doris 的严格文法把字符串解析为 decimalv3(38,6) 语义的 Decimal。

    实测 Doris 4.1.5（EXPLAIN：CAST(vc AS decimalv3(38,6))）：ROUND_HALF_UP
    到 6 位小数（'0.0000005' -> 0.000001，'-0.0000005' -> -0.000001）；
    整数部分超过 32 位时 cast 溢出，比较恒不命中（返回 None）。
    inf/nan 词保留为 float（与 DOUBLE 列比较路径共用）。"""
    stripped = text.strip()
    lowered = stripped.lower()
    if lowered in _INF_WORDS:
        return math.inf if not lowered.startswith("-") else -math.inf
    if lowered.lstrip("+-") == "nan":
        # 实测（D-a3 X4）：'nan'/'NAN'/'+nan' 均为 NaN（nan 无符号语义）。
        return math.nan
    if not _NUMBER_GRAMMAR.fullmatch(stripped):
        return None
    try:
        exact = Decimal(stripped)
    except InvalidOperation:
        return None
    return _quantize_decimal(exact)


def _quantize_decimal(value: Decimal):
    """按 Doris decimalv3(38,6) 语义量化：ROUND_HALF_UP 到 6 位小数；
    整数部分超过 32 位视为 cast 溢出，返回 None。"""
    try:
        with localcontext() as context:
            context.prec = _QUANTIZE_PRECISION
            quantized = value.quantize(_DECIMALV3_QUANTUM,
                                       rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None
    if quantized.is_zero():
        return quantized
    if quantized.copy_abs().adjusted() >= _DECIMALV3_INTEGER_DIGITS:
        return None
    return quantized


def _normalize_exact(value):
    """把 SQL 值归一化为 decimalv3(38,6) 语义的 Decimal/float，未知类型返回 None。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return Decimal(int(value))
    if isinstance(value, int):
        return _quantize_decimal(Decimal(value))
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return value
        return _quantize_decimal(Decimal(repr(value)))
    text = _decode_text(value)
    if text is not None:
        return _parse_strict_number(text)
    return None


def _li_exact(value):
    """LARGEINT 精确比较的取值：整数或整数文本（ASCII 文法），否则 None。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    text = _decode_text(value)
    if text is None:
        return None
    text = text.strip()
    if not _INTEGER_TEXT_GRAMMAR.fullmatch(text):
        return None
    return int(text)


def _li_compare(left, right):
    """DORIS_LI_CMP(a, b)：LARGEINT 与整数字面量/整数列的精确 128 位比较
    （实测 EXPLAIN：`li = 9007199254740993`、`li = bi` 均无 cast）。
    任一侧不是整数时返回 NULL。"""
    first = _li_exact(left)
    second = _li_exact(right)
    if first is None or second is None:
        return None
    return (first > second) - (first < second)


def _num_compare(left, right):
    """DORIS_NUM_CMP(a, b)：精确十进制比较，返回 -1/0/1，任一侧失败为
    NULL。D-b3 Y2 实测（`vc + 0 > ?` 绑 '0.5' 命中 'nan' 行）：NaN 按
    Doris 排序语义视为最大（NaN > 任何数值；NaN = NaN）。"""
    first = _normalize_exact(left)
    second = _normalize_exact(right)
    first_nan = isinstance(first, float) and math.isnan(first)
    second_nan = isinstance(second, float) and math.isnan(second)
    if first_nan or second_nan:
        if first_nan and second_nan:
            return 0
        return 1 if first_nan else -1
    if first is None or second is None:
        return None
    if isinstance(first, float) and not math.isfinite(first):
        # g10 实测：'inf' 词参与数值比较为 NULL（字符串 -> DECIMAL 严格
        # 解析失败），不是 float 无穷比较。
        return None
    if isinstance(second, float) and not math.isfinite(second):
        return None
    if isinstance(first, Decimal) and isinstance(second, Decimal):
        return (first > second) - (first < second)
    first_float = float(first)
    second_float = float(second)
    if math.isnan(first_float) or math.isnan(second_float):
        return None
    return (first_float > second_float) - (first_float < second_float)


def _coerce_double(value):
    """DORIS_TO_DOUBLE(v)：严格文法转 DOUBLE，失败为 NULL。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return float(int(value))
    if isinstance(value, int):
        try:
            return float(value)
        except OverflowError:
            return math.inf if value > 0 else -math.inf
    if isinstance(value, float):
        return value
    text = _decode_text(value)
    if text is None:
        return None
    stripped = text.strip()
    lowered = stripped.lower()
    if lowered in _INF_WORDS:
        return math.inf if not lowered.startswith("-") else -math.inf
    if lowered.lstrip("+-") == "nan":
        # 实测（D-a3 X4）：'nan'/'NAN'/'+nan' 均为 NaN。
        return math.nan
    if not _NUMBER_GRAMMAR.fullmatch(stripped):
        return None
    try:
        return float(stripped)
    except (OverflowError, ValueError):
        # 实测（D-a3 X4，19030）：'1e400'/'-1e400' 溢出为 ±Infinity
        # （协议文本 Infinity/-Infinity），不是 NULL。
        sign = -1.0 if stripped.lstrip().startswith("-") else 1.0
        return math.inf * sign


def _coerce_float(value):
    """DORIS_TO_FLOAT(v)：严格文法转 32 位 FLOAT（字符串按 FLOAT 解析，实测）。"""
    result = _coerce_double(value)
    if result is None or math.isnan(result):
        return result
    try:
        return struct.unpack("<f", struct.pack("<f", result))[0]
    except OverflowError:
        return math.inf if result > 0 else -math.inf


def _coerce_double_cast(value):
    """CAST(... AS DOUBLE) 专用：NaN 以文本 'NaN' 返回（D-a3 X4 实测线上
    文本 NaN；SQLite 会把函数返回的 float NaN 静默替换为 NULL，因此不能用
    浮点载体）。其余与 _coerce_double 一致。"""
    result = _coerce_double(value)
    if result is not None and math.isnan(result):
        return "NaN"
    return result


def _coerce_float_cast(value):
    """CAST(... AS FLOAT) 专用：NaN 以文本 'NaN' 返回（同上）。"""
    result = _coerce_float(value)
    if result is not None and math.isnan(result):
        return "NaN"
    return result


def _doris_divide(a, b):
    """DORIS_DIVIDE(a, b)：Doris `/`——真除法得 DOUBLE，除零/任一侧 NULL
    （含文本运行时解析失败）为 NULL（D-b A/C 实测）。D-b2 Z1：nan 参与
    以文本 NaN 载体返回（SQLite 会把 float NaN 替换为 NULL）。D-b4：任意
    NaN 结果（inf/inf 等）同样以文本 NaN 载体返回（g12 实测
    1e308 * 10 % 0 样式 inf/inf 与 dbl/dbl -> NaN）。"""
    x = _coerce_double(a)
    y = _coerce_double(b)
    if x is None or y is None or y == 0:
        return None
    if (isinstance(x, float) and math.isnan(x)) \
            or (isinstance(y, float) and math.isnan(y)):
        return "NaN"
    try:
        result = x / y
    except (OverflowError, ZeroDivisionError):
        return None
    if isinstance(result, float) and math.isnan(result):
        return "NaN"
    return result


def _doris_dbl_binary(a, b, op):
    """DORIS_DBL_ADD/SUB/MUL：文本列/DOUBLE 载体参与 + - * 的运行时
    DOUBLE 语义（g12 实测：'nan' + 1 -> NaN、inf - inf -> NaN、
    inf * 0 -> NaN、'1abc' + 1 -> NULL）。NaN/±inf 结果以文本载体返回
    （SQLite 会把 float NaN 替换为 NULL），有限值返回 float（协议层按
    DOUBLE 渲染）。"""
    x = _coerce_double(a)
    y = _coerce_double(b)
    if x is None or y is None:
        return None
    try:
        result = op(x, y)
    except (OverflowError, ZeroDivisionError):
        return None
    if isinstance(result, float) and math.isnan(result):
        return "NaN"
    return result


def _doris_coalesce_int_param(value, *fallbacks):
    """DORIS_COALESCE_INT_PARAM(?, 0...)：COALESCE(字符串参数, 整数) 的
    FE 逐次执行重规划语义（g10 实测）——绑定值可按 TINYINT 解析时返回
    该整数（'7' -> 7、'9007199254740993' 溢出 -> NULL -> 0），不可解析
    时保持原字符串载体（'abc' -> 'abc'，后续算术按文本 NULL 传播）。"""
    if value is None:
        for fallback in fallbacks:
            if fallback is not None:
                return fallback
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    text = _decode_text(value)
    if text is not None:
        # g10 实测：严格整数形式（'7'）按 TINYINT 解析（范围内 -> 整数、
        # 溢出 -> NULL -> COALESCE 回退 0）；其余（' 7 '/'inf'/'abc'）保持
        # 原字符串/浮点载体——' 7 ' -> float 7.0（% 3 -> 1.0），'abc' ->
        # 'abc'（% 3 -> NULL）。
        stripped = text.strip()
        if (stripped.lstrip("+-").isdigit()
                and (stripped.isdigit()
                     or (stripped[0] in "+-" and stripped[1:].isdigit()))):
            number = int(text.strip())
            if -128 <= number <= 127:
                return number
            for fallback in reversed(fallbacks):
                if fallback is not None:
                    return fallback
            return None
        try:
            return float(text.strip())
        except ValueError:
            return value
    return None


def _doris_dbl_mod(a, b):
    """DORIS_DBL_MOD(a, b)：DOUBLE/文本载体的 % —— fmod 语义（符号跟
    被除数、保留小数；P1-5 实测 ABS(?) % 3 绑 '7' -> 1.0、MOD(?, 2) 绑
    '1e2' -> 0.0）。任一侧 NULL/不可解析 NULL；除零 NULL；NaN/±inf
    结果以文本 NaN 载体返回（g12 实测 dbl % 2 -> NaN）。"""
    x = _coerce_double(a)
    y = _coerce_double(b)
    if x is None or y is None or y == 0:
        return None
    if not math.isfinite(x) or not math.isfinite(y):
        return "NaN"
    try:
        result = math.fmod(x, y)
    except (OverflowError, ValueError):
        return None
    if isinstance(result, float) and math.isnan(result):
        return "NaN"
    return result


def _doris_predicate(value):
    """IF / CASE WHEN 文本条件的真值表（D-b5 四，g9 实测 19030 的 33 词）：
    去首尾空白后不区分大小写等于 1/true/yes/on/t -> 真；其它任何非 NULL
    字符串（'01'、'+1'、'1.0'、'1.5'、'1abc'、''、'false'、'0'、'F'、
    '-1'、'nan'、' '、'2'、'01 '、'1.00'…）-> 假；数值非零为真；
    NULL -> NULL。与 CAST(x AS BOOLEAN)（未知词 NULL）和 ||（三值逻辑）
    的规则不同，不得合并。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return 1 if value else 0
    text = _decode_text(value)
    if text is None:
        return None
    lowered = text.strip().lower()
    return 1 if lowered in _NUMBER_TRUE_WORDS else 0


def _doris_if(args):
    """IF(cond, a, b)（D-b5 四 g9 实测 19030）：cond 按 _doris_predicate
    真值表（'true'/'1'/'yes'/'on'/'t' -> 真、'01'/'1.0'/'abc'/'' -> 假、
    NULL -> 假分支），真返回 a、假/NULL 返回 b。"""
    if len(args) != 3:
        return None
    condition, branch_a, branch_b = args
    truth = _doris_predicate(condition)
    if truth is None or truth == 0:
        return branch_b
    return branch_a


def _doris_dec_divide(a, b, scale_a, scale_b):
    """DORIS_DEC_DIVIDE(a, b, s1, s2)：DECIMAL 类型函数结果的精确除法，
    文本按 Doris 规则渲染（scale = s1 + s2 + 4，HALF_UP；g12/矩阵实测
    ROUND(7.4) / 2 -> '3.5000'、CEIL(7.4) / 2 -> '4.0000'）。任一侧 NULL
    或不可解析 -> NULL；除零 -> NULL。"""
    if a is None or b is None:
        return None
    try:
        left = _doris_decimal_arg(a)
        right = _doris_decimal_arg(b)
        s1 = int(scale_a)
        s2 = int(scale_b)
    except (TypeError, ValueError):
        return None
    if left is None or right is None or right == 0:
        return None
    result_scale = s1 + s2 + 4
    with localcontext() as ctx:
        ctx.prec = max(len(left.as_tuple().digits) + result_scale + 10, 60)
        try:
            quotient = left / right
            quantized = quotient.quantize(
                Decimal(1).scaleb(-result_scale), rounding=ROUND_HALF_UP)
        except (InvalidOperation, OverflowError):
            return None
    return str(quantized)


def _doris_ln(value):
    """DORIS_LN(v)：自然对数（Doris LOG/LN 同 MySQL 为自然对数；矩阵实测
    LOG(20240131) -> 16.823...）。0/负数/不可解析 NULL。"""
    x = _coerce_double(value)
    if x is None or isinstance(x, float) and math.isnan(x):
        return None
    if x <= 0:
        return None
    try:
        return math.log(x)
    except (OverflowError, ValueError):
        return None


def _doris_math1(value, function):
    """单实参 DOUBLE 数学函数（SINH/COSH/TANH，P3）：结果文本走 DOUBLE
    规则（声明 DOUBLE 后整值渲染 '0'/'1'）；NaN 以文本载体返回。"""
    x = _coerce_double(value)
    if x is None:
        return None
    if isinstance(x, float) and math.isnan(x):
        return "NaN"
    try:
        result = function(x)
    except (OverflowError, ValueError):
        return None
    if isinstance(result, float) and math.isnan(result):
        return "NaN"
    return result


def _doris_log(value):
    """DORIS_LOG(v)：自然对数（MySQL LOG(X) 语义，实测 LOG(d) = LN(d)）。"""
    return _doris_ln(value)


def _doris_exp(value):
    """DORIS_EXP(v)：e^v（溢出为 inf 浮点载体，协议层渲染 Infinity）。"""
    x = _coerce_double(value)
    if x is None:
        return None
    if isinstance(x, float) and math.isnan(x):
        return "NaN"
    try:
        return math.exp(x)
    except OverflowError:
        return math.inf if x > 0 else 0.0


def _doris_div(a, b):
    """DORIS_DIV(a, b)：向零截断的整数除法。D-b2 Z1 实测：inf/nan/除零/
    |商| 超出 BIGINT 一律 NULL（dbl=1e20 时 dbl DIV 2 -> NULL）。D-b2：
    双整数输入走精确整数商（9223372036854775807 DIV 2 -> 4611686018427387903，
    浮点路径丢个位）。"""
    xa = _doris_exact_int(a)
    ya = _doris_exact_int(b)
    if xa is not None and xa is not _NOT_EXACT \
            and ya is not None and ya is not _NOT_EXACT:
        if ya == 0:
            return None
        quotient = abs(xa) // abs(ya)
        if (xa < 0) != (ya < 0):
            quotient = -quotient
        if abs(quotient) >= 1 << 63:
            return None
        return quotient
    x = _coerce_double(a)
    y = _coerce_double(b)
    if x is None or y is None:
        return None
    if not math.isfinite(x) or not math.isfinite(y):
        return None
    # D-b4 g10 实测：DIV 对浮点除数先向零截断再整除（7 DIV 1.5 -> 7、
    # 7 DIV 2.4 -> 3、10 DIV 2.5 -> 5、7 DIV 0.5 -> NULL）。
    ya = int(y)
    if ya == 0:
        return None
    quotient = int(x) // ya
    if (x < 0) != (ya < 0):
        quotient = -abs(quotient)
    if abs(quotient) >= 1 << 63:
        return None
    return quotient


def _doris_mod(a, b):
    """DORIS_MOD(a, b) 与 `%`：符号跟被除数、小数保留。D-b2 Z1 实测：
    除零 NULL；'inf'/'nan' 参与 -> NaN；有限值按十进制字面形态计算
    （7.9 % 2 -> 1.9 避免浮点尾差）；双整数输入返回整数。"""
    # int 绑定（BIGINT/整型列、整型字面量）走精确整数路径（审查发现 1：
    # MOD(9007199254740993, 1000000007) -> 191690600）。
    if (isinstance(a, int) and not isinstance(a, bool)
            and isinstance(b, int) and not isinstance(b, bool)):
        if b == 0:
            return None
        result = abs(a) % abs(b)
        return -result if a < 0 else result
    x = _coerce_double(a)
    y = _coerce_double(b)
    if x is None or y is None:
        return None
    if y == 0:
        return None
    if not math.isfinite(x) or not math.isfinite(y):
        # D-b2 Z1 实测：'inf'/'nan' 参与 % / MOD -> NaN（SQLite 会把
        # float NaN 载体替换为 NULL，须以文本返回）。
        return "NaN"
    # D-b2 实测：双整值浮点（1e1、1e308 是 scale 0 的 DECIMAL 字面量）
    # 输出整数文本（MOD(1e1, 3) -> 1、MOD(1e308, 3) -> 2）；任一侧带
    # 小数保持浮点文本（7.5 % 2 -> 1.5、7 % 2.5 -> 2.0）。
    if isinstance(x, float) and isinstance(y, float) \
            and x == int(x) and y == int(y):
        # 用 float 的精确十进制展开（Decimal(float)），与真实 Doris 对
        # DOUBLE 字面量的精确语义一致（MOD(1e308, 3) -> 2 而非 10^308 mod
        # 3 的 1）；str() 最短表示会丢掉尾差。
        xa = Decimal(x)
        ya = Decimal(y)
        with localcontext() as ctx:
            ctx.prec = max(max(xa.adjusted(), ya.adjusted()) + 15, 28)
            result = xa % ya
        value = int(result)
        return value if abs(value) < (1 << 63) else str(value)
    xa = Decimal(str(x))
    ya = Decimal(str(y))
    with localcontext() as ctx:
        # 大数量级（dbl=1e20、LARGEINT 文本经浮点载体）的取模需要足够
        # 精度，否则 Decimal % 抛 DivisionImpossible（精度须覆盖被除数
        # 的完整数量级）。
        ctx.prec = max(max(xa.adjusted(), ya.adjusted()) + 15, 28)
        result = xa % ya  # Decimal % 符号跟被除数（同 C 语义）
    return float(result)


def _doris_exact_int(value):
    """int 绑定（BIGINT/整型列、整型字面量）的精确载体（D-b 审查发现 1：
    BIGINT/LARGEINT 输入不得经过浮点）；其它载体返回 _NOT_EXACT。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    return _NOT_EXACT


class _NotExact:
    """哨兵：非精确整数输入。"""


_NOT_EXACT = _NotExact()


def _doris_li_exact(value):
    """LARGEINT 变体的精确载体：str/int 都转为任意精度 int。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = _decode_text(value)
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"[+-]?[0-9]+", text):
            return int(text)
    return None


def _li_carrier(x):
    """D-b2 Z1：超 int64 量级的结果以 str 文本返回（SQLite 无法承载
    > 2^63-1 的整数，返回 int 会触发 'string or blob too big'）。"""
    return str(x) if abs(x) > (1 << 63) - 1 else x


def _doris_abs_li(value):
    """DORIS_ABS_LI(v)：LARGEINT 的精确绝对值（实测 30 位原样）。"""
    x = _doris_li_exact(value)
    return None if x is None else _li_carrier(abs(x))


def _doris_floor_li(value):
    x = _doris_li_exact(value)
    return None if x is None else _li_carrier(x)


def _doris_ceil_li(value):
    x = _doris_li_exact(value)
    return None if x is None else _li_carrier(x)


def _doris_round_li(value, digits=0):
    x = _doris_li_exact(value)
    if x is None:
        return None
    try:
        d = int(digits)
    except (TypeError, ValueError):
        d = 0
    if d <= 0:
        return _li_carrier(x)
    return _li_carrier(int(Decimal(x).quantize(Decimal(1).scaleb(-d),
                                               rounding=ROUND_HALF_UP)))


def _doris_truncate_li(value, digits=0):
    x = _doris_li_exact(value)
    if x is None:
        return None
    try:
        d = int(digits)
    except (TypeError, ValueError):
        d = 0
    if d <= 0:
        return _li_carrier(x)
    return _li_carrier(int(Decimal(x).quantize(Decimal(1).scaleb(-d),
                                               rounding=ROUND_DOWN)))


def _doris_decimal_arg(value):
    """D-b2 Z2：ROUND/FLOOR/CEIL/TRUNCATE 实参的精确十进制解析。

    int/整型文本/十进制文本（含指数）-> Decimal；浮点按 str 精确表示 ->
    Decimal；'inf'/'nan' 词与非法文本 -> None（函数返回 NULL）。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return Decimal(int(value))
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = _decode_text(value)
    if isinstance(value, str):
        text = value.strip()
        lowered = text.lower()
        if lowered.lstrip("+-") in {"inf", "infinity", "nan"}:
            return None
        if _ARITH_STRICT_DECIMAL.fullmatch(text):
            return Decimal(text)
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    return None


_ARITH_STRICT_DECIMAL = re.compile(
    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _doris_abs(value):
    """DORIS_ABS(v)：BIGINT/LARGEINT/整型文本保留精确整数（实测
    ABS(-9007199254740993) -> 9007199254740993、30 位 LARGEINT 原样）；
    文本载体（字符串字面量/文本列）按 DOUBLE 语义科学计数渲染
    （g8 实测 ABS('-9223372036854775808') -> '9.223372036854776e+18'）。
    DECIMAL 字面量（改写产物加引号实参）走 DORIS_DEC_ABS 精确展开。"""
    exact = _doris_exact_int(value)
    if exact is _NOT_EXACT:
        x = _coerce_double(value)
        if x is None:
            return None
        if isinstance(x, float) and math.isnan(x):
            # D-b2 Z1 实测：ABS('nan') -> 文本 NaN（SQLite 会把 float
            # NaN 载体替换为 NULL）。
            return "NaN"
        return abs(x)
    if exact is None:
        return None
    result = abs(exact)
    # D-b3 W2：int64 最小值的 ABS 超出 SQLite 整数载体。
    return str(result) if result > (1 << 63) - 1 else result


def _doris_dec_abs(value):
    """DORIS_DEC_ABS(v)：DECIMAL 字面量实参的精确绝对值（D-b2 Z1 实测
    ABS(1e30) -> 1000…000 精确展开；DECIMAL 量级内按十进制展开，范围外
    保持 DOUBLE 文本）。"""
    exact = _doris_exact_int(value)
    if exact is _NOT_EXACT:
        x = _coerce_double(value)
        if x is None:
            return None
        if isinstance(x, float) and math.isnan(x):
            return "NaN"
        result = abs(x)
        if isinstance(result, float) and math.isfinite(result) \
                and result == int(result) and 2 ** 53 <= result < 1e38:
            return str(int(Decimal(str(result))))
        return result
    if exact is None:
        return None
    result = abs(exact)
    return str(result) if result > (1 << 63) - 1 else result


def _doris_sign(value):
    """DORIS_SIGN(v)：-1/0/1（精确整数路径同）。D-b2 Z1 实测：
    SIGN('nan') -> 1、SIGN('inf') -> 1、SIGN('abc') -> NULL。"""
    exact = _doris_exact_int(value)
    if exact is _NOT_EXACT:
        x = _coerce_double(value)
        if x is None:
            return None
        if isinstance(x, float) and math.isnan(x):
            return 1
        return (x > 0) - (x < 0)
    if exact is None:
        return None
    return (exact > 0) - (exact < 0)


def _doris_sqrt(value):
    """DORIS_SQRT(v)：负数/解析失败为 NULL（D-b F 实测 SQRT(-9007199254740993)
    -> NULL、SQRT(9223372036854775807) -> 3037000499.97605——DOUBLE 语义）。"""
    x = _coerce_double(value)
    if x is None:
        return None
    if isinstance(x, float) and math.isnan(x):
        # D-b2 Z1 实测：SQRT('nan') -> 文本 NaN（SQLite 会把 float NaN
        # 替换为 NULL，因此不能以浮点载体返回）。
        return "NaN"
    if x < 0:
        return None
    # D-b3 Y3：inf 以 float 载体返回（SQRT 声明 DOUBLE：文本协议渲染
    # 'Infinity'、二进制协议与真实一致为 inf）。
    return math.sqrt(x)


def _doris_pow(a, b):
    """DORIS_POW(a, b)：解析失败为 NULL（D-b F）。"""
    x = _coerce_double(a)
    y = _coerce_double(b)
    if x is None or y is None:
        return None
    try:
        result = math.pow(x, y)
    except (OverflowError, ValueError):
        return None
    if isinstance(result, float) and math.isnan(result):
        # D-b2 Z1 实测：POW('nan', 2) -> 文本 NaN。
        return "NaN"
    # D-b3 Y3：inf 以 float 载体返回（POW 声明 DOUBLE：文本渲染
    # 'Infinity'、二进制与真实一致为 inf/-inf）。
    return result


def _doris_round(*args):
    """DORIS_ROUND(x[, d[, literal_scale]])：十进制 HALF_UP。D-b2 Z2 实测：
    文本/字面量按精确十进制解析（ROUND(9007199254740993.4) ->
    9007199254740993、ROUND(12345678901234567890.5) -> 12345678901234567891）；
    ROUND(1e30) -> 1000000000000000000000000000000；ROUND('inf', 2) -> NULL。
    D-b4 实测：整数输入返回整数文本（ROUND(7, 2) -> 7、TRUNCATE(20240131,
    1) -> 20240131，不带 scale 尾零）。
    D-b5 C（实测 19030）：首参为 DECIMAL 字面量载体（改写层附带第三个
    实参 = 字面量 scale）时结果 scale = min(字面量 scale, d)——
    ROUND(1e0, 1) -> '1'、ROUND(1e1, 2) -> '10'、ROUND(1e-7, 9) ->
    '0.0000001'、TRUNCATE(1.5, 4) -> '1.5'；字符串实参仍按 scale = d
    （ROUND('2', 2) -> '2.00'）。"""
    value = args[0] if args else None
    digits = args[1] if len(args) > 1 else 0
    literal_scale = None
    if len(args) > 2:
        try:
            literal_scale = int(args[2])
        except (TypeError, ValueError):
            literal_scale = None
    if isinstance(value, int) and not isinstance(value, bool):
        try:
            d0 = int(digits)
        except (TypeError, ValueError):
            d0 = 0
        if d0 < 0:
            with localcontext() as ctx:
                ctx.prec = max(len(str(value)) + abs(d0) + 8, 40)
                quant = Decimal(value).quantize(
                    Decimal(1).scaleb(-d0), rounding=ROUND_HALF_UP)
            result = int(quant)
            return result if abs(result) < 1 << 63 else str(result)
        return value
    exact = _doris_decimal_arg(value)
    if exact is not None:
        try:
            d0 = int(digits)
        except (TypeError, ValueError):
            d0 = 0
        if literal_scale is not None and d0 > 0:
            # D-b5 C：DECIMAL 字面量载体，结果 scale = min(字面量 scale, d)。
            d0 = min(literal_scale, d0)
        if d0 < 0:
            # 负 d：ROUND(123.456, -1) -> 120（十位 HALF_UP）。
            with localcontext() as ctx:
                ctx.prec = max(len(exact.as_tuple().digits) + abs(d0) + 5,
                       exact.adjusted() + abs(d0) + 8, 40)
                quant = exact.quantize(Decimal(1).scaleb(-d0),
                                       rounding=ROUND_HALF_UP)
            result = int(quant)
            return result if abs(result) < 1 << 63 else str(result)
        if d0 == 0:
            result = exact.to_integral_value(rounding=ROUND_HALF_UP)
            result = int(result)
            return result if abs(result) < 1 << 63 else str(result)
        with localcontext() as ctx:
            ctx.prec = max(len(exact.as_tuple().digits) + abs(d0) + 5,
                       exact.adjusted() + abs(d0) + 8, 40)
            quant = exact.quantize(Decimal(1).scaleb(-d0),
                                   rounding=ROUND_HALF_UP)
        if isinstance(value, float):
            # D-b4 P2-3（实测 19030）：首参 DOUBLE 类型表达式时结果按
            # DOUBLE 文本（ROUND(2.0, 2) -> '2'、ROUND(2.3333333333333335,
            # 2) -> '2.33'）；DECIMAL 字面量文本载体保持 scale 文本不变。
            number = float(quant)
            if number == int(number) and abs(number) < 1e16:
                return int(number)
            return number
        # D-b5 C（实测）：DECIMAL 文本恒为定点（'0.0000001' 而非 '1E-7'）。
        return format(quant, "f")
    return None  # inf/nan/非数值文本 -> NULL（实测 ROUND('inf', 2)）


def _doris_floor(value):
    """DORIS_FLOOR(v)：向下取整，精确十进制解析（D-b2 Z2 实测：
    FLOOR(9007199254740993.7) -> 9007199254740993）；inf/nan/非数值 NULL。"""
    exact = _doris_decimal_arg(value)
    if exact is not None:
        result = exact.to_integral_value(rounding=ROUND_FLOOR)
        result = int(result)
        return result if abs(result) < 1 << 63 else str(result)
    return None


def _doris_ceil(value):
    """DORIS_CEIL/CEILING(v)：向上取整，精确十进制解析（D-b2 Z2 实测：
    CEIL(9007199254740992.2) -> 9007199254740992）。inf/nan/非数值 NULL。"""
    exact = _doris_decimal_arg(value)
    if exact is not None:
        result = exact.to_integral_value(rounding=ROUND_CEILING)
        result = int(result)
        return result if abs(result) < 1 << 63 else str(result)
    return None


def _doris_truncate(*args):
    """DORIS_TRUNCATE(x[, d[, literal_scale]])：向零截断（D-b2 Z2 实测：
    TRUNCATE(vc, 1) -> '9007199254740993.0'、TRUNCATE('inf', 1) -> NULL）。
    D-b4 实测：整数输入返回整数文本（TRUNCATE(20240131, 1) -> 20240131）。
    D-b5 C（实测 19030）：首参为 DECIMAL 字面量载体（改写层附带第三个
    实参 = 字面量 scale）时结果 scale = min(字面量 scale, d)——
    TRUNCATE(1e0, 1) -> '1'、TRUNCATE(1e1, 1) -> '10'、
    TRUNCATE(1e30, 1) -> '1000000000000000000000000000000'、
    TRUNCATE(1e-7, 9) -> '0.0000001'；字符串实参仍按 scale = d
    （TRUNCATE('2', 2) -> '2.00'）。"""
    value = args[0] if args else None
    digits = args[1] if len(args) > 1 else 0
    literal_scale = None
    if len(args) > 2:
        try:
            literal_scale = int(args[2])
        except (TypeError, ValueError):
            literal_scale = None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    exact = _doris_decimal_arg(value)
    if exact is not None:
        try:
            d0 = int(digits)
        except (TypeError, ValueError):
            d0 = 0
        if literal_scale is not None and d0 > 0:
            # D-b5 C：DECIMAL 字面量载体，结果 scale = min(字面量 scale, d)。
            d0 = min(literal_scale, d0)
        if d0 <= 0:
            result = exact.to_integral_value(rounding=ROUND_DOWN)
            result = int(result)
            return result if abs(result) < 1 << 63 else str(result)
        with localcontext() as ctx:
            ctx.prec = max(len(exact.as_tuple().digits) + abs(d0) + 5,
                       exact.adjusted() + abs(d0) + 8, 40)
            quant = exact.quantize(Decimal(1).scaleb(-d0),
                                   rounding=ROUND_DOWN)
        # 实测保留 scale 尾零（'1E+2' 规范化为 '100.0'；指数形式字符串
        # 实参真实 Doris 按载入类型走 DOUBLE/DECIMAL 混合语义——矩阵外
        # 差异，保持既有行为）；浮点载体（SQLite 已把字面量转 double，
        # scale 语义为
        # DECIMAL 字面量族）整值去尾零（TRUNCATE(1e0, 1) -> '1'），
        # normalize 产生科学计数时退回定点。
        # D-b4 P2-3（实测）：首参 DOUBLE 类型表达式时结果按 DOUBLE 文本
        # （TRUNCATE(ABS(7) / ABS(3), 1) -> '2.3'、整值 -> '2'）；
        # 文本/DECIMAL 字面量载体保持 scale 文本（'9007199254740993.0'）。
        # D-b5 C（实测）：真实 Doris 的 DECIMAL 文本恒为定点（scale ≥ 7
        # 的小值也是 '0.0000001' 而非 '1E-7'）——format 'f' 定点渲染。
        text = format(quant, "f")
        if isinstance(value, float):
            number = float(quant)
            if number == int(number) and abs(number) < 1e16:
                return int(number)
            normalized = str(quant.normalize())
            if "E" not in normalized:
                return number
        return text


_INTERVAL_SUPPORTED_UNITS = ("YEAR", "QUARTER", "MONTH", "WEEK", "DAY",
                             "HOUR", "MINUTE", "SECOND")


def _interval_unit_error(unit: str) -> DorisError:
    return DorisError(
        f"Unsupported time stamp add time unit: {unit}, supported time "
        f"unit: YEAR/QUARTER/MONTH/WEEK/DAY/HOUR/MINUTE/SECOND",
        code=1105, sqlstate="HY000")


def _interval_amount(amount):
    """INTERVAL 数量：整数字面量/参数精确；小数截断（1.5 DAY -> 1）；
    '1' 文本 -> 1；NULL/'abc'/超 int32 -> NULL。"""
    if amount is None:
        return None
    if isinstance(amount, bool):
        return int(amount)
    if isinstance(amount, int):
        return amount
    if isinstance(amount, float):
        if not math.isfinite(amount):
            return None
        return int(amount)
    text = _decode_text(amount)
    if text is None:
        return None
    text = text.strip()
    if _INTEGER_TEXT_GRAMMAR.fullmatch(text):
        value = int(text)
        return value if abs(value) <= 2147483647 else None
    # 实测：INTERVAL 1.5 DAY 按 1（小数截断，向零取整）。
    if _CAST_INT_TEXT_GRAMMAR.fullmatch(text):
        try:
            value = int(Decimal(text))
        except Exception:
            return None
        return value if abs(value) <= 2147483647 else None
    return None


def _interval_add(value, amount, unit, *, negative, timezone):
    """DATE_ADD/DATE_SUB/`± INTERVAL n unit` 核心（D-b2 E2 实测）。

    - MONTH/YEAR/QUARTER 月末钳制；WEEK=7 DAY；HOUR/MINUTE/SECOND 提升为
      DATETIME（DATE 输入 + DAY 及以上仍为 DATE 文本；int 输入按
      DATETIME 文本返回）。
    - NULL（值/数量/单位）、'abc'、超 int32 数量 -> NULL。
    - 超出日期范围 -> 1105 `Operation day_add of …, … out of range`。
    - MICROSECOND -> 1105 Unsupported time stamp add time unit。"""
    if value is None or amount is None or unit is None:
        return None
    unit_upper = str(unit).strip().upper()
    if unit_upper == "MICROSECOND" or unit_upper not in _INTERVAL_SUPPORTED_UNITS:
        raise _interval_unit_error(unit_upper)
    n = _interval_amount(amount)
    if n is None:
        return None
    if negative:
        n = -n
    raw = _decode_text(value)
    text = raw.strip() if isinstance(raw, str) else None
    parsed = _parse_datetime_key_text(text) if text is not None else None
    if parsed is None:
        if isinstance(value, int) and not isinstance(value, bool) \
                and len(str(value)) in (8, 14):
            try:
                digits = str(value)
                moment = dt.datetime(int(digits[:4]), int(digits[4:6]),
                                     int(digits[6:8]))
                moment = moment.replace(microsecond=0)
                # 实测：int 基座（DATE_ADD(20240131, INTERVAL 1 DAY)）按
                # DATETIME 文本返回。
                had_time = True
            except ValueError:
                return None
        else:
            return None
    else:
        moment, offset_minutes = parsed
        if offset_minutes is not None:
            moment = moment.replace(
                tzinfo=dt.timezone(dt.timedelta(minutes=offset_minutes)))
            moment = moment.astimezone(timezone).replace(tzinfo=None)
        had_time = (moment.hour != 0 or moment.minute != 0
                    or moment.second != 0 or moment.microsecond != 0) or \
            bool(re.search(r"[0-9]{1,2}:[0-9]{2}", text)) or \
            len(text) >= 14 and text[:1].isdigit() and len(text) >= 14
    base_text = moment.strftime("%Y-%m-%d")
    if unit_upper in {"YEAR", "QUARTER", "MONTH"}:
        months = n * {"YEAR": 12, "QUARTER": 3, "MONTH": 1}[unit_upper]
        total = moment.year * 12 + (moment.month - 1) + months
        new_year = total // 12
        new_month = total % 12 + 1
        last_day = calendar.monthrange(new_year, new_month)[1]
        new_day = min(moment.day, last_day)
        try:
            result = dt.datetime(new_year, new_month, new_day,
                                 moment.hour, moment.minute, moment.second,
                                 moment.microsecond)
        except (ValueError, OverflowError):
            unit_action = f"{unit_upper.lower()}_{'sub' if negative else 'add'}"
            raise DorisError(
                f"Operation {unit_action} of {base_text}, {abs(n)} "
                f"out of range", code=1105, sqlstate="HY000") from None
    else:
        # n 已含符号（negative 时取负），这里不再重复取负。
        seconds = n * {"WEEK": 7 * 86400, "DAY": 86400, "HOUR": 3600,
                       "MINUTE": 60, "SECOND": 1}[unit_upper]
        try:
            result = moment + dt.timedelta(seconds=seconds)
        except (ValueError, OverflowError):
            unit_action = f"{unit_upper.lower()}_{'sub' if negative else 'add'}"
            raise DorisError(
                f"Operation {unit_action} of {base_text}, {abs(n)} "
                f"out of range", code=1105, sqlstate="HY000") from None
    if not had_time and unit_upper in {"YEAR", "QUARTER", "MONTH", "WEEK",
                                       "DAY"}:
        return result.strftime("%Y-%m-%d")
    # 实测：带小数秒的基座保留小数秒（'…10:20:30.5' + 1 SECOND =
    # 2024-01-31 10:20:31.5）；微秒尾零截断（.500000 -> .5）。
    result_text = result.strftime("%Y-%m-%d %H:%M:%S")
    if result.microsecond:
        result_text += (".%06d" % result.microsecond).rstrip("0")
    return result_text


def _doris_interval_add(value, amount, unit, timezone):
    return _interval_add(value, amount, unit, negative=False, timezone=timezone)


def _doris_interval_sub(value, amount, unit, timezone):
    return _interval_add(value, amount, unit, negative=True, timezone=timezone)


def _doris_datediff(a, b, timezone):
    """DATEDIFF(a, b)：天数差 INT，忽略时间部分；任一方无效 -> NULL。"""
    da = _datetime_moment(a, timezone=timezone)
    db = _datetime_moment(b, timezone=timezone)
    if da is None or db is None:
        return None
    return (dt.datetime(da.year, da.month, da.day)
            - dt.datetime(db.year, db.month, db.day)).days


def _doris_bool_or(*values):
    """DORIS_BOOL_OR(*v)：`||` 的三值逻辑或（D-b I 实测：|| ≡
    CAST(x AS BOOLEAN) OR CAST(y AS BOOLEAN)，布尔词表沿用第一轮；
    数值非零为真，NULL 按三值逻辑：任一真 -> 1，无真且有 NULL -> NULL，
    全 0 -> 0）。OR 满足结合律，链式 `a || b || c` 折叠为多参数。"""
    def as_bool(v):
        if v is None:
            return None
        if isinstance(v, bool):
            return int(v)
        if isinstance(v, (int, float)):
            return 1 if v else 0
        return _coerce_bool(v)
    saw_zero = False
    saw_null = False
    for v in values:
        x = as_bool(v)
        if x == 1:
            return 1
        if x is None:
            saw_null = True
        elif x == 0:
            saw_zero = True
    if saw_zero and not saw_null:
        return 0
    return None


def _coerce_bool(value):
    """DORIS_TO_BOOL(v)：BOOLEAN 的字符串词表（trim 后不区分大小写，实测）。"""
    text = _decode_text(value)
    if text is None:
        return None
    word = text.strip().lower()
    if word in _NUMBER_TRUE_WORDS:
        return 1
    if word in _NUMBER_FALSE_WORDS:
        return 0
    return None


def _coerce_text(value):
    """DORIS_TO_TEXT(v)：BLOB 绑定参数按 UTF-8 解码为文本（与 Doris 一致）。"""
    if value is None:
        return None
    text = _decode_text(value)
    if text is not None:
        return text
    return str(value)


def _doris_li_arith(a, b, op, *, divide=False):
    """D-b2 实测：LARGEINT 列与整数的 + - * % DIV 是精确 int128 语义
    （li + 1 -> 9007199254740994、-1234…890 DIV 2 -> -6172…945 原样），
    仅 `/` 走 DOUBLE。超 int64 结果以文本返回（Z1 约定）；NULL 传播；
    不可解析实参（晚绑定文本）为 NULL 不抛异常。"""
    xa = _doris_li_exact(a)
    ya = _doris_li_exact(b)
    if xa is None or ya is None:
        return None
    if divide:
        if ya == 0:
            return None
        quotient = abs(xa) // abs(ya)
        if (xa < 0) != (ya < 0):
            quotient = -quotient
        return _li_carrier(quotient)
    if op is _MOD_OP:
        # D-b4 g1 实测：LARGEINT 语义 % 符号跟被除数（ABS(7) % -3 -> 1、
        # -7 % 3 -> -1，C 语义），除零 NULL（不再抛异常）。第二实参不是
        # 精确整数（PREPARE 期未知类型的字符串参数）时按 DOUBLE fmod
        # （g10 实测 ABS(7) % ? 绑 '1.5' -> 1.0）。
        if ya == 0:
            return None
        result = abs(xa) % abs(ya)
        return _li_carrier(-result if xa < 0 else result)
    return _li_carrier(op(xa, ya))


def _li_div_flexible(a, b):
    """DORIS_LI_DIV 运行时入口：双精确整数走 int128 向零截断整除；任一
    非精确整数（字符串参数）按 Doris DIV 语义（除数先向零截断再整除，
    g10 实测 ABS(7) DIV ? 绑 '1.5' -> 7）。除零 NULL。"""
    xa = _doris_li_exact(a)
    ya = _doris_li_exact(b)
    if xa is not None and ya is not None:
        if ya == 0:
            return None
        quotient = abs(xa) // abs(ya)
        if (xa < 0) != (ya < 0):
            quotient = -quotient
        return _li_carrier(quotient)
    return _doris_div(a, b)


def _li_mod_flexible(a, b):
    """DORIS_LI_MOD 运行时入口：双精确整数走 int128 C 语义余数；任一
    非精确整数（字符串参数）按 DOUBLE fmod（NaN/±inf -> 文本 NaN）。
    除零 NULL。"""
    xa = _doris_li_exact(a)
    ya = _doris_li_exact(b)
    if xa is not None and ya is not None:
        if ya == 0:
            return None
        result = abs(xa) % abs(ya)
        return _li_carrier(-result if xa < 0 else result)
    return _doris_dbl_mod(a, b)


class _ModSentinel:
    pass


_MOD_OP = _ModSentinel()


def _li_mod_exact(xa, ya):
    # LARGEINT % 与 % 语义同 C：符号跟被除数（divmod 的 Python % 同）。
    if ya == 0:
        return None
    result = abs(xa) % abs(ya)
    return _li_carrier(-result if xa < 0 else result)


def _parse_datetime_key_text(text: str, *, round_fraction: bool = False):
    """解析字符串形式的日期/时间（已 strip），返回 (naive, offset_minutes)。

    naive 是字面量所写的本地时间；offset_minutes 是尾部数字时区偏移
    （'+08:00'/'+08'/'+0800'）换算的分钟数，无偏移为 None。零偏移时区词
    （Z/UTC/GMT，大小写不敏感，Z 可无空白前缀）剥离并记 offset_minutes=0；
    白名单以外的尾部词不剥离，导致主文法解析失败返回 None。
    偏移的前一字符必须是 ASCII 数字（秒）或空白，避免误剥
    '2024-01-02' 的 '-02' 尾段。
    """
    offset_minutes = None
    offset_match = _DATETIME_OFFSET_SUFFIX.search(text)
    if offset_match is not None and offset_match.start() > 0:
        # 偏移前面必须是空白、"冒号+两位数字"（秒）或小数秒（'.242'），
        # 否则形如 '2024-01-02' 的日期尾段 '-02' 会被误判为偏移。
        start = offset_match.start()
        looks_like_offset = (
            text[start - 1] == " "
            or (text[start - 1] in "0123456789" and start >= 3
                and text[start - 3] == ":"
                and all(ch in "0123456789" for ch in text[start - 2:start]))
            or (text[start - 1] in "0123456789"
                and re.search(r"\.\d+$", text[:start]) is not None))
        if looks_like_offset:
            sign = -1 if text[start] == "-" else 1
            digits = text[start + 1:]
            hours = int(digits[:2])
            rest = digits[2:].replace(":", "", 1)
            minutes = int(rest) if rest else 0
            offset_minutes = sign * (hours * 60 + minutes)
            # 实测 Doris 4.1.5：|偏移| >= 24 小时（'+24:00'/'+2400'）或
            # 分钟非法（'+99:99'）的字面量解析失败（比较无命中，不报错），
            # 这里同样按解析失败处理，避免 dt.timezone 抛 ValueError。
            if abs(offset_minutes) >= 24 * 60:
                return None
            text = text[:start]
    zone_match = _DATETIME_ZONE_WORD.search(text)
    if zone_match is not None:
        if offset_minutes is None:
            offset_minutes = 0
        text = text[:zone_match.start()].rstrip()
    compact = _COMPACT_DATETIME_GRAMMAR.fullmatch(text)
    separated = _DATETIME_TEXT_GRAMMAR.fullmatch(text)
    if separated is not None:
        year = int(separated.group(1))
        if year < 100:
            year += 2000 if year <= 69 else 1900
        month = int(separated.group(2))
        day = int(separated.group(3))
        hour = (int(separated.group(4)) if separated.group(4) else 0)
        minute = (int(separated.group(5)) if separated.group(5) else 0)
        second = (int(separated.group(6)) if separated.group(6) else 0)
        fraction = separated.group(7) or ""
    elif compact is not None:
        digits = compact.group(1)
        if len(digits) not in (8, 14):
            return None
        year = int(digits[0:4])
        month = int(digits[4:6])
        day = int(digits[6:8])
        hour = int(digits[8:10]) if len(digits) == 14 else 0
        minute = int(digits[10:12]) if len(digits) == 14 else 0
        second = int(digits[12:14]) if len(digits) == 14 else 0
        fraction = compact.group(2) or ""
    else:
        return None
    carry = 0
    if fraction:
        keep = (fraction + "000000")[:6]
        # 实测（D-a2 R2）：CAST 文本到 DATETIME/DATETIMEV2(p) 时第 7 位起
        # 小数 HALF_UP 进位到微秒（'.9999995' -> +1s、'.123456789' ->
        # '.123457'）；比较路径保持截断（r1 实测）。
        if round_fraction and len(fraction) > 6 and fraction[6] >= "5":
            keep = str(int(keep) + 1)
            if len(keep) > 6:
                keep = "000000"
                carry = 1
        microsecond = int(keep)
    else:
        microsecond = 0
    if hour > 23 or minute > 59 or second > 59:
        return None
    try:
        moment = dt.datetime(year, month, day, hour, minute, second, microsecond)
        if carry:
            moment += dt.timedelta(seconds=1)
    except ValueError:
        return None
    return moment, offset_minutes


def _datetime_moment(value, *, timezone: dt.timezone,
                     round_fraction: bool = False):
    """把 SQL 值解析为会话时区下的 naive datetime。

    带数字时区偏移/零偏移时区词的字符串先按字面偏移转为 UTC，
    再换算到会话时区（timezone 为固定偏移，实测模型可精确表达）；
    其余输入按会话本地时间解释。整数/浮点按紧凑日期解释（实测）。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, dt.datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, dt.date):
        return dt.datetime(value.year, value.month, value.day)
    if isinstance(value, int):
        parsed = _parse_datetime_key_text(str(value))
    elif isinstance(value, float):
        if math.isnan(value) or math.isinf(value) or value < 0:
            return None
        parsed = _parse_datetime_key_text(repr(value))
    else:
        text = _decode_text(value)
        if text is None:
            return None
        parsed = _parse_datetime_key_text(text.strip(),
                                          round_fraction=round_fraction)
    if parsed is None:
        return None
    moment, offset_minutes = parsed
    if offset_minutes is not None:
        aware = moment.replace(
            tzinfo=dt.timezone(dt.timedelta(minutes=offset_minutes)))
        moment = aware.astimezone(timezone).replace(tzinfo=None)
    return moment


def _datetime_key(value, timezone: dt.timezone):
    """DORIS_DT_KEY(v)：DATE/DATETIME 列的归一化微秒整数键。

    - 字符串：宽松日期文法（-/. / 空格分隔符、单位数月日时分秒、T 分隔、
      两位年份、小数秒截断到微秒）。
    - 整数：恰好 8 位按日期、恰好 14 位按日期时间紧凑解析，其余失败（实测）。
    - 浮点：整数部分同紧凑规则，小数部分进微秒（实测 20240101.5 可解析）。
    - DATE 值提升为当天零点（实测 dt >= '2024-01-02 00:00:00' 命中当天）。
    - 带数字时区偏移或 Z/UTC/GMT 时区词的字符串按字面偏移换算到会话
      时区后比较（实测默认 UTC 会话与 Asia/Shanghai 会话两组探针）。
    """
    moment = _datetime_moment(value, timezone=timezone)
    if moment is None:
        return None
    return (moment - _EPOCH) // dt.timedelta(microseconds=1)


def _date_key(value, timezone: dt.timezone):
    """DORIS_DATE_KEY(v)：DATE 列比较键（D-a2 R9(a) 实测）。

    时间恰为零点且带数字时区偏移/时区词后缀的字符串当作纯 DATE：取
    字面量自身日期的零点，忽略后缀（实测 `d = '2026-06-30T00:00:00+01:00'`
    命中 2026-06-30，而换算会话时区模型不命中）；其余与 DORIS_DT_KEY
    一致（非零点带后缀仍换算会话时区，规则 (b) 等价微秒键模型）。
    """
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = _decode_text(value)
    if isinstance(value, str):
        parsed = _parse_datetime_key_text(value.strip())
        if parsed is not None:
            moment, offset_minutes = parsed
            if (offset_minutes is not None and moment.hour == 0
                    and moment.minute == 0 and moment.second == 0
                    and moment.microsecond == 0):
                return (moment - _EPOCH) // dt.timedelta(microseconds=1)
    return _datetime_key(value, timezone=timezone)


def _date_of_text(value):
    """DORIS_DATE_OF_TEXT(v)：文本 AS DATE 取字面量自身日期部分
    （D-a2 R3 实测：忽略时区后缀与时间，不换算会话时区、不进位到次日；
    '2026-06-30T23:59:59.999999+00:00' -> '2026-06-30'）。非文本为 NULL。"""
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = _decode_text(value)
    if not isinstance(value, str):
        return None
    parsed = _parse_datetime_key_text(value.strip())
    if parsed is None:
        return None
    moment, _offset_minutes = parsed
    return moment.strftime("%Y-%m-%d")


def _date_from_value(value):
    """DORIS_TO_DATE_V(v)：AS DATE 的运行时分派（D-a3 X1 实测）。

    文本按字面量自身日期（R3 语义）；8 位整数按紧凑日期；14 位整数按
    紧凑日期时间取日期部分（实测 20240102030405 -> '2024-01-02'）；
    NULL 与其余（浮点 1.5、非 8/14 位整数）为 NULL。"""
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = _decode_text(value)
    if isinstance(value, str):
        return _date_of_text(value)
    if isinstance(value, int) and not isinstance(value, bool):
        if len(str(value)) == 14:
            moment_text = _int_to_datetime_text(value)
            return None if moment_text is None else moment_text[:10]
        return _int_to_date_text(value)
    return None


def _to_char_any(value):
    """DORIS_TO_CHAR_ANY(v)：任意表达式值的 Doris 文本表示
    （D-a3 X2/X3 实测）：文本原样；整数十进制；浮点按 D-a DOUBLE 文本
    规则（整值无 .0，SQRT(4) -> '2'）；NULL 为 NULL。"""
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        return _decode_text(value)
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        # 防御（审查发现 5）：bool 不可达，但 True 会输出 'True'。
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _format_double_text(value)
    return str(value)


def _unix_datetime(value, timezone: dt.timezone) -> dt.datetime | None:
    try:
        seconds = float(value)
        if not math.isfinite(seconds):
            return None
        return dt.datetime.fromtimestamp(seconds, timezone)
    except (OverflowError, OSError, TypeError, ValueError):
        return None


def _mysql_date_format(value: dt.datetime, pattern: str) -> str | None:
    directives = {
        "Y": lambda: f"{value.year:04d}", "y": lambda: f"{value.year % 100:02d}",
        "m": lambda: f"{value.month:02d}", "c": lambda: str(value.month),
        "d": lambda: f"{value.day:02d}", "e": lambda: str(value.day),
        "H": lambda: f"{value.hour:02d}", "k": lambda: str(value.hour),
        "h": lambda: f"{(value.hour - 1) % 12 + 1:02d}",
        "I": lambda: f"{(value.hour - 1) % 12 + 1:02d}",
        "l": lambda: str((value.hour - 1) % 12 + 1),
        "i": lambda: f"{value.minute:02d}", "s": lambda: f"{value.second:02d}",
        "S": lambda: f"{value.second:02d}", "f": lambda: f"{value.microsecond:06d}",
        "p": lambda: "AM" if value.hour < 12 else "PM",
        "T": lambda: f"{value.hour:02d}:{value.minute:02d}:{value.second:02d}",
        "r": lambda: f"{(value.hour - 1) % 12 + 1:02d}:{value.minute:02d}:"
                    f"{value.second:02d} {'AM' if value.hour < 12 else 'PM'}",
        "%": lambda: "%",
    }
    output = []
    index = 0
    while index < len(pattern):
        if pattern[index] != "%":
            output.append(pattern[index])
            index += 1
            continue
        index += 1
        if index == len(pattern) or pattern[index] not in directives:
            return None
        output.append(directives[pattern[index]]())
        index += 1
    return "".join(output)


def _from_unixtime(value, pattern, timezone: dt.timezone):
    if value is None:
        return None
    moment = _unix_datetime(value, timezone)
    if moment is None:
        return None
    if pattern is None:
        return _format_datetime(moment)
    if isinstance(pattern, bytes):
        try:
            pattern = pattern.decode("utf-8")
        except UnicodeDecodeError:
            return None
    return _mysql_date_format(moment, pattern) if isinstance(pattern, str) else None


def _unix_timestamp(args: tuple, timezone: dt.timezone,
                    statement_now: dt.datetime | None) -> int | None:
    if not args:
        moment = (statement_now or _utc_now().astimezone(timezone)).replace(microsecond=0)
        return int(moment.timestamp())
    if len(args) > 1 or args[0] is None:
        return None
    moment = _parse_datetime(args[0], timezone)
    if moment is None:
        return None
    try:
        return int(moment.replace(tzinfo=timezone).timestamp())
    except (OverflowError, OSError, TypeError, ValueError):
        return None


def _year(value, timezone: dt.timezone) -> int | None:
    moment = _parse_datetime(value, timezone)
    return None if moment is None else moment.year


def _least(*args):
    """LEAST(*args)：与 GREATEST 对称的最小值（任一 NULL -> NULL；
    数值按数值比较，混合按文本）。矩阵 g11 实测 LEAST(id, 2) -> 0/1/2。"""
    if not args or any(arg is None for arg in args):
        return None
    try:
        return min(args)
    except TypeError:
        def _as_number(value):
            if isinstance(value, bool):
                return int(value)
            if isinstance(value, (int, float)):
                return value
            return float(value)

        try:
            pairs = [(_as_number(arg), arg) for arg in args]
            if all(math.isfinite(num) for num, _ in pairs):
                return min(pairs, key=lambda item: item[0])[1]
        except (OverflowError, TypeError, ValueError):
            pass
        return min(
            args,
            key=lambda value: (str(value),),
        )


def _greatest(*args):
    if not args or any(arg is None for arg in args):
        return None
    try:
        return max(args)
    except TypeError:
        def _as_number(value):
            if isinstance(value, bool):
                return int(value)
            if isinstance(value, (int, float)):
                return value
            return float(value)

        try:
            pairs = [(_as_number(arg), arg) for arg in args]
            if all(math.isfinite(num) for num, _ in pairs):
                return max(pairs, key=lambda item: item[0])[1]
        except (OverflowError, TypeError, ValueError):
            pass
        return max(
            args,
            key=lambda item: (item.decode("utf-8", "replace")
                              if isinstance(item, (bytes, bytearray, memoryview))
                              else str(item)))


def _timestamp_unit(unit) -> str | None:
    if not isinstance(unit, str):
        return None
    normalized = unit.strip().upper().removesuffix("S")
    return normalized if normalized in {
        "QUARTER", "MONTH", "WEEK", "DAY", "HOUR", "MINUTE", "SECOND"} else None


def _month_shift(value: dt.datetime, amount: int) -> dt.datetime | None:
    month_index = value.year * 12 + value.month - 1 + amount
    year, month_zero = divmod(month_index, 12)
    if not 1 <= year <= 9999:
        return None
    month = month_zero + 1
    return value.replace(year=year, month=month,
                         day=min(value.day, calendar.monthrange(year, month)[1]))


def _timestamp_add(unit, amount, value, timezone: dt.timezone):
    normalized = _timestamp_unit(unit)
    moment = _parse_datetime(value, timezone)
    if normalized is None or moment is None or amount is None:
        return None
    try:
        number = int(amount)
        if isinstance(amount, float) and not amount.is_integer():
            return None
        if normalized == "QUARTER":
            result = _month_shift(moment, number * 3)
        elif normalized == "MONTH":
            result = _month_shift(moment, number)
        else:
            delta = {
                "WEEK": dt.timedelta(weeks=number), "DAY": dt.timedelta(days=number),
                "HOUR": dt.timedelta(hours=number), "MINUTE": dt.timedelta(minutes=number),
                "SECOND": dt.timedelta(seconds=number),
            }[normalized]
            result = moment + delta
        return _format_datetime(result) if result is not None else None
    except (OverflowError, TypeError, ValueError):
        return None


def _timestamp_diff(unit, start, end, timezone: dt.timezone):
    normalized = _timestamp_unit(unit)
    first, last = _parse_datetime(start, timezone), _parse_datetime(end, timezone)
    if normalized is None or first is None or last is None:
        return None
    delta = last - first
    if normalized in {"MONTH", "QUARTER"}:
        months = (last.year - first.year) * 12 + last.month - first.month
        endpoints = (last.day, last.time()), (first.day, first.time())
        if delta >= dt.timedelta(0) and endpoints[0] < endpoints[1]:
            months -= 1
        elif delta < dt.timedelta(0) and endpoints[0] > endpoints[1]:
            months += 1
        divisor = 3 if normalized == "QUARTER" else 1
        return months // divisor if months >= 0 else -((-months) // divisor)
    microseconds = ((delta.days * 86_400 + delta.seconds) * 1_000_000
                    + delta.microseconds)
    unit_microseconds = {
        "WEEK": 604_800_000_000, "DAY": 86_400_000_000,
        "HOUR": 3_600_000_000, "MINUTE": 60_000_000, "SECOND": 1_000_000,
    }[normalized]
    return (microseconds // unit_microseconds if microseconds >= 0
            else -((-microseconds) // unit_microseconds))


def _date_trunc(value, unit, timezone: dt.timezone):
    normalized = _timestamp_unit(unit)
    moment = _parse_datetime(value, timezone)
    if normalized is None or moment is None:
        return None
    # D-b4 实测（19030）：DATE 输入（无时间成分）截断后仍为 DATE 文本
    # （DATE_TRUNC('month', d) -> '2024-01-01'，不是 '… 00:00:00'）。
    date_only = False
    if isinstance(value, str):
        stripped = value.strip()
        date_only = bool(stripped) and " " not in stripped \
            and "T" not in stripped
    elif isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        date_only = True
    if normalized == "QUARTER":
        moment = moment.replace(month=((moment.month - 1) // 3) * 3 + 1,
                                day=1, hour=0, minute=0, second=0, microsecond=0)
    elif normalized == "MONTH":
        moment = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    elif normalized == "WEEK":
        moment = moment - dt.timedelta(days=moment.weekday())
        moment = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    elif normalized == "DAY":
        moment = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    elif normalized == "HOUR":
        moment = moment.replace(minute=0, second=0, microsecond=0)
    elif normalized == "MINUTE":
        moment = moment.replace(second=0, microsecond=0)
    else:
        moment = moment.replace(microsecond=0)
    if date_only and normalized in {"YEAR", "QUARTER", "MONTH", "WEEK",
                                    "DAY"}:
        return moment.strftime("%Y-%m-%d")
    return _format_datetime(moment)


def _system_column(name: str, type_name: str) -> ColumnMetadata:
    return {"name": name, "type": type_name, "nullable": True, "default": None}


def _column_type_metrics(type_name: str) -> tuple[int | None, int | None, int | None]:
    """Return (character_maximum_length, numeric_precision, numeric_scale)."""
    normalized = type_name.strip().upper()
    char_match = re.fullmatch(r"(?:VAR)?CHAR\s*\(\s*(\d+)\s*\)", normalized)
    if char_match:
        return int(char_match.group(1)), None, None
    decimal_match = re.fullmatch(
        r"(?:DECIMAL(?:V[23]?|32|64|128|256)?|NUMERIC)"
        r"\s*\(\s*(\d+)(?:\s*,\s*(\d+))?\s*\)",
        normalized,
    )
    if decimal_match:
        return None, int(decimal_match.group(1)), int(decimal_match.group(2) or 0)
    return None, None, None


_SYSTEM_TABLES: dict[str, TableMetadata] = {
    "tables": {
        "name": "TABLES",
        "physical": "_doris_info_tables",
        "columns": [
            _system_column("TABLE_SCHEMA", "VARCHAR(128)"),
            _system_column("TABLE_NAME", "VARCHAR(128)"),
            _system_column("TABLE_TYPE", "VARCHAR(32)"),
            _system_column("ENGINE", "VARCHAR(32)"),
            _system_column("TABLE_ROWS", "BIGINT"),
            _system_column("TABLE_COMMENT", "VARCHAR(1024)"),
            _system_column("TABLE_OWNER", "VARCHAR(128)"),
        ],
        "key_columns": [],
        "create_sql": "",
    },
    "columns": {
        "name": "COLUMNS",
        "physical": "_doris_info_columns",
        "columns": [
            _system_column("TABLE_SCHEMA", "VARCHAR(128)"),
            _system_column("TABLE_NAME", "VARCHAR(128)"),
            _system_column("COLUMN_NAME", "VARCHAR(128)"),
            _system_column("ORDINAL_POSITION", "INT"),
            _system_column("COLUMN_DEFAULT", "VARCHAR(1024)"),
            _system_column("IS_NULLABLE", "VARCHAR(3)"),
            _system_column("DATA_TYPE", "VARCHAR(32)"),
            _system_column("COLUMN_TYPE", "VARCHAR(256)"),
            _system_column("COLUMN_COMMENT", "VARCHAR(1024)"),
            _system_column("EXTRA", "VARCHAR(256)"),
            _system_column("CHARACTER_MAXIMUM_LENGTH", "BIGINT"),
            _system_column("NUMERIC_PRECISION", "BIGINT"),
            _system_column("NUMERIC_SCALE", "BIGINT"),
        ],
        "key_columns": [],
        "create_sql": "",
    },
    "schemata": {
        "name": "SCHEMATA",
        "physical": "_doris_info_schemata",
        "columns": [_system_column(name, kind) for name, kind in (
            ("CATALOG_NAME", "VARCHAR(64)"), ("SCHEMA_NAME", "VARCHAR(128)"),
            ("DEFAULT_CHARACTER_SET_NAME", "VARCHAR(32)"),
            ("DEFAULT_COLLATION_NAME", "VARCHAR(32)"), ("SQL_PATH", "VARCHAR(1024)"))],
        "key_columns": [], "create_sql": "",
    },
    "statistics": {
        "name": "STATISTICS",
        "physical": "_doris_info_statistics",
        "columns": [_system_column(name, kind) for name, kind in (
            ("TABLE_SCHEMA", "VARCHAR(128)"), ("TABLE_NAME", "VARCHAR(128)"),
            ("NON_UNIQUE", "INT"), ("INDEX_SCHEMA", "VARCHAR(128)"),
            ("INDEX_NAME", "VARCHAR(128)"), ("SEQ_IN_INDEX", "INT"),
            ("COLUMN_NAME", "VARCHAR(128)"), ("COLLATION", "VARCHAR(1)"),
            ("CARDINALITY", "BIGINT"), ("SUB_PART", "BIGINT"),
            ("PACKED", "VARCHAR(10)"), ("NULLABLE", "VARCHAR(3)"),
            ("INDEX_TYPE", "VARCHAR(16)"), ("COMMENT", "VARCHAR(16)"),
            ("INDEX_COMMENT", "VARCHAR(1024)"), ("IS_VISIBLE", "VARCHAR(3)"),
            ("EXPRESSION", "VARCHAR(1024)"))],
        "key_columns": [], "create_sql": "",
    },
    "table_constraints": {
        "name": "TABLE_CONSTRAINTS",
        "physical": "_doris_info_table_constraints",
        "columns": [_system_column(name, kind) for name, kind in (
            ("CONSTRAINT_CATALOG", "VARCHAR(64)"), ("CONSTRAINT_SCHEMA", "VARCHAR(128)"),
            ("CONSTRAINT_NAME", "VARCHAR(128)"), ("TABLE_SCHEMA", "VARCHAR(128)"),
            ("TABLE_NAME", "VARCHAR(128)"), ("CONSTRAINT_TYPE", "VARCHAR(32)"))],
        "key_columns": [], "create_sql": "",
    },
    "key_column_usage": {
        "name": "KEY_COLUMN_USAGE",
        "physical": "_doris_info_key_column_usage",
        "columns": [_system_column(name, kind) for name, kind in (
            ("CONSTRAINT_CATALOG", "VARCHAR(64)"), ("CONSTRAINT_SCHEMA", "VARCHAR(128)"),
            ("CONSTRAINT_NAME", "VARCHAR(128)"), ("TABLE_CATALOG", "VARCHAR(64)"),
            ("TABLE_SCHEMA", "VARCHAR(128)"), ("TABLE_NAME", "VARCHAR(128)"),
            ("COLUMN_NAME", "VARCHAR(128)"), ("ORDINAL_POSITION", "INT"),
            ("POSITION_IN_UNIQUE_CONSTRAINT", "INT"),
            ("REFERENCED_TABLE_SCHEMA", "VARCHAR(128)"),
            ("REFERENCED_TABLE_NAME", "VARCHAR(128)"),
            ("REFERENCED_COLUMN_NAME", "VARCHAR(128)"))],
        "key_columns": [], "create_sql": "",
    },
    "views": {
        "name": "VIEWS",
        "physical": "_doris_info_views",
        "columns": [_system_column(name, kind) for name, kind in (
            ("TABLE_CATALOG", "VARCHAR(64)"), ("TABLE_SCHEMA", "VARCHAR(128)"),
            ("TABLE_NAME", "VARCHAR(128)"), ("VIEW_DEFINITION", "VARCHAR(65535)"),
            ("CHECK_OPTION", "VARCHAR(8)"), ("IS_UPDATABLE", "VARCHAR(3)"),
            ("DEFINER", "VARCHAR(288)"), ("SECURITY_TYPE", "VARCHAR(7)"),
            ("CHARACTER_SET_CLIENT", "VARCHAR(32)"),
            ("COLLATION_CONNECTION", "VARCHAR(32)"))],
        "key_columns": [], "create_sql": "",
    },
    "routines": {
        "name": "ROUTINES",
        "physical": "_doris_info_routines",
        "columns": [_system_column(name, kind) for name, kind in (
            ("ROUTINE_CATALOG", "VARCHAR(64)"), ("ROUTINE_SCHEMA", "VARCHAR(128)"),
            ("ROUTINE_NAME", "VARCHAR(128)"), ("ROUTINE_TYPE", "VARCHAR(16)"),
            ("DATA_TYPE", "VARCHAR(32)"),
            ("CHARACTER_MAXIMUM_LENGTH", "BIGINT"),
            ("NUMERIC_PRECISION", "BIGINT"), ("NUMERIC_SCALE", "BIGINT"),
            ("IS_DETERMINISTIC", "VARCHAR(3)"),
            ("SQL_DATA_ACCESS", "VARCHAR(16)"),
            ("ROUTINE_DEFINITION", "VARCHAR(65535)"),
            ("SECURITY_TYPE", "VARCHAR(7)"), ("CREATED", "DATETIME"),
            ("LAST_ALTERED", "DATETIME"), ("SQL_MODE", "VARCHAR(1024)"),
            ("ROUTINE_COMMENT", "VARCHAR(1024)"), ("DEFINER", "VARCHAR(288)"))],
        "key_columns": [], "create_sql": "",
    },
}

_SCHEMA_CATALOG = "def"


class DorisSession:
    """One MySQL-protocol connection backed by a SQLite connection."""

    def __init__(self, conn: sqlite3.Connection, *,
                 timezone_offset: str = DEFAULT_TIMEZONE_OFFSET,
                 local_backend: tuple[str, int] = ("127.0.0.1", 9050),
                 mysql_max_allowed_packet: int = 16 * 1024 * 1024 - 1024,
                 mysql_wait_timeout: int = 8 * 60 * 60,
                 allowed_pg_hosts: frozenset[str] | None = None,
                 catalog_secrets: ExternalCatalogSecrets | None = None,
                 max_result_columns: int = MAX_RESULT_COLUMNS,
                 max_sql_tokens: int = MAX_SQL_TOKENS,
                 max_sql_nesting: int = MAX_SQL_NESTING,
                 writer_semaphore: threading.BoundedSemaphore | None = None,
                 writer_wait_timeout: float = 5.0) -> None:
        if mysql_max_allowed_packet < 1 or mysql_wait_timeout < 1:
            raise ValueError("MySQL compatibility limits must be positive")
        self.conn = conn
        # Doris 的 LIKE 区分大小写（实测 4.1.5：'abc' LIKE 'A%' 为假），
        # 而 SQLite 默认对 ASCII 字母不区分大小写；该 PRAGMA 只作用于本
        # DorisSession 独占的 SQLite 连接，不影响其它中间件。
        conn.execute("PRAGMA case_sensitive_like = ON")
        self.timezone_offset = timezone_offset
        self.local_backend = local_backend
        self.mysql_max_allowed_packet = mysql_max_allowed_packet
        self.mysql_wait_timeout = mysql_wait_timeout
        self.max_result_columns = int(max_result_columns)
        self.max_sql_tokens = int(max_sql_tokens)
        self.max_sql_nesting = int(max_sql_nesting)
        self._writer_semaphore = writer_semaphore
        self._writer_wait_timeout = float(writer_wait_timeout)
        self.allowed_pg_hosts = (
            normalize_allowed_pg_hosts(None)
            if allowed_pg_hosts is None
            else allowed_pg_hosts
        )
        self.catalog_secrets = (
            ExternalCatalogSecrets() if catalog_secrets is None else catalog_secrets
        )
        self._live_pg_cache: dict[tuple[str, str, str], dict] = {}
        self._timezone = _parse_timezone_offset(timezone_offset)
        self._statement_now: dt.datetime | None = None
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_SQLITE_VALUE_BYTES)
        self.catalog = Catalog(conn)
        self.database: str | None = None
        self.autocommit = True
        self.last_insert_id = 0
        self._registered_functions: set[str] = set()
        self._register_function("DATABASE", 0, lambda: self.database)
        self._register_function("LAST_INSERT_ID", 0, lambda: self.last_insert_id)
        self._register_function("VERSION", 0, lambda: "DorisCompat v1 (CartridgeDB)")
        self._register_function("LENGTH", 1, doris_length)
        self._register_function("LEFT", 2, left)
        self._register_function("RIGHT", 2, right)
        self._register_function("MURMUR_HASH3_64", -1, murmur_hash3_64)
        self._register_function("BITMAP_CONTAINS", 2, bitmap_contains)
        self._register_function("DORIS_BITMAP_VALID", 1, bitmap_valid,
                                deterministic=True)
        self._register_aggregate("BITMAP_AGG", 1, BitmapAggregate)
        self._register_function("NOW", 0, self._current_timestamp)
        self._register_function("CURRENT_TIMESTAMP", 0, self._current_timestamp)
        self._register_function("DORIS_CURRENT_TIMESTAMP", 0, self._current_timestamp)
        self.current_user = "'root'@'%'"
        self._register_function(
            "DORIS_CURRENT_DATE", 0, self._current_date_text)
        self._register_function(
            "DORIS_CURRENT_TIME", 0, self._current_time_text)
        self._register_function(
            "DORIS_CURRENT_USER", 0, self._current_user_text)
        self._register_function(
            "DORIS_CAST_INT", 3,
            _cast_to_int, deterministic=True)
        self._register_function(
            "DORIS_CAST_LARGEINT", 1,
            _cast_to_largeint, deterministic=True)
        self._register_function(
            "DORIS_CAST_DECIMAL", 3,
            _cast_to_decimal, deterministic=True)
        self._register_function(
            "DORIS_CAST_BOOL", 1,
            _cast_to_bool, deterministic=True)
        self._register_function(
            "DORIS_DATE_TO_NUMBER", 1,
            lambda value: _date_to_number(value, self._timezone),
            deterministic=True)
        self._register_function(
            "DORIS_DATETIME_TO_NUMBER", 1,
            lambda value: _datetime_to_number(value, self._timezone),
            deterministic=True)
        self._register_function(
            "DORIS_FORMAT_DATE", 1,
            lambda value: _format_date_text(value, self._timezone),
            deterministic=True)
        self._register_function(
            "DORIS_FORMAT_DATETIME", 2,
            lambda value, scale: _format_datetime_text(value, scale, self._timezone),
            deterministic=True)
        self._register_function(
            "DORIS_INT_TO_DATE", 1,
            _int_to_date_text, deterministic=True)
        self._register_function(
            "DORIS_INT_TO_DATETIME", 1,
            _int_to_datetime_text, deterministic=True)
        self._register_function(
            "DORIS_TO_CHAR_DOUBLE", 1,
            _format_double_text, deterministic=True)
        self._register_function(
            "DORIS_TO_CHAR_FLOAT", 1,
            _format_float32_text, deterministic=True)
        self._register_function(
            "DORIS_TO_DATE", 1,
            lambda value: _format_date_text(value, self._timezone),
            deterministic=True)
        self._register_function(
            "DORIS_TO_DATETIME", 2,
            lambda value, scale: _format_datetime_text(value, scale, self._timezone),
            deterministic=True)
        self._register_function(
            "FROM_UNIXTIME", -1,
            lambda *args: _from_unixtime(
                args[0] if args else None,
                args[1] if len(args) > 1 else None, self._timezone)
            if len(args) <= 2 else None)
        self._register_function(
            "UNIX_TIMESTAMP", -1,
            lambda *args: _unix_timestamp(
                args, self._timezone, self._statement_now))
        self._register_function(
            "YEAR", 1,
            lambda value: _year(value, self._timezone))
        self._register_function("GREATEST", -1, _greatest)
        self._register_function("LEAST", -1, _least)
        self._register_function(
            "TIMESTAMPDIFF", 3,
            lambda unit, start, end: _timestamp_diff(
                unit, start, end, self._timezone))
        self._register_function(
            "TIMESTAMPADD", 3,
            lambda unit, amount, value: _timestamp_add(
                unit, amount, value, self._timezone))
        _UNIT_WORDS = {"YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "HOUR",
                       "MINUTE", "SECOND"}

        def _date_trunc_any_order(first, second):
            # 两种实参序并存（实测：DATE_TRUNC('month', d) 与
            # DATE_TRUNC('2024-05-19 12:34:56', 'quarter') 均可）。
            def _is_unit(v):
                if isinstance(v, (bytes, bytearray)):
                    return False
                text = str(v).strip().strip("'\"").lower()
                return text in {u.lower() for u in _UNIT_WORDS}

            if _is_unit(first) and not _is_unit(second):
                unit, value = first, second
            elif _is_unit(second) and not _is_unit(first):
                unit, value = second, first
            else:
                unit, value = first, second
            return _date_trunc(value, unit, self._timezone)

        self._register_function("DATE_TRUNC", 2, _date_trunc_any_order)
        self._register_function("ARRAY_CONTAINS", 2, _array_contains)
        self._register_function("ARRAY_LENGTH", 1, _array_length)
        self._register_function("SIZE", 1, _size)
        self._register_function("JSON_EXTRACT", 2, _json_extract)
        self._register_function("GET_JSON_INT", 2, _get_json_int)
        self._register_function("GET_JSON_STRING", 2, _get_json_string)
        self._register_aggregate("DORIS_DECIMAL_SUM", 1, _DecimalSum)
        self._register_aggregate("DORIS_DECIMAL_AVG", 1, _DecimalAverage)
        conn.create_collation("DORIS_DECIMAL", _decimal_compare)
        conn.create_collation("DORIS_LARGEINT", _largeint_compare)
        self._register_function("DORIS_LARGEINT_VALID", 1, _largeint_valid,
                             deterministic=True)
        # 跨类型比较谓词的隐式转换函数（语义实测自 Doris 4.1.5）。
        self._register_function("DORIS_NUM_CMP", 2, _num_compare,
                                deterministic=True)
        self._register_function("DORIS_LI_CMP", 2, _li_compare,
                                deterministic=True)
        self._register_function("DORIS_TO_DOUBLE", 1, _coerce_double,
                                deterministic=True)
        self._register_function("DORIS_TO_FLOAT", 1, _coerce_float,
                                deterministic=True)
        self._register_function("DORIS_TO_DOUBLE_CAST", 1, _coerce_double_cast,
                                deterministic=True)
        self._register_function("DORIS_TO_FLOAT_CAST", 1, _coerce_float_cast,
                                deterministic=True)
        # D-b：算术与数值函数运行时实现（/ DIV % MOD ROUND FLOOR CEIL
        # TRUNCATE ABS SIGN SQRT POW ||）。
        self._register_function("DORIS_DIVIDE", 2, _doris_divide,
                                deterministic=True)
        self._register_function("DORIS_DIV", 2, _doris_div,
                                deterministic=True)
        self._register_function("DORIS_MOD", 2, _doris_mod,
                                deterministic=True)
        self._register_function("MOD", 2, _doris_mod, deterministic=True)
        self._register_function("DORIS_ABS", 1, _doris_abs,
                                deterministic=True)
        self._register_function("DORIS_DEC_ABS", 1, _doris_dec_abs,
                                deterministic=True)
        self._register_function("DORIS_SIGN", 1, _doris_sign,
                                deterministic=True)
        self._register_function("DORIS_SQRT", 1, _doris_sqrt,
                                deterministic=True)
        self._register_function("DORIS_POW", 2, _doris_pow,
                                deterministic=True)
        self._register_function("DORIS_ROUND", -1, _doris_round,
                                deterministic=True)
        self._register_function("DORIS_FLOOR", 1, _doris_floor,
                                deterministic=True)
        self._register_function("DORIS_CEIL", 1, _doris_ceil,
                                deterministic=True)
        self._register_function("DORIS_CEILING", 1, _doris_ceil,
                                deterministic=True)
        self._register_function("DORIS_TRUNCATE", -1, _doris_truncate,
                                deterministic=True)
        self._register_function("DORIS_ABS_LI", 1, _doris_abs_li,
                                deterministic=True)
        self._register_function("DORIS_FLOOR_LI", 1, _doris_floor_li,
                                deterministic=True)
        self._register_function("DORIS_CEIL_LI", 1, _doris_ceil_li,
                                deterministic=True)
        self._register_function("DORIS_CEILING_LI", 1, _doris_ceil_li,
                                deterministic=True)
        self._register_function("DORIS_ROUND_LI", -1, _doris_round_li,
                                deterministic=True)
        self._register_function("DORIS_TRUNCATE_LI", -1, _doris_truncate_li,
                                deterministic=True)
        self._register_function("DORIS_BOOL_OR", -1, _doris_bool_or,
                                deterministic=True)
        # D-b2：LARGEINT 列与整数的 + - * % DIV 是精确 int128 语义
        # （19030 实测：li + 1 -> 9007199254740994、30 位 DIV 2 原样）；
        # `/` 走 DOUBLE（DORIS_DIVIDE，不改写）。
        self._register_function("DORIS_LI_ADD", 2,
                                lambda a, b: _doris_li_arith(a, b,
                                                             lambda x, y: x + y),
                                deterministic=True)
        self._register_function("DORIS_LI_SUB", 2,
                                lambda a, b: _doris_li_arith(a, b,
                                                             lambda x, y: x - y),
                                deterministic=True)
        self._register_function("DORIS_LI_MUL", 2,
                                lambda a, b: _doris_li_arith(a, b,
                                                             lambda x, y: x * y),
                                deterministic=True)
        self._register_function("DORIS_LI_MOD", 2, _li_mod_flexible,
                                deterministic=True)
        self._register_function("DORIS_LI_DIV", 2, _li_div_flexible,
                                deterministic=True)
        # D-b H/Z4：BIGINT 算术 64 位回绕（SQLite 溢出转 REAL，实测回绕）。
        # NULL 传播；浮点/不可解析实参（晚绑定参数）不抛异常。
        def _int_wrap(a, b, op):
            if a is None or b is None:
                return None
            # D-b4 g5/g10：SQLite 将 int64 边界字面量解析为 float
            #（-2^63 与 2^63 字面量）；整值 float 在 int64 范围内按精确
            # 整数参与 64 位回绕（-9223372036854775808 - 1 -> 9223372036854775807）。
            if isinstance(a, float) and not isinstance(a, bool) \
                    and math.isfinite(a) and a == int(a) \
                    and -(1 << 63) <= a < (1 << 63):
                a = int(a)
            if isinstance(b, float) and not isinstance(b, bool) \
                    and math.isfinite(b) and b == int(b) \
                    and -(1 << 63) <= b < (1 << 63):
                b = int(b)
            if isinstance(a, float) or isinstance(b, float):
                return op(a, b)
            try:
                a_i, b_i = int(a), int(b)
            except (TypeError, ValueError):
                return None
            return (op(a_i, b_i) + (1 << 63)) % (1 << 64) - (1 << 63)

        def _doris_int_add(a, b):
            return _int_wrap(a, b, lambda x, y: x + y)

        def _doris_int_sub(a, b):
            return _int_wrap(a, b, lambda x, y: x - y)

        def _doris_int_mul(a, b):
            return _int_wrap(a, b, lambda x, y: x * y)

        self._register_function("DORIS_INT_ADD", 2, _doris_int_add,
                                deterministic=True)
        self._register_function("DORIS_INT_SUB", 2, _doris_int_sub,
                                deterministic=True)
        self._register_function("DORIS_INT_MUL", 2, _doris_int_mul,
                                deterministic=True)

        # D-b5 P1-A：± / * 子树的后序（RPN）求值载体——整棵子树只占一层
        # 括号（32 层用户括号 / 300 运算符扁平链的改写产物深度预算，g14
        # 实测）。数值参数入栈；文本参数为 '+','-','*' 操作码时出栈应用，
        # 否则按 _coerce_double 解析为数值入栈（'NaN'/'Infinity' 载体、
        # 'abc' 文本列 NULL 传播）；双 int 操作数按 64 位回绕（与逐对
        # DORIS_INT_ADD 同构），任一浮点按 _doris_dbl_binary（NaN/±inf
        # 文本再规范化）——与逐对路径语义一致。
        def _doris_dbl_rpn(*args):
            stack = []
            for arg in args:
                if arg is None:
                    return None
                if isinstance(arg, str) and arg in {"+", "-", "*"}:
                    if len(stack) < 2:
                        return None
                    right = stack.pop()
                    left = stack.pop()
                    if isinstance(left, int) and not isinstance(left, bool) \
                            and isinstance(right, int) \
                            and not isinstance(right, bool):
                        stack.append(_int_wrap(left, right,
                                               {"+": lambda x, y: x + y,
                                                "-": lambda x, y: x - y,
                                                "*": lambda x, y: x * y}[arg]))
                    else:
                        stack.append(_doris_dbl_binary(left, right,
                                                       {"+": lambda x, y: x + y,
                                                        "-": lambda x, y: x - y,
                                                        "*": lambda x, y: x * y}[arg]))
                elif isinstance(arg, str):
                    coerced = _coerce_double(arg)
                    if coerced is None:
                        return None
                    stack.append(coerced)
                else:
                    stack.append(arg)
            return stack[-1] if len(stack) == 1 else None

        self._register_function("DORIS_DBL_RPN", -1, _doris_dbl_rpn,
                                deterministic=True)

        # D-b5 P1-A：RPN 分段的外层组合（段间 ±）。双 int 操作数走
        # 64 位回绕、其余走 _doris_dbl_binary（与逐对语义一致）。
        def _doris_dbl_addn(*args):
            total = None
            for arg in args:
                if arg is None:
                    return None
                if total is None:
                    total = arg
                    continue
                if isinstance(total, int) and not isinstance(total, bool) \
                        and isinstance(arg, int) \
                        and not isinstance(arg, bool):
                    total = _int_wrap(total, arg, lambda x, y: x + y)
                else:
                    total = _doris_dbl_binary(total, arg,
                                              lambda x, y: x + y)
            return total

        self._register_function("DORIS_DBL_ADDN", -1, _doris_dbl_addn,
                                deterministic=True)

        def _doris_dbl_muln(*args):
            total = None
            for arg in args:
                if arg is None:
                    return None
                if total is None:
                    total = arg
                    continue
                if isinstance(total, int) and not isinstance(total, bool) \
                        and isinstance(arg, int) \
                        and not isinstance(arg, bool):
                    total = _int_wrap(total, arg, lambda x, y: x * y)
                else:
                    total = _doris_dbl_binary(total, arg,
                                              lambda x, y: x * y)
            return total

        self._register_function("DORIS_DBL_MULN", -1, _doris_dbl_muln,
                                deterministic=True)

        def _doris_int_muln(*args):
            total = None
            for arg in args:
                if arg is None:
                    return None
                if total is None:
                    total = arg
                    continue
                if isinstance(total, int) and not isinstance(total, bool) \
                        and isinstance(arg, int) \
                        and not isinstance(arg, bool):
                    total = _int_wrap(total, arg, lambda x, y: x * y)
                else:
                    total = _doris_dbl_binary(total, arg,
                                              lambda x, y: x * y)
            return total

        self._register_function("DORIS_INT_MULN", -1, _doris_int_muln,
                                deterministic=True)

        # D-b5 P1-A：全整 ± / * 子树的 RPN 载体（声明 BIGINT 精确文本；
        # 文本参数仅为 + - * 操作码）。
        def _doris_int_rpn(*args):
            stack = []
            ops = {"+": lambda x, y: x + y,
                   "-": lambda x, y: x - y,
                   "*": lambda x, y: x * y}
            for arg in args:
                if arg is None:
                    return None
                if isinstance(arg, str):
                    fn = ops.get(arg)
                    if fn is None or len(stack) < 2:
                        return None
                    right = stack.pop()
                    left = stack.pop()
                    stack.append(_int_wrap(left, right, fn))
                else:
                    stack.append(arg)
            return stack[-1] if len(stack) == 1 else None

        self._register_function("DORIS_INT_RPN", -1, _doris_int_rpn,
                                deterministic=True)

        # D-b5 P1-A：RPN 分段的外层 ± 组合（双 int 走 64 位回绕）。
        def _doris_int_addn(*args):
            total = None
            for arg in args:
                if arg is None:
                    return None
                if total is None:
                    total = arg
                    continue
                if isinstance(total, int) and not isinstance(total, bool) \
                        and isinstance(arg, int) \
                        and not isinstance(arg, bool):
                    total = _int_wrap(total, arg, lambda x, y: x + y)
                else:
                    total = _doris_dbl_binary(total, arg,
                                              lambda x, y: x + y)
            return total

        self._register_function("DORIS_INT_ADDN", -1, _doris_int_addn,
                                deterministic=True)

        # D-b3 Y1：字符串参数算术的运行时折叠（19030 服务端 prepared 实测：
        # `? + 1` 绑 '1' -> 2（整数字面量形式）、'01' -> 0、'9007199254740993'
        # -> 精确；'1e2' -> 101.0、'1e400' -> inf（DOUBLE）；'١' -> NULL）。
        # flag 非零返回整数，否则返回浮点；无法解析/Unicode 数字 -> NULL
        # （改写期已对无法解析报 1105，此处仅兜底）。
        def _doris_fold_param(value, integer):
            if value is None:
                return None
            text = _decode_text(value)
            if text is None:
                return None
            if any((not ch.isascii()) and ch.isdigit() for ch in text):
                return None
            try:
                if _INTEGER_TEXT_GRAMMAR.fullmatch(text):
                    number = int(text)
                    return number if integer else float(number)
                return float(text)
            except (ValueError, OverflowError):
                return None

        self._register_function(
            "DORIS_FOLD_PARAM", 2,
            lambda value, integer: _doris_fold_param(value, integer),
            deterministic=True)
        self._register_function(
            "DORIS_FOLD_PARAM_D", 2,
            lambda value, integer: _doris_fold_param(value, 0),
            deterministic=True)

        # D-b4：IF()（g9 实测注册；HEAD 即缺失）。
        self._register_function("IF", -1, lambda *args: _doris_if(args),
                                deterministic=True)
        # D-b5 四：搜索式 CASE WHEN 文本条件的真值载体（与 IF 同一真值表；
        # SQLite 原生真值把 '01' 判真、'TRUE' 判假，与真实 Doris 相反）。
        self._register_function("DORIS_CASE_PRED", 1, _doris_predicate,
                                deterministic=True)
        # D-b4：文本列/DOUBLE 载体的 + - *（NaN/Infinity 按 IEEE 传播）。
        self._register_function("DORIS_DBL_ADD", 2,
                                lambda a, b: _doris_dbl_binary(a, b,
                                                               lambda x, y:
                                                               x + y),
                                deterministic=True)
        self._register_function("DORIS_DBL_SUB", 2,
                                lambda a, b: _doris_dbl_binary(a, b,
                                                               lambda x, y:
                                                               x - y),
                                deterministic=True)
        self._register_function("DORIS_DBL_MUL", 2,
                                lambda a, b: _doris_dbl_binary(a, b,
                                                               lambda x, y:
                                                               x * y),
                                deterministic=True)
        # D-b4：DECIMAL 类型函数结果的精确除法文本（scale = s1+s2+4）。
        self._register_function("DORIS_DEC_DIVIDE", 4, _doris_dec_divide,
                                deterministic=True)
        # D-b4 P1-5：DOUBLE/文本载体的 %（fmod 语义，结果浮点载体）。
        self._register_function("DORIS_DBL_MOD", 2, _doris_dbl_mod,
                                deterministic=True)
        # D-b4 g10：COALESCE(字符串参数, 整数) 的重规划语义。
        self._register_function("DORIS_COALESCE_INT_PARAM", -1,
                                _doris_coalesce_int_param,
                                deterministic=True)
        # D-b4 g11：CONCAT/CONCAT_WS 的浮点实参按 DOUBLE 文本拼接由改写层
        # 完成（表达式实参包 DORIS_TO_CHAR_DOUBLE：CONCAT('v', ABS(id) / 2)
        # -> 'v1'）；DECIMAL 字面量实参保持 SQLite str 文本（r2 回归实测
        # CONCAT(1.0, '') -> '1.0'），此处不再改写 float。
        def _concat_text(value):
            if isinstance(value, bytes):
                return _decode_text(value) or ""
            return "" if value is None else str(value)

        self._register_function(
            "CONCAT", -1,
            lambda *args: "".join(_concat_text(arg) for arg in args),
            deterministic=True)
        self._register_function(
            "CONCAT_WS", -1,
            lambda sep, *args: (None if sep is None else
                                _concat_text(sep).join(
                                    _concat_text(arg) for arg in args
                                    if arg is not None)),
            deterministic=True)
        # D-b4：MySQL 语义的自然对数/指数（LOG = LN，实测 LOG(d)=16.82…）。
        self._register_function("DORIS_LN", 1, _doris_ln, deterministic=True)
        self._register_function("DORIS_LOG", 1, _doris_log,
                                deterministic=True)
        self._register_function("DORIS_EXP", 1, _doris_exp,
                                deterministic=True)
        # P3：双曲函数走 DOUBLE 文本规则（真实 0/1/0）。
        self._register_function("DORIS_SINH", 1, lambda v: _doris_math1(
            v, math.sinh), deterministic=True)
        self._register_function("DORIS_COSH", 1, lambda v: _doris_math1(
            v, math.cosh), deterministic=True)
        self._register_function("DORIS_TANH", 1, lambda v: _doris_math1(
            v, math.tanh), deterministic=True)
        self._register_function("SINH", 1, lambda v: _doris_math1(
            v, math.sinh), deterministic=True)
        self._register_function("COSH", 1, lambda v: _doris_math1(
            v, math.cosh), deterministic=True)
        self._register_function("TANH", 1, lambda v: _doris_math1(
            v, math.tanh), deterministic=True)

        # D-b3 Y2：数值表达式 × 字符串参数排序比较的 NaN 守卫（实测
        # `vc + 0 > ?` 绑 '0.5' 命中 'nan' 行——Doris 中 NaN 视为最大；
        # SQLite 会把 float NaN 载体替换为 NULL，故对原始文本判 NaN）。
        def _doris_text_is_nan(value):
            if value is None:
                return None
            number = _coerce_double(value)
            if number is None:
                return 0
            return 1 if isinstance(number, float) and math.isnan(number) else 0

        self._register_function("DORIS_TEXT_IS_NAN", 1, _doris_text_is_nan,
                                deterministic=True)
        self._register_function(
            "DATE_ADD", -1,
            lambda *args: self._date_add_family(args, unit="DAY", negative=False),
            deterministic=False)
        self._register_function(
            "days_add", 2,
            lambda value, amount: _interval_add(
                value, amount, "DAY", negative=False, timezone=self._timezone),
            deterministic=False)
        self._register_function(
            "date_add", -1,
            lambda *args: self._date_add_family(args, unit="DAY", negative=False),
            deterministic=False)
        self._register_function(
            "DATE_SUB", -1,
            lambda *args: self._date_add_family(args, unit="DAY", negative=True),
            deterministic=False)
        self._register_function(
            "date_sub", -1,
            lambda *args: self._date_add_family(args, unit="DAY", negative=True),
            deterministic=False)
        self._register_function(
            "years_add", 2,
            lambda value, amount: _interval_add(
                value, amount, "YEAR", negative=False, timezone=self._timezone),
            deterministic=False)
        self._register_function(
            "years_sub", 2,
            lambda value, amount: _interval_add(
                value, amount, "YEAR", negative=True, timezone=self._timezone),
            deterministic=False)
        self._register_function(
            "months_add", 2,
            lambda value, amount: _interval_add(
                value, amount, "MONTH", negative=False, timezone=self._timezone),
            deterministic=False)
        self._register_function(
            "months_sub", 2,
            lambda value, amount: _interval_add(
                value, amount, "MONTH", negative=True, timezone=self._timezone),
            deterministic=False)
        self._register_function(
            "days_sub", 2,
            lambda value, amount: _interval_add(
                value, amount, "DAY", negative=True, timezone=self._timezone),
            deterministic=False)
        self._register_function(
            "hours_add", 2,
            lambda value, amount: _interval_add(
                value, amount, "HOUR", negative=False, timezone=self._timezone),
            deterministic=False)
        self._register_function(
            "hours_sub", 2,
            lambda value, amount: _interval_add(
                value, amount, "HOUR", negative=True, timezone=self._timezone),
            deterministic=False)
        self._register_function(
            "minutes_add", 2,
            lambda value, amount: _interval_add(
                value, amount, "MINUTE", negative=False, timezone=self._timezone),
            deterministic=False)
        self._register_function(
            "minutes_sub", 2,
            lambda value, amount: _interval_add(
                value, amount, "MINUTE", negative=True, timezone=self._timezone),
            deterministic=False)
        self._register_function(
            "seconds_add", 2,
            lambda value, amount: _interval_add(
                value, amount, "SECOND", negative=False, timezone=self._timezone),
            deterministic=False)
        self._register_function(
            "seconds_sub", 2,
            lambda value, amount: _interval_add(
                value, amount, "SECOND", negative=True, timezone=self._timezone),
            deterministic=False)
        self._register_function("DATEDIFF", 2,
                                lambda a, b: _doris_datediff(
                                    a, b, timezone=self._timezone),
                                deterministic=False)
        self._register_function(
            "DORIS_INTERVAL_ADD", 3,
            lambda value, amount, unit: _interval_add(
                value, amount, unit, negative=False, timezone=self._timezone),
            deterministic=False)
        self._register_function(
            "DORIS_INTERVAL_SUB", 3,
            lambda value, amount, unit: _interval_add(
                value, amount, unit, negative=True, timezone=self._timezone),
            deterministic=False)
        self._register_function("DORIS_NUM", 1, _coerce_double,
                                deterministic=True)
        # D-b 审查发现 2：DOUBLE 表达式的聚合（NaN/Infinity 文本载体按
        # 浮点解析；MIN/MAX 任一 NaN 即 NaN——单行实测，多行未测）。
        class DorisDoubleSum:
            def __init__(self):
                self.total = None
                self.saw_nan = False

            def step(self, value):
                if value is None:
                    return
                # D-b5 G（硬性不变量 3）：聚合 step 对任意已存储值
                #（文本/字节串/超大整数/不可解析）不抛异常——解析失败按
                # NULL 跳过（与真实 Doris 的 cast 失败行为一致）。
                try:
                    number = float(value)
                except (TypeError, ValueError, OverflowError):
                    return
                if math.isnan(number):
                    # D-b2 Z3 实测：SUM(CAST('nan' AS DOUBLE)) -> 'NaN'
                    #（SQLite 会把 float NaN 载体替换为 NULL，须以文本返回）。
                    self.saw_nan = True
                    return
                self.total = number if self.total is None \
                    else self.total + number

            def finalize(self):
                if self.saw_nan:
                    return "NaN"
                return self.total

        class DorisDoubleAvg:
            def __init__(self):
                self.total = None
                self.count = 0
                self.saw_nan = False

            def step(self, value):
                if value is None:
                    return
                try:
                    number = float(value)
                except (TypeError, ValueError, OverflowError):
                    return
                if math.isnan(number):
                    # D-b4 g12 实测：AVG(dbl) 任一 NaN 行 -> 'NaN'
                    #（SQLite 会把 float NaN 载体替换为 NULL，须以文本返回）。
                    self.saw_nan = True
                    return
                self.total = number if self.total is None \
                    else self.total + number
                self.count += 1

            def finalize(self):
                if self.saw_nan:
                    return "NaN"
                if self.count == 0:
                    return None
                return self.total / self.count

        class DorisDoubleExtreme:
            def __init__(self, is_min):
                self.best = None
                self.saw_nan = False
                self.saw_finite = False
                self._is_min = is_min

            def step(self, value):
                if value is None:
                    return
                try:
                    number = float(value)
                except (TypeError, ValueError, OverflowError):
                    return
                if math.isnan(number):
                    self.saw_nan = True
                    return
                self.saw_finite = True
                if self.best is None:
                    self.best = number
                elif self._is_min:
                    self.best = min(self.best, number)
                else:
                    self.best = max(self.best, number)

            def finalize(self):
                if self._is_min:
                    # D-b4 g12 实测（NaN 视为最大）：MIN(dbl) 任一 NaN 行
                    # 存在时 NaN 不参与取最小（real MIN -> -Infinity）；
                    # 全 NaN（含单行 MIN(CAST('nan' AS DOUBLE))）-> 'NaN'。
                    if self.saw_nan and not self.saw_finite:
                        return "NaN"
                    return self.best
                # MAX：NaN 最大（任一 NaN 行 -> 'NaN'，D-b2 单行实测一致）。
                if self.saw_nan:
                    return "NaN"
                return self.best

        self._register_aggregate("DORIS_DBL_SUM", 1, DorisDoubleSum)
        self._register_aggregate("DORIS_DBL_AVG", 1, DorisDoubleAvg)
        self._register_aggregate("DORIS_DBL_MIN", 1,
                                 lambda is_min=True: DorisDoubleExtreme(True))
        self._register_aggregate("DORIS_DBL_MAX", 1,
                                 lambda is_min=True: DorisDoubleExtreme(False))

        # D-b4 S7：BIGINT/INT 列表达式的 SUM 按 64 位回绕（有符号补码，
        # 实测 SUM(bi) = -9223372036854775806、SUM(bi * 2) = 4）；
        # LARGEINT 表达式的精确求和走 DORIS_INT_SUM。
        class DorisWrapSum:
            def __init__(self):
                self.total = 0
                self.count = 0
                self.float_total = None

            def step(self, value):
                if value is None:
                    return
                if isinstance(value, float):
                    self.float_total = (value if self.float_total is None
                                        else self.float_total + value)
                    self.count += 1
                    return
                # D-b5 G：文本/字节串等不可解析值按 NULL 跳过（不抛异常）。
                try:
                    parsed = int(value)
                except (TypeError, ValueError, OverflowError):
                    return
                self.count += 1
                self.total = (self.total + parsed) % (1 << 64)
                self.total -= (1 << 64) if self.total >= (1 << 63) else 0

            def finalize(self):
                if self.count == 0:
                    return None
                if self.float_total is not None:
                    return self.total + self.float_total
                return self.total

        self._register_aggregate("DORIS_WRAP_SUM", 1, DorisWrapSum)

        # D-b2 Z4：整数 SUM 提升 LARGEINT（实测 SUM(ABS(bi)) 两行之和
        # 9232379236109516923 超过 int64 时真实返回该数原样；SQLite SUM
        # 溢出报 integer overflow）。超 int64 以文本返回（Z1 约定）。
        class DorisIntSum:
            def __init__(self):
                self.total = 0
                self.count = 0
                self.float_total = None

            def step(self, value):
                if value is None:
                    return
                if isinstance(value, float):
                    self.float_total = (value if self.float_total is None
                                        else self.float_total + value)
                    self.count += 1
                    return
                try:
                    parsed = int(value)
                except (TypeError, ValueError, OverflowError):
                    return
                self.count += 1
                self.total += parsed

            def finalize(self):
                if self.count == 0:
                    return None
                if self.float_total is not None:
                    return self.total + self.float_total
                if -(1 << 63) <= self.total < (1 << 63):
                    return self.total
                return str(self.total)

        self._register_aggregate("DORIS_INT_SUM", 1, DorisIntSum)
        self._register_function("DORIS_TO_BOOL", 1, _coerce_bool,
                                deterministic=True)
        self._register_function("DORIS_TO_TEXT", 1, _coerce_text,
                                deterministic=True)
        self._register_function(
            "DORIS_DT_KEY", 1,
            lambda value: _datetime_key(value, self._timezone),
            deterministic=True)
        self._register_function(
            "DORIS_DATE_KEY", 1,
            lambda value: _date_key(value, self._timezone),
            deterministic=True)
        self._register_function(
            "DORIS_DATE_OF_TEXT", 1,
            _date_of_text, deterministic=True)
        self._register_function(
            "DORIS_TO_DATE_V", 1,
            _date_from_value, deterministic=True)
        self._register_function(
            "DORIS_TO_CHAR_ANY", 1,
            _to_char_any, deterministic=True)
        # information_schema 名称列不使用 COLLATE NOCASE：Doris 对这些列
        # 做（大小写敏感的）二进制比较，'='、IN、LIKE、ORDER BY、DISTINCT
        # 语义均须一致（实测 4.1.5：TABLE_SCHEMA='CS_PROBE' 不命中 cs_probe）。
        for table in _SYSTEM_TABLES.values():
            definitions = []
            for column in table["columns"]:
                name = column["name"]
                kind = "INTEGER" if column["type"] in {"INT", "BIGINT"} else "TEXT"
                definitions.append(f'"{name}" {kind}')
            conn.execute(
                f'CREATE TEMP TABLE IF NOT EXISTS "{table["physical"]}" '
                f'({", ".join(definitions)})')

    def list_databases(self, limit: int | None = None) -> list[str]:
        if limit is not None:
            limit = max(0, limit)
            if limit == 0:
                return []
            return [INFORMATION_SCHEMA, *self.catalog.list_databases(limit - 1)]
        return [INFORMATION_SCHEMA, *self.catalog.list_databases()]

    def iter_databases(self):
        yield INFORMATION_SCHEMA
        yield from self.catalog.iter_databases()

    def list_tables(self, database: str,
                    limit: int | None = None) -> list[TableMetadata]:
        if database.casefold() == INFORMATION_SCHEMA:
            tables = list(_SYSTEM_TABLES.values())
            return tables if limit is None else tables[:max(0, limit)]
        return self.catalog.tables(database, limit)

    def list_table_names(self, database: str,
                         limit: int | None = None) -> list[str]:
        if database.casefold() == INFORMATION_SCHEMA:
            # 实测 Doris 4.1.5：系统视图名对外为小写（SHOW TABLES FROM
            # information_schema 输出 'tables'、'columns'、…）。
            names = [table["name"].lower() for table in _SYSTEM_TABLES.values()]
            return names if limit is None else names[:max(0, limit)]
        return self.catalog.table_names(database, limit)

    def iter_table_names(self, database: str):
        if database.casefold() == INFORMATION_SCHEMA:
            yield from (table["name"].lower()
                        for table in _SYSTEM_TABLES.values())
            return
        yield from self.catalog.iter_table_names(database)

    def table_summaries(self, database: str,
                        limit: int | None = None) -> list[tuple[str, int]]:
        if database.casefold() == INFORMATION_SCHEMA:
            summaries = [(table["name"].lower(), len(table["columns"]))
                         for table in _SYSTEM_TABLES.values()]
            return summaries if limit is None else summaries[:max(0, limit)]
        return self.catalog.table_summaries(database, limit)

    def table_record(self, database: str, name: str) -> TableMetadata | None:
        if database.casefold() == INFORMATION_SCHEMA:
            return _SYSTEM_TABLES.get(name.casefold())
        record = self.catalog.table(database, name)
        if record is None and name.startswith("_doris_t_"):
            # D-b4/D-b5 A：物理表名（改写产物/EXECUTE 期重改写）按 physical
            # 反查，供改写链内部（列类型推断与算术改写重入）解析表元数据。
            # DDL 与元数据遍历共用的 catalog.table() 不做反查——用户语句
            # 里的 `_doris_t_` 标识符一律走正常不存在路径（真实 Doris 报
            # 表不存在）。
            record = self.catalog.physical_table(database, name)
        return record

    def is_external_catalog(self, catalog: str) -> bool:
        return (
            has_snapshot_catalog(self.conn, catalog)
            or get_live_catalog(self.conn, catalog) is not None
        )

    def invalidate_live_catalog(self, catalog: str | None = None) -> None:
        if catalog is None:
            keys = list(self._live_pg_cache)
        else:
            target = catalog.casefold()
            keys = [key for key in self._live_pg_cache if key[0] == target]
        for key in keys:
            record = self._live_pg_cache.pop(key)
            physical = record["physical"]
            self.conn.execute(f'DROP TABLE IF EXISTS temp."{physical}"')

    def external_table_record(self, catalog: str, schema: str, name: str):
        snapshot = external_table(self.conn, catalog, schema, name)
        if snapshot is not None:
            return snapshot
        live = get_live_catalog(self.conn, catalog)
        if live is None:
            return None
        cache_key = (catalog.casefold(), schema.casefold(), name.casefold())
        cached = self._live_pg_cache.get(cache_key)
        if cached is not None:
            return cached
        if not is_pg_host_allowed(live["host"], self.allowed_pg_hosts):
            raise DorisError(
                f"不允许连接 PostgreSQL 主机：{live['host']}",
                code=1235, sqlstate="42000")
        password = self.catalog_secrets.get(live["name"])
        if password is None:
            raise DorisError(
                f"外部目录凭证未加载到内存：{live['name']}，请重新执行 CREATE CATALOG",
                code=1045, sqlstate="28000")
        try:
            with PgClient(
                live["host"], live["port"], live["database"], live["user"], password,
                timeout=PG_TIMEOUT, max_rows=PG_MAX_ROWS, max_bytes=PG_MAX_BYTES,
            ) as client:
                columns, rows = client.fetch_table(schema, name)
        except PgClientError as exc:
            raise DorisError(
                redact_secrets(str(exc), (password,)),
                code=1105, sqlstate="HY000") from None
        if not columns:
            raise DorisError("外部 PostgreSQL 表未返回列元数据", code=1105, sqlstate="HY000")
        digest = hashlib.sha256(
            f"{cache_key[0]}\0{cache_key[1]}\0{cache_key[2]}".encode("utf-8")
        ).hexdigest()[:24]
        physical = f"_doris_pg_{digest}"
        self.conn.execute(f'DROP TABLE IF EXISTS temp."{physical}"')
        definitions = ", ".join(
            '"' + column["name"].replace('"', '""') + '" '
            + sqlite_type_for_doris(column["type"])
            for column in columns
        )
        self.conn.execute(f'CREATE TEMP TABLE "{physical}" ({definitions})')
        if rows:
            placeholders = ", ".join("?" for _ in columns)
            self.conn.executemany(
                f'INSERT INTO temp."{physical}" VALUES ({placeholders})', rows
            )
        record = {
            "database": live["database"],
            "name": name,
            "physical": physical,
            "columns": columns,
            "key_columns": [],
            "key_model": "EXTERNAL",
            "create_sql": "LIVE POSTGRESQL",
        }
        self._live_pg_cache[cache_key] = record
        return record

    def materialize_memory_block(self, session_id: str, name: str) -> str:
        """Copy one validated block into this SQLite connection's temp schema."""
        try:
            databases = {str(row[1]): str(row[2])
                         for row in self.conn.execute("PRAGMA database_list")}
            block = MemoryBlockStore(databases["main"]).get(session_id, name)
        except (MemoryBlockError, sqlite3.Error) as exc:
            raise DorisError(str(exc), code=1146, sqlstate="42S02") from None
        physical = "_doris_memory_block"
        self.conn.execute(f'DROP TABLE IF EXISTS temp."{physical}"')
        types = {"BIGINT": "INTEGER", "DOUBLE": "REAL", "STRING": "TEXT", "BOOLEAN": "INTEGER"}
        definitions = ", ".join(
            '"' + column.replace('"', '""') + '" ' + types[type_name]
            for column, type_name in zip(block.columns, block.types))
        self.conn.execute(f'CREATE TEMP TABLE "{physical}" ({definitions})')
        placeholders = ", ".join("?" for _ in block.columns)
        self.conn.executemany(f'INSERT INTO temp."{physical}" VALUES ({placeholders})', block.rows)
        return physical

    def use_database(self, name: str) -> None:
        if name.casefold() == INFORMATION_SCHEMA:
            self.database = INFORMATION_SCHEMA
        elif not self.catalog.has_database(name):
            raise DorisError(f"未知数据库：{name}", code=1049, sqlstate="42000")
        else:
            self.database = name

    def refresh_information_schema(self) -> None:
        batches: dict[str, list[tuple]] = {key: [] for key in _SYSTEM_TABLES}
        batch_bytes = {key: 0 for key in _SYSTEM_TABLES}
        total_rows = 0
        total_bytes = 0

        for table in _SYSTEM_TABLES.values():
            self.conn.execute(f'DELETE FROM temp."{table["physical"]}"')

        def append(view: str, row: tuple) -> None:
            nonlocal total_rows, total_bytes
            size = sum(_value_size(value) for value in row)
            total_rows += 1
            total_bytes += size
            if (total_rows > MAX_INFORMATION_SCHEMA_ROWS
                    or total_bytes > MAX_INFORMATION_SCHEMA_BYTES):
                raise DorisError("information_schema 超过 DorisCompat v1 元数据上限",
                                 code=1235, sqlstate="42000")
            batches[view].append(row)
            batch_bytes[view] += size
            if len(batches[view]) >= 128 or batch_bytes[view] >= 1024 * 1024:
                flush(view)

        def flush(view: str) -> None:
            rows = batches[view]
            if rows:
                physical = _SYSTEM_TABLES[view]["physical"]
                placeholders = ", ".join("?" for _ in rows[0])
                self.conn.executemany(
                    f'INSERT INTO temp."{physical}" VALUES ({placeholders})', rows)
                rows.clear()
                batch_bytes[view] = 0

        append("schemata", (_SCHEMA_CATALOG, INFORMATION_SCHEMA,
                            "utf8mb4", "utf8mb4_general_ci", None))
        for database in self.catalog.iter_databases():
            append("schemata", (
                _SCHEMA_CATALOG, database, "utf8mb4", "utf8mb4_general_ci", None))

        for system in _SYSTEM_TABLES.values():
            # 实测 Doris 4.1.5：tables 视图系统行的 TABLE_NAME 为小写，
            # 而 columns 视图系统行的 COLUMN_NAME 保持大写（'TABLE_SCHEMA'
            # 命中、'table_schema' 不命中），与内部列名一致。
            append("tables", (INFORMATION_SCHEMA, system["name"].lower(),
                              "SYSTEM VIEW", None, None, "", None))
            for ordinal, column in enumerate(system["columns"], 1):
                type_name = column["type"]
                data_type = re.split(r"[<(]", type_name, maxsplit=1)[0].strip()
                append("columns", (
                    INFORMATION_SCHEMA, system["name"].lower(), column["name"],
                    ordinal,
                    column["default"], "YES" if column["nullable"] else "NO",
                    data_type, type_name, column.get("comment", ""), "",
                    *_column_type_metrics(type_name)))

        for routine_name in sorted(self._registered_functions):
            append("routines", (
                _SCHEMA_CATALOG, INFORMATION_SCHEMA, routine_name, "FUNCTION",
                *(None for _ in range(13))))

        for database in self.catalog.iter_databases():
            for table in self.catalog.iter_tables(database):
                append("tables", (
                    database, table["name"], "BASE TABLE", "OLAP", None,
                    _table_comment(table["create_sql"]), None))
                for ordinal, column in enumerate(table["columns"], 1):
                    type_name = column["type"]
                    data_type = re.split(r"[<(]", type_name, maxsplit=1)[0].strip()
                    append("columns", (
                        database, table["name"], column["name"], ordinal,
                        column["default"], "YES" if column["nullable"] else "NO",
                        data_type, type_name, column.get("comment", ""),
                        "auto_increment" if column.get("auto_increment") else "",
                        *_column_type_metrics(type_name)))

                if table["key_model"] == "UNIQUE":
                    index_name = "PRIMARY"
                    append("table_constraints", (
                        _SCHEMA_CATALOG, database, index_name, database, table["name"], "PRIMARY KEY"))
                    for position, column_name in enumerate(table["key_columns"], 1):
                        append("key_column_usage", (
                            _SCHEMA_CATALOG, database, index_name, _SCHEMA_CATALOG,
                            database, table["name"],
                            column_name, position, None, None, None, None))
                        column = next((item for item in table["columns"]
                                       if item["name"].casefold() == column_name.casefold()), None)
                        append("statistics", self._statistics_row(
                            database, table["name"], 0, index_name, position, column_name,
                            "A", column))

                constraints = self.catalog.iter_constraints(database, table["name"])
                represented_index_names = set()
                for constraint in constraints:
                    constraint_name = str(constraint["name"])
                    physical_index = constraint.get("index_name")
                    if isinstance(physical_index, str):
                        represented_index_names.add(physical_index)
                    append("table_constraints", (
                        _SCHEMA_CATALOG, database, constraint_name, database,
                        table["name"], "UNIQUE"))
                    for position, column_name in enumerate(constraint["columns"], 1):
                        append("key_column_usage", (
                            _SCHEMA_CATALOG, database, constraint_name, _SCHEMA_CATALOG,
                            database, table["name"], column_name, position,
                            None, None, None, None))
                        column = next((item for item in table["columns"]
                                       if item["name"].casefold() == str(column_name).casefold()), None)
                        append("statistics", self._statistics_row(
                            database, table["name"], 0, constraint_name, position,
                            str(column_name), "A", column))

                index_list = self.conn.execute(
                    f'PRAGMA index_list("{table["physical"].replace(chr(34), chr(34) * 2)}")')
                for index_row in index_list:
                    _sequence, index_name, unique = int(index_row[0]), str(index_row[1]), int(index_row[2])
                    origin = str(index_row[3]) if len(index_row) > 3 else "c"
                    partial = int(index_row[4]) if len(index_row) > 4 else 0
                    if (origin != "c" or partial or index_name.startswith("sqlite_autoindex_")
                            or index_name in represented_index_names):
                        continue
                    xinfo = self.conn.execute(
                        f'PRAGMA index_xinfo("{index_name.replace(chr(34), chr(34) * 2)}")')
                    columns = []
                    for info in xinfo:
                        if len(info) > 5 and not int(info[5]):
                            continue
                        if int(info[1]) < 0 or info[2] is None:
                            columns = []
                            break
                        columns.append((int(info[0]) + 1, str(info[2]),
                                       "D" if int(info[3]) else "A"))
                    if not columns:
                        continue
                    for position, column_name, direction in columns:
                        column = next((item for item in table["columns"]
                                       if item["name"].casefold() == column_name.casefold()), None)
                        append("statistics", self._statistics_row(
                            database, table["name"], 0 if unique else 1,
                            index_name, position, column_name, direction, column))

        # External snapshots intentionally appear only as logical schema/table/column rows.
        # They are local, imported copies, not live JDBC catalog metadata.
        for snapshot in iter_external_tables(self.conn):
            append("tables", (snapshot["schema"], snapshot["name"], "BASE TABLE", "LOCAL SNAPSHOT",
                              None, f"snapshot: {snapshot['source']} (refresh by import)", None))
            for ordinal, column in enumerate(snapshot["columns"], 1):
                type_name = column["type"]
                data_type = re.split(r"[<(]", type_name, maxsplit=1)[0].strip()
                append("columns", (snapshot["schema"], snapshot["name"], column["name"], ordinal,
                                   None, "YES", data_type, type_name, "local snapshot", "",
                                   *_column_type_metrics(type_name)))

        for key in _SYSTEM_TABLES:
            flush(key)

    @staticmethod
    def _statistics_row(database: str, table: str, non_unique: int,
                        index: str, position: int, column_name: str,
                        direction: str, column: ColumnMetadata | None) -> tuple:
        return (
            database, table, non_unique, database, index, position, column_name,
            direction, None, None, None,
            "YES" if column is None or column["nullable"] else "NO",
            "BTREE", "", "", "YES", None)

    def _register_function(self, name: str, *args, **kwargs) -> None:
        self.conn.create_function(name, *args, **kwargs)
        self._registered_functions.add(name.upper())

    def _register_aggregate(self, name: str, *args) -> None:
        self.conn.create_aggregate(name, *args)
        self._registered_functions.add(name.upper())

    def _current_timestamp(self) -> str:
        moment = self._statement_now or _utc_now().astimezone(self._timezone)
        return _format_datetime(moment.replace(microsecond=0))

    def _current_date_text(self) -> str:
        # 实测（D-a2 R8，19030）：CURRENT_DATE/CURDATE 返回会话时区日期。
        moment = self._statement_now or _utc_now().astimezone(self._timezone)
        return moment.strftime("%Y-%m-%d")

    def _current_time_text(self) -> str:
        # 实测（D-a2 R8，19030）：CURRENT_TIME/LOCALTIME 返回会话时区时间。
        moment = self._statement_now or _utc_now().astimezone(self._timezone)
        return moment.strftime("%H:%M:%S")

    def _date_add_family(self, args, *, unit: str, negative: bool):
        """DATE_ADD/DATE_SUB/date_add 等家族：2 参为 DAY；3 参
        (值, 数量, 单位)。DATE_SUB/date_sub 家族为负向；超过 3 参报错。"""
        if len(args) > 3:
            raise DorisError(
                "Can not found function 'DATE_ADD' with "
                f"{len(args)} arguments", code=1105, sqlstate="HY000")
        used_unit = args[2] if len(args) >= 3 else unit
        return _interval_add(args[0], args[1], used_unit, negative=negative,
                             timezone=self._timezone)

    def _current_user_text(self) -> str:
        # 实测（D-a2 R8，19030）：CURRENT_USER 返回 '用户'@'主机'。
        return self.current_user

    @property
    def in_transaction(self) -> bool:
        return self.conn.in_transaction

    def begin_if_needed(self, *, immediate: bool = False) -> None:
        if not self.autocommit and not self.in_transaction:
            self._transaction_command("BEGIN IMMEDIATE" if immediate else "BEGIN")

    def begin_ddl(self) -> None:
        """Implicitly commit any open transaction and start an immediate DDL write."""
        if self.in_transaction:
            self._transaction_command("COMMIT")
        self._transaction_command("BEGIN IMMEDIATE")

    def begin(self) -> None:
        if self.in_transaction:
            self._transaction_command("COMMIT")
        self._transaction_command("BEGIN")

    def commit(self) -> None:
        if self.in_transaction:
            self._transaction_command("COMMIT")

    def rollback(self) -> None:
        if self.in_transaction:
            self._transaction_command("ROLLBACK")
        if (self.database is not None
                and self.database.casefold() != INFORMATION_SCHEMA
                and not self.catalog.has_database(self.database)):
            self.database = None

    def set_autocommit(self, enabled: bool) -> None:
        if enabled and not self.autocommit:
            self.commit()
        self.autocommit = enabled

    def reset(self) -> None:
        self.rollback()
        self.invalidate_live_catalog()
        self.autocommit = True
        self.database = None
        self.last_insert_id = 0

    def _transaction_command(self, command: str) -> None:
        try:
            self.conn.execute(command)
        except sqlite3.Error as exc:
            if is_sqlite_busy_error(exc):
                raise DorisError("Lock wait timeout exceeded; try restarting transaction",
                                 code=1205, sqlstate="HY000") from None
            raise DorisError(str(exc), code=1105) from None

    def execute(self, statement: str, *, max_rows: int | None = None,
                max_bytes: int | None = None, timeout: float | None = 30.0,
                parameters: tuple | list | None = None) -> Result:
        self._statement_now = _utc_now().astimezone(self._timezone)
        if timeout is not None:
            deadline = time.monotonic() + max(0.0, timeout)
            self.conn.set_progress_handler(
                lambda: int(time.monotonic() >= deadline), 1000)
        head = first_keyword(statement) if isinstance(statement, str) else ""
        acquire_writer = (
            self._writer_semaphore is not None and head in _WRITE_KEYWORDS
        )
        acquired = False
        try:
            if acquire_writer:
                assert self._writer_semaphore is not None
                acquired = self._writer_semaphore.acquire(
                    timeout=self._writer_wait_timeout
                )
                if not acquired:
                    raise DorisError(
                        "Lock wait timeout exceeded; try restarting transaction",
                        code=1205, sqlstate="HY000")
            with with_sql_limits(self.max_sql_tokens, self.max_sql_nesting):
                result = execute(self, statement, max_rows=max_rows, max_bytes=max_bytes,
                                 parameters=parameters)
            return _bound_result(result, max_rows, max_bytes)
        except sqlite3.Error as exc:
            if is_sqlite_busy_error(exc):
                raise DorisError("Lock wait timeout exceeded; try restarting transaction",
                                 code=1205, sqlstate="HY000") from None
            raise DorisError(str(exc), code=1105) from None
        finally:
            if acquired and self._writer_semaphore is not None:
                self._writer_semaphore.release()
            self._statement_now = None
            if timeout is not None:
                self.conn.set_progress_handler(None, 0)

    def close(self) -> None:
        try:
            self.rollback()
        finally:
            self.conn.close()


def _bound_result(result: Result, max_rows: int | None,
                  max_bytes: int | None) -> Result:
    if not result.columns or (max_rows is None and max_bytes is None):
        return result
    rows = []
    size = 0
    truncated = result.truncated
    for row in result.rows:
        row_size = sum(_value_size(value) for value in row)
        if ((max_rows is not None and len(rows) >= max_rows)
                or (max_bytes is not None and size + row_size > max_bytes)):
            truncated = True
            break
        rows.append(row)
        size += row_size
    return Result(result.columns, rows, affected_rows=result.affected_rows,
                  last_insert_id=result.last_insert_id, truncated=truncated,
                  column_types=result.column_types)


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


class _DecimalSum:
    def __init__(self) -> None:
        self.total = Decimal(0)
        self.count = 0

    def step(self, value) -> None:
        if value is None:
            return
        try:
            with localcontext() as context:
                context.prec = 100
                self.total += Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError):
            # D-b5 G：不可解析文本按 NULL 跳过（聚合不抛异常）。
            return
        self.count += 1

    def finalize(self) -> str | None:
        return format(self.total, "f") if self.count else None


class _DecimalAverage(_DecimalSum):
    def finalize(self) -> str | None:
        if not self.count:
            return None
        with localcontext() as context:
            context.prec = 100
            return format(self.total / self.count, "f")


def _decimal_compare(left: str, right: str) -> int:
    try:
        first, second = Decimal(left), Decimal(right)
        return (first > second) - (first < second)
    except (InvalidOperation, ValueError):
        return (left > right) - (left < right)


def _json_value(value, path: str):
    if value is None or not isinstance(path, str) or not path.startswith("$"):
        return None
    try:
        current = json.loads(value) if isinstance(value, (str, bytes, bytearray)) else value
    except (TypeError, ValueError):
        return None
    index = 1
    while index < len(path):
        if path[index] == ".":
            end = index + 1
            while end < len(path) and path[end] not in ".[":
                end += 1
            key = path[index + 1:end]
            if not key or not isinstance(current, dict):
                return None
            current = current.get(key)
            index = end
            continue
        if path[index] == "[":
            if index + 1 < len(path) and path[index + 1] in "'\"":
                quote = path[index + 1]
                end = index + 2
                key = []
                while end < len(path):
                    if path[end] == "\\" and end + 1 < len(path):
                        key.append(path[end + 1])
                        end += 2
                        continue
                    if (path[end] == quote and end + 1 < len(path)
                            and path[end + 1] == "]"):
                        break
                    key.append(path[end])
                    end += 1
                if end + 1 >= len(path) or path[end] != quote:
                    return None
                if not isinstance(current, dict):
                    return None
                current = current.get("".join(key))
                index = end + 2
                continue
            end = path.find("]", index + 1)
            if end < 0:
                return None
            key = path[index + 1:end]
            if key.isdigit():
                if not isinstance(current, list):
                    return None
                offset = int(key)
                if offset >= len(current):
                    return None
                current = current[offset]
            else:
                return None
            index = end + 1
            continue
        return None
    if isinstance(current, (dict, list)):
        return json.dumps(current, ensure_ascii=False, separators=(",", ":"))
    return current


def _json_extract(value, path):
    return _json_value(value, path)


def _get_json_int(value, path):
    result = _json_value(value, path)
    if result is None or isinstance(result, (dict, list)):
        return None
    try:
        return int(result)
    except (TypeError, ValueError, OverflowError):
        return None


def _get_json_string(value, path):
    result = _json_value(value, path)
    if result is None:
        return None
    if isinstance(result, str):
        return result
    return str(result)


def _array_value(value):
    if value is None:
        return None
    try:
        result = json.loads(value) if isinstance(value, (str, bytes, bytearray)) else value
    except (TypeError, ValueError):
        return None
    return result if isinstance(result, list) else None


def _array_contains(value, item):
    array = _array_value(value)
    if array is None:
        return None
    return int(item in array)


def _array_length(value):
    array = _array_value(value)
    return None if array is None else len(array)


def _size(value):
    if value is None:
        return None
    try:
        parsed = json.loads(value) if isinstance(value, (str, bytes, bytearray)) else value
    except (TypeError, ValueError):
        return None
    return len(parsed) if isinstance(parsed, (dict, list)) else None


__all__ = ["INFORMATION_SCHEMA", "DorisError", "DorisSession", "Result"]
