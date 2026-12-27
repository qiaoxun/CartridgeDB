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
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext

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


def _cast_datetime(value, timezone: dt.timezone) -> str | None:
    parsed = _parse_datetime(value, timezone)
    return None if parsed is None else _format_datetime(parsed)


def _cast_date(value, timezone: dt.timezone) -> str | None:
    parsed = _parse_datetime(value, timezone)
    return None if parsed is None else parsed.strftime("%Y-%m-%d")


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
    if lowered == "nan":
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
    """DORIS_NUM_CMP(a, b)：精确十进制比较，返回 -1/0/1，任一侧失败为 NULL。"""
    first = _normalize_exact(left)
    second = _normalize_exact(right)
    if first is None or second is None:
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
    if lowered == "nan":
        return math.nan
    if not _NUMBER_GRAMMAR.fullmatch(stripped):
        return None
    try:
        return float(stripped)
    except (OverflowError, ValueError):
        return None


def _coerce_float(value):
    """DORIS_TO_FLOAT(v)：严格文法转 32 位 FLOAT（字符串按 FLOAT 解析，实测）。"""
    result = _coerce_double(value)
    if result is None or math.isnan(result):
        return result
    try:
        return struct.unpack("<f", struct.pack("<f", result))[0]
    except OverflowError:
        return math.inf if result > 0 else -math.inf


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


def _parse_datetime_key_text(text: str):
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
        # 偏移前面必须是空白或"冒号+两位数字"（秒），否则形如
        # '2024-01-02' 的日期尾段 '-02' 会被误判为偏移。
        start = offset_match.start()
        looks_like_offset = (
            text[start - 1] == " "
            or (text[start - 1] in "0123456789" and start >= 3
                and text[start - 3] == ":"
                and all(ch in "0123456789" for ch in text[start - 2:start])))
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
    microsecond = int((fraction + "000000")[:6]) if fraction else 0
    if hour > 23 or minute > 59 or second > 59:
        return None
    try:
        moment = dt.datetime(year, month, day, hour, minute, second, microsecond)
    except ValueError:
        return None
    return moment, offset_minutes


def _datetime_moment(value, *, timezone: dt.timezone):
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
        parsed = _parse_datetime_key_text(text.strip())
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
        self._register_function(
            "DORIS_CAST_DATETIME", 1,
            lambda value: _cast_datetime(value, self._timezone))
        self._register_function(
            "DORIS_CAST_DATE", 1,
            lambda value: _cast_date(value, self._timezone))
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
        self._register_function(
            "TIMESTAMPDIFF", 3,
            lambda unit, start, end: _timestamp_diff(
                unit, start, end, self._timezone))
        self._register_function(
            "TIMESTAMPADD", 3,
            lambda unit, amount, value: _timestamp_add(
                unit, amount, value, self._timezone))
        self._register_function(
            "DATE_TRUNC", 2,
            lambda value, unit: _date_trunc(value, unit, self._timezone))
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
        self._register_function("DORIS_TO_BOOL", 1, _coerce_bool,
                                deterministic=True)
        self._register_function("DORIS_TO_TEXT", 1, _coerce_text,
                                deterministic=True)
        self._register_function(
            "DORIS_DT_KEY", 1,
            lambda value: _datetime_key(value, self._timezone),
            deterministic=True)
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
        return self.catalog.table(database, name)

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
        with localcontext() as context:
            context.prec = 100
            self.total += Decimal(str(value))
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
