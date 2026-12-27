"""DorisCompat SQL dispatcher and SQLite translation for the supported subset."""
from __future__ import annotations

import io
import re
import sqlite3
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from .catalog import CatalogError, ColumnMetadata, TableMetadata
from .external import (
    ExternalCatalogError,
    delete_live_catalog,
    format_redacted_create_catalog,
    get_live_catalog,
    has_snapshot_catalog,
    is_pg_host_allowed,
    list_live_catalogs,
    list_snapshot_catalog_names,
    parse_jdbc_pg_url,
    redact_properties,
    save_live_catalog,
)
from .pg_client import (
    DEFAULT_TIMEOUT as PG_TIMEOUT,
    PgClient,
    PgClientError,
    redact_secrets,
)

if TYPE_CHECKING:
    from .session import DorisSession


INFORMATION_SCHEMA = "information_schema"
MAX_IDENTIFIER_BYTES = 256
MAX_SQL_NESTING = 32
MAX_SQL_TOKENS = 4096
MAX_DECIMAL_REWRITE_WORK_CHARS = 4 * 1024 * 1024
_ACTIVE_SQL_LIMITS: ContextVar[tuple[int, int]] = ContextVar(
    "_ACTIVE_SQL_LIMITS", default=(MAX_SQL_TOKENS, MAX_SQL_NESTING)
)


@contextmanager
def with_sql_limits(max_tokens: int, max_nesting: int):
    token = _ACTIVE_SQL_LIMITS.set((int(max_tokens), int(max_nesting)))
    try:
        yield
    finally:
        _ACTIVE_SQL_LIMITS.reset(token)


def is_sqlite_busy_error(exc: BaseException) -> bool:
    message = str(exc).lower()
    return (
        "database is locked" in message
        or "database is busy" in message
        or "table is locked" in message
    )
_DECIMAL_TYPES = {
    "DECIMAL", "DECIMALV2", "DECIMALV3", "DECIMAL32", "DECIMAL64",
    "DECIMAL128", "DECIMAL256", "NUMERIC",
}
_DECIMAL_PRECISION_LIMITS = {
    "DECIMAL32": 9, "DECIMAL64": 18, "DECIMAL128": 38,
    "DECIMAL256": 76,
}
_AUTO_INCREMENT_INTEGER_TYPES = {
    "TINYINT", "SMALLINT", "INT", "INTEGER", "BIGINT", "INT1", "INT2",
    "INT4", "INT8", "YEAR",
}
_DECIMAL_LITERAL_PATTERN = re.compile(
    r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_DECIMAL_LITERAL_CHARS = frozenset("0123456789.eE+-")
_DECIMAL_ARITHMETIC_OPERATORS = {"+", "-", "*", "/", "%", "&", "|", "^", "~"}
_UTF8_SIZE_CHUNK_CHARS = 8192
MAX_RESULT_COLUMNS = 256
_SQL_TRIVIA = r"(?:\s|/\*.*?\*/|--[^\r\n]*(?:\r\n|[\r\n]|$)|\#[^\r\n]*(?:\r\n|[\r\n]|$))*"


def _is_dash_comment(text: str, index: int) -> bool:
    """Whether ``--`` at *index* starts a MySQL-compatible comment."""
    if not text.startswith("--", index):
        return False
    follower = index + 2
    return follower >= len(text) or text[follower].isspace() or ord(text[follower]) < 32


def _is_mysql_version_comment(text: str, index: int) -> bool:
    return text.startswith("/*!", index)


def _line_comment_end(text: str, index: int) -> int:
    """Return the first CR or LF after a line-comment opener."""
    end = index
    while end < len(text) and text[end] not in "\r\n":
        end += 1
    return end


def _separate_noncomment_dashes(text: str) -> str:
    """Keep MySQL's non-comment ``--`` from becoming SQLite comments."""
    pieces: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char in "'\"`":
            start = index
            _, index = _quoted(text, index, string_literal=char == "'")
            pieces.append(text[start:index])
        elif text.startswith("/*", index):
            end = text.find("*/", index + 2)
            if end < 0:
                raise DorisError("块注释未闭合", code=1064, sqlstate="42000")
            pieces.append(text[index:end + 2])
            index = end + 2
        elif _is_dash_comment(text, index) or char == "#":
            end = _line_comment_end(text, index)
            pieces.append(text[index:end])
            index = end
        elif char == "-":
            # SQLite turns every ``--`` into a comment. Preserve complete
            # MySQL non-comment dash runs as separate arithmetic operators.
            end = index + 1
            while end < len(text) and text[end] == "-":
                end += 1
            pieces.append(" ".join("-" for _ in range(end - index)))
            index = end
        else:
            pieces.append(char)
            index += 1
    return "".join(pieces)


@dataclass
class Result:
    columns: list[str]
    rows: list[tuple]
    affected_rows: int = 0
    last_insert_id: int = 0
    truncated: bool = False
    column_types: list[str | None] = field(default_factory=list)


class DorisError(Exception):
    """SQL or catalog error with a MySQL-protocol error code."""

    def __init__(self, message: str, *, code: int = 1105,
                 sqlstate: str = "HY000") -> None:
        super().__init__(message)
        self.message = message
        self.code = int(code)
        self.sqlstate = sqlstate


@dataclass(frozen=True, slots=True)
class _Token:
    kind: str
    value: str
    start: int
    end: int


def first_keyword(statement: str) -> str:
    tokens = _tokens(str(statement or "").strip())
    if not tokens:
        return ""
    if tokens[0].kind == "word" and tokens[0].value.upper() == "WITH":
        _cte_relation_indexes(statement, tokens)
        return "SELECT"
    return tokens[0].value.upper() if tokens[0].kind == "word" else ""


_FROM_CLAUSE_STOPS = frozenset({
    "WHERE", "JOIN", "LEFT", "RIGHT", "FULL", "INNER", "CROSS", "NATURAL",
    "GROUP", "ORDER", "HAVING", "LIMIT", "UNION", "INTERSECT", "EXCEPT",
    "ON", "USING", "SET", "VALUES", "DUPLICATE", "DISTRIBUTED", "PARTITION",
    "PROPERTIES", "WINDOW", "QUALIFY", "OFFSET", "FETCH",
})


def _skip_relation_item(tokens: list[_Token], start: int, end: int) -> int:
    """Return index of the next token after a FROM/JOIN table item and optional alias."""
    if start >= end:
        return end
    position = start
    if tokens[position].value == "(":
        depth = 0
        while position < end:
            if tokens[position].value == "(":
                depth += 1
            elif tokens[position].value == ")":
                depth -= 1
                if depth == 0:
                    position += 1
                    break
            position += 1
    elif tokens[position].kind in {"word", "identifier"}:
        position += 1
        while (position + 1 < end and tokens[position].value == "."
               and tokens[position + 1].kind in {"word", "identifier"}):
            position += 2
        if (position < end and tokens[position].value == "("
                and tokens[position - 1].value.casefold() in {
                    "memory_block", "_doris_memory_block"}):
            depth = 0
            while position < end:
                if tokens[position].value == "(":
                    depth += 1
                elif tokens[position].value == ")":
                    depth -= 1
                    if depth == 0:
                        position += 1
                        break
                position += 1
    else:
        return position
    if position < end and tokens[position].kind == "word":
        if tokens[position].value.upper() == "AS":
            position += 1
            if position < end and tokens[position].kind in {"word", "identifier"}:
                position += 1
        elif (tokens[position].value.upper() not in _FROM_CLAUSE_STOPS
              and tokens[position].kind in {"word", "identifier"}):
            position += 1
    elif position < end and tokens[position].kind == "identifier":
        position += 1
    return position


def _skip_join_condition(tokens: list[_Token], start: int, end: int) -> int:
    """Skip an optional ON <expr> or USING (...) clause after a JOIN item."""
    if start >= end or tokens[start].kind != "word":
        return start
    keyword = tokens[start].value.upper()
    if keyword == "USING":
        position = start + 1
        if position < end and tokens[position].value == "(":
            depth = 0
            while position < end:
                if tokens[position].value == "(":
                    depth += 1
                elif tokens[position].value == ")":
                    depth -= 1
                    if depth == 0:
                        return position + 1
                position += 1
        return position
    if keyword != "ON":
        return start
    position = start + 1
    depth = 0
    while position < end:
        token = tokens[position]
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            if depth == 0:
                return position
            depth -= 1
        elif depth == 0:
            if token.value == ",":
                return position
            if token.kind == "word":
                upper = token.value.upper()
                if upper in {"LEFT", "RIGHT", "FULL"}:
                    next_tok = tokens[position + 1] if position + 1 < end else None
                    if (next_tok and next_tok.kind == "word"
                            and next_tok.value.upper() in {"JOIN", "OUTER"}):
                        return position
                elif upper in _FROM_CLAUSE_STOPS:
                    return position
        position += 1
    return position


def _relation_positions(tokens: list[_Token],
                        keywords: set[str], *,
                        top_level_only: bool = False) -> list[tuple[str, int]]:
    """Return (keyword, token_index) for FROM/JOIN/INTO and comma-separated FROM items."""
    positions: list[tuple[str, int]] = []
    include_from = "FROM" in keywords
    # Track whether each open paren started a SELECT/WITH query (vs. TRIM/SUBSTRING/etc.).
    query_stack: list[bool] = [True]
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.value == "(":
            next_tok = tokens[index + 1] if index + 1 < len(tokens) else None
            is_query = bool(
                next_tok and next_tok.kind == "word"
                and next_tok.value.upper() in {"SELECT", "WITH"})
            query_stack.append(is_query)
            index += 1
            continue
        if token.value == ")":
            if len(query_stack) > 1:
                query_stack.pop()
            index += 1
            continue
        if token.kind == "word":
            upper = token.value.upper()
            if upper in keywords and (not top_level_only or len(query_stack) == 1):
                if upper == "FROM" and not query_stack[-1]:
                    index += 1
                    continue
                first_index = index + 1
                if first_index < len(tokens):
                    positions.append((upper, first_index))
                if upper in {"FROM", "JOIN"} and include_from and query_stack[-1]:
                    cursor = _skip_relation_item(tokens, first_index, len(tokens))
                    if upper == "JOIN":
                        cursor = _skip_join_condition(tokens, cursor, len(tokens))
                    while (cursor + 1 < len(tokens)
                           and tokens[cursor].value == ","):
                        next_item = cursor + 1
                        if tokens[next_item].kind in {"word", "identifier"}:
                            positions.append(("FROM", next_item))
                        cursor = _skip_relation_item(tokens, next_item, len(tokens))
        index += 1
    return positions


def _cte_relation_indexes(statement: str,
                          tokens: list[_Token] | None = None) -> set[int]:
    """Return table-reference token indexes resolved to an in-scope CTE."""
    tokens = _tokens(statement) if tokens is None else tokens
    if not any(token.kind == "word" and token.value.upper() == "WITH"
               for token in tokens):
        return set()

    cte_references: set[int] = set()
    parsed_with: set[int] = set()

    def syntax_error(detail: str, *, unsupported: bool = False) -> None:
        code = 1235 if unsupported else 1064
        raise DorisError(f"CTE 语法错误或暂不支持：{detail}", code=code,
                         sqlstate="42000")

    def matching_close(opening: int, end: int) -> int:
        depth = 0
        for index in range(opening, end):
            if tokens[index].value == "(":
                depth += 1
            elif tokens[index].value == ")":
                depth -= 1
                if depth == 0:
                    return index
        syntax_error("括号不匹配")
        raise AssertionError("unreachable")

    def scan_query(start: int, end: int, visible: frozenset[str], *,
                   required: bool = False) -> None:
        if start >= end:
            if required:
                syntax_error("缺少查询")
            return
        first = tokens[start]
        if first.kind == "word" and first.value.upper() == "WITH":
            parsed_with.add(start)
            position = start + 1
            if (position < end and tokens[position].kind == "word"
                    and tokens[position].value.upper() == "RECURSIVE"):
                position += 1
            declared_names: set[str] = set()
            definitions: list[tuple[int, int]] = []
            while True:
                if (position >= end
                        or tokens[position].kind not in {"word", "identifier"}):
                    syntax_error("缺少 CTE 名称")
                name = tokens[position].value.casefold()
                if name in declared_names:
                    syntax_error("CTE 名称不能重复")
                declared_names.add(name)
                position += 1
                if position < end and tokens[position].value == "(":
                    columns_end = matching_close(position, end)
                    column_tokens = tokens[position + 1:columns_end]
                    if not column_tokens:
                        syntax_error("CTE 列名不能为空")
                    expect_name = True
                    column_names = set()
                    for column_token in column_tokens:
                        if expect_name:
                            if column_token.kind not in {"word", "identifier"}:
                                syntax_error("CTE 列定义必须是标识符")
                            column_name = column_token.value.casefold()
                            if column_name in column_names:
                                syntax_error("CTE 列名不能重复")
                            column_names.add(column_name)
                        elif column_token.value != ",":
                            syntax_error("CTE 列定义语法无效")
                        expect_name = not expect_name
                    if expect_name:
                        syntax_error("CTE 列定义语法无效")
                    position = columns_end + 1
                if (position >= end or tokens[position].kind != "word"
                        or tokens[position].value.upper() != "AS"):
                    syntax_error("CTE 名称后必须是 AS")
                position += 1
                if (position < end and tokens[position].kind == "word"
                        and tokens[position].value.upper() in {"MATERIALIZED", "NOT"}):
                    syntax_error("MATERIALIZED 选项暂不支持", unsupported=True)
                if position >= end or tokens[position].value != "(":
                    syntax_error("AS 后必须是括号内查询")
                close = matching_close(position, end)
                if position + 1 >= close:
                    syntax_error("CTE 查询不能为空")
                definitions.append((position + 1, close))
                position = close + 1
                if position < end and tokens[position].value == ",":
                    position += 1
                    continue
                break
            if (position >= end or tokens[position].kind != "word"
                    or tokens[position].value.upper() != "SELECT"):
                syntax_error("CTE 后仅支持 SELECT 查询", unsupported=True)
            available = frozenset(set(visible) | declared_names)
            for body_start, body_end in definitions:
                scan_query(body_start, body_end, available, required=True)
            scan_query(position, end, available, required=True)
            return

        if first.kind != "word" or first.value.upper() != "SELECT":
            if required:
                syntax_error("CTE 内容必须是 SELECT 查询", unsupported=True)
            return

        index = start
        while index < end:
            token = tokens[index]
            if (token.kind == "word"
                    and token.value.upper() in {"FROM", "JOIN"}
                    and index + 1 < end):
                item = index + 1
                while item < end:
                    relation = tokens[item]
                    if (relation.kind in {"word", "identifier"}
                            and relation.value.casefold() in visible
                            and not (item + 1 < end
                                     and tokens[item + 1].value == ".")):
                        cte_references.add(item)
                    after = _skip_relation_item(tokens, item, end)
                    if token.value.upper() == "JOIN" and item == index + 1:
                        after = _skip_join_condition(tokens, after, end)
                    if after + 1 < end and tokens[after].value == ",":
                        item = after + 1
                        continue
                    break
            if token.value == "(":
                close = matching_close(index, end)
                nested_start = index + 1
                if (nested_start < close and tokens[nested_start].kind == "word"
                        and tokens[nested_start].value.upper() in {"SELECT", "WITH"}):
                    scan_query(nested_start, close, visible)
                index = close + 1
            else:
                index += 1

    outer_with_index = None
    depth = 0
    for index, token in enumerate(tokens):
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth = max(0, depth - 1)
        elif (depth == 0 and token.kind == "word"
              and token.value.upper() == "WITH"):
            outer_with_index = index
            break
    if outer_with_index is not None and (
            outer_with_index == 0
            or (tokens[0].kind == "word" and tokens[0].value.upper() == "INSERT")):
        scan_query(outer_with_index, len(tokens), frozenset(), required=True)
    else:
        scan_query(0, len(tokens), frozenset())
    unparsed_with = next((token for index, token in enumerate(tokens)
                          if token.kind == "word" and token.value.upper() == "WITH"
                          and index not in parsed_with), None)
    if unparsed_with is not None:
        syntax_error("WITH 必须开始一条查询")
    return cte_references


def _main_select_after_with(tokens: list[_Token], with_index: int) -> int | None:
    """Return the main SELECT after a validated top-level WITH clause."""
    position = with_index + 1
    if (position < len(tokens) and tokens[position].kind == "word"
            and tokens[position].value.upper() == "RECURSIVE"):
        position += 1
    while position < len(tokens):
        if tokens[position].kind not in {"word", "identifier"}:
            return None
        position += 1
        if position < len(tokens) and tokens[position].value == "(":
            depth = 1
            position += 1
            while position < len(tokens) and depth:
                if tokens[position].value == "(":
                    depth += 1
                elif tokens[position].value == ")":
                    depth -= 1
                position += 1
            if depth:
                return None
        if (position >= len(tokens) or tokens[position].kind != "word"
                or tokens[position].value.upper() != "AS"):
            return None
        position += 1
        if position >= len(tokens) or tokens[position].value != "(":
            return None
        depth = 1
        position += 1
        while position < len(tokens) and depth:
            if tokens[position].value == "(":
                depth += 1
            elif tokens[position].value == ")":
                depth -= 1
            position += 1
        if depth:
            return None
        if position < len(tokens) and tokens[position].value == ",":
            position += 1
            continue
        if (position < len(tokens) and tokens[position].kind == "word"
                and tokens[position].value.upper() == "SELECT"):
            return position
        return None
    return None


def _validate_select_subset(head: str, tokens: list[_Token],
                            statement: str) -> None:
    if head == "SELECT":
        _validate_window_subset(tokens)
    if head == "SELECT" and any(token.kind == "word" and token.value.upper() == "WITH"
                                 for token in tokens):
        _cte_relation_indexes(statement, tokens)
    if head == "SELECT":
        _validate_set_operations(tokens)


def _validate_set_operations(tokens: list[_Token]) -> None:
    operators_by_scope: dict[int, set[str]] = {}
    scopes = [0]
    next_scope = 1
    for index, token in enumerate(tokens):
        if token.value == "(":
            scopes.append(next_scope)
            next_scope += 1
            continue
        if token.value == ")":
            if len(scopes) > 1:
                scopes.pop()
            continue
        if token.kind != "word":
            continue
        keyword = token.value.upper()
        if keyword == "GROUPING" and index + 1 < len(tokens):
            following = tokens[index + 1]
            if following.kind == "word" and following.value.upper() == "SETS":
                raise DorisError("DorisCompat v1 不支持 GROUPING SETS",
                                 code=1235, sqlstate="42000")
        if keyword not in {"UNION", "INTERSECT", "EXCEPT"}:
            continue
        operators_by_scope.setdefault(scopes[-1], set()).add(keyword)
        if index + 1 < len(tokens) and tokens[index + 1].kind == "word":
            modifier = tokens[index + 1].value.upper()
            if keyword in {"INTERSECT", "EXCEPT"} and modifier == "ALL":
                raise DorisError(f"DorisCompat v1 不支持 {keyword} ALL",
                                 code=1235, sqlstate="42000")
    for operators in operators_by_scope.values():
        if "INTERSECT" in operators and operators & {"UNION", "EXCEPT"}:
            raise DorisError(
                "DorisCompat v1 不支持混合 INTERSECT 与 UNION/EXCEPT；"
                "请拆分为嵌套查询",
                code=1235, sqlstate="42000")


def _validate_window_subset(tokens: list[_Token]) -> None:
    """Allow ROW_NUMBER, DENSE_RANK, and FIRST_VALUE with ordered windows."""
    def matching_close(open_index: int) -> int | None:
        depth = 0
        for candidate in range(open_index, len(tokens)):
            if tokens[candidate].value == "(":
                depth += 1
            elif tokens[candidate].value == ")":
                depth -= 1
                if depth == 0:
                    return candidate
        return None

    def matching_open(close_index: int) -> int | None:
        depth = 0
        for candidate in range(close_index, -1, -1):
            if tokens[candidate].value == ")":
                depth += 1
            elif tokens[candidate].value == "(":
                depth -= 1
                if depth == 0:
                    return candidate
        return None

    def has_single_argument(open_index: int, close_index: int) -> bool:
        inner = tokens[open_index + 1:close_index]
        if not inner:
            return False
        depth = 0
        for token in inner:
            if token.value == "(":
                depth += 1
            elif token.value == ")":
                depth -= 1
            elif token.value == "," and depth == 0:
                return False
        return True

    for index, token in enumerate(tokens):
        if token.kind != "word" or index + 1 >= len(tokens) or tokens[index + 1].value != "(":
            continue
        name = token.value.upper()
        if name in {"ROW_NUMBER", "DENSE_RANK"}:
            if (index + 3 >= len(tokens) or tokens[index + 2].value != ")"
                    or tokens[index + 3].kind != "word"
                    or tokens[index + 3].value.upper() != "OVER"):
                raise DorisError(
                    f"DorisCompat v1 仅支持 {name}() OVER (...)",
                    code=1235, sqlstate="42000")
        elif name == "FIRST_VALUE":
            close = matching_close(index + 1)
            if close is None:
                raise DorisError("窗口函数括号不匹配", code=1064, sqlstate="42000")
            if (close + 1 >= len(tokens) or tokens[close + 1].kind != "word"
                    or tokens[close + 1].value.upper() != "OVER"):
                raise DorisError(
                    "DorisCompat v1 仅支持 FIRST_VALUE(<expr>) OVER (...)",
                    code=1235, sqlstate="42000")
            if not has_single_argument(index + 1, close):
                raise DorisError(
                    "DorisCompat v1 的 FIRST_VALUE() 仅支持单个非空参数",
                    code=1235, sqlstate="42000")

    windows = [index for index, token in enumerate(tokens)
               if token.kind == "word" and token.value.upper() == "OVER"]
    for index in windows:
        if index < 3 or tokens[index - 1].value != ")":
            raise DorisError(
                "DorisCompat v1 仅支持 ROW_NUMBER()、DENSE_RANK()、FIRST_VALUE() 窗口函数",
                code=1235, sqlstate="42000")
        open_index = matching_open(index - 1)
        if open_index is None or open_index < 1 or tokens[open_index - 1].kind != "word":
            raise DorisError(
                "DorisCompat v1 仅支持 ROW_NUMBER()、DENSE_RANK()、FIRST_VALUE() 窗口函数",
                code=1235, sqlstate="42000")
        fn_name = tokens[open_index - 1].value.upper()
        if fn_name not in {"ROW_NUMBER", "DENSE_RANK", "FIRST_VALUE"}:
            raise DorisError(
                "DorisCompat v1 仅支持 ROW_NUMBER()、DENSE_RANK()、FIRST_VALUE() 窗口函数",
                code=1235, sqlstate="42000")
        if fn_name in {"ROW_NUMBER", "DENSE_RANK"} and open_index + 1 != index - 1:
            raise DorisError(
                f"DorisCompat v1 仅支持无参数 {fn_name}() OVER (...)",
                code=1235, sqlstate="42000")
        if fn_name == "FIRST_VALUE" and not has_single_argument(open_index, index - 1):
            raise DorisError(
                "DorisCompat v1 的 FIRST_VALUE() 仅支持单个非空参数",
                code=1235, sqlstate="42000")
        if index + 1 >= len(tokens) or tokens[index + 1].value != "(":
            raise DorisError("窗口定义必须使用括号", code=1235,
                             sqlstate="42000")
        close = matching_close(index + 1)
        if close is None:
            raise DorisError("窗口定义括号不匹配", code=1064,
                             sqlstate="42000")
        specification = tokens[index + 2:close]
        if any(token.kind == "word" and token.value.upper() in {
                "ROWS", "RANGE", "GROUPS", "EXCLUDE"}
               for token in specification):
            raise DorisError("DorisCompat v1 暂不支持窗口 frame", code=1235,
                             sqlstate="42000")
        depth = 0
        partition_index = None
        order_index = None
        for offset, token in enumerate(specification):
            if token.value == "(":
                depth += 1
            elif token.value == ")":
                depth -= 1
            elif depth == 0 and token.kind == "word":
                keyword = token.value.upper()
                if keyword == "PARTITION":
                    partition_index = offset
                elif keyword == "ORDER":
                    order_index = offset
        valid_partition = (partition_index is None or
                           partition_index + 1 < len(specification)
                           and specification[partition_index + 1].kind == "word"
                           and specification[partition_index + 1].value.upper() == "BY")
        valid_order = (order_index is not None
                       and order_index + 1 < len(specification)
                       and specification[order_index + 1].kind == "word"
                       and specification[order_index + 1].value.upper() == "BY")
        if (not valid_order or not valid_partition
                or partition_index is not None and partition_index > order_index):
            raise DorisError(
                f"{fn_name} 窗口仅支持可选 PARTITION BY 和必需 ORDER BY",
                code=1235, sqlstate="42000")


def normalize_statement(statement: str) -> str:
    """Normalize leading Doris-compatible SQL trivia and non-comment dash runs."""
    text = _separate_noncomment_dashes(statement.strip())
    text = text[_skip_sql_trivia(text, 0):]
    if text.endswith(";"):
        text = text[:-1].rstrip()
    return text


def execute(session: DorisSession, statement: str, *,
            max_rows: int | None = None,
            max_bytes: int | None = None,
            parameters: Sequence | None = None) -> Result:
    text = normalize_statement(statement)
    if not text:
        raise DorisError("空 SQL 语句", code=1064, sqlstate="42000")
    tokens = _tokens(text)
    if any(token.kind == "symbol" and token.value == ";" for token in tokens):
        raise DorisError("一次只支持一条 SQL 语句", code=1064, sqlstate="42000")
    if not tokens or tokens[0].kind != "word":
        raise DorisError("无法解析 SQL 语句", code=1064, sqlstate="42000")

    head = first_keyword(text)
    if head != "SELECT" and re.search(r"(?i)\bmemory_block\s*\(", text):
        raise DorisError("memory_block 是只读表值关系", code=1044, sqlstate="HY000")
    second = tokens[1].value.upper() if len(tokens) > 1 and tokens[1].kind == "word" else ""
    _validate_select_subset(head, tokens, text)
    if head in {"INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "TRUNCATE"}:
        _reject_external_write(session, text)
    if head == "CREATE" and second == "CATALOG":
        return _run_ddl(session, lambda: _create_catalog(session, text, tokens))
    if head == "DROP" and second == "CATALOG":
        return _run_ddl(session, lambda: _drop_catalog(session, tokens))
    if head == "CREATE" and second == "DATABASE":
        return _run_ddl(session, lambda: _create_database(session, text))
    if head == "DROP" and second == "DATABASE":
        return _run_ddl(session, lambda: _drop_database(session, text))
    if head == "USE":
        return _use_database(session, text)
    if head == "SHOW":
        if re.fullmatch(r"(?is)SHOW\s+BACKENDS", text):
            return _show_backends(session)
        if re.match(r"(?is)^SHOW\s+CATALOGS\b", text):
            match = re.match(r"(?is)^SHOW\s+CATALOGS\b", text)
            assert match is not None
            pattern = _show_like_pattern(text[match.end():])
            if pattern is None and _skip_sql_trivia(text, match.end()) < len(text):
                raise DorisError("SHOW CATALOGS 仅支持 LIKE 字符串模式", code=1235,
                                 sqlstate="42000")
            return _show_catalogs(session, pattern)
        if re.match(r"(?is)^SHOW\s+CREATE\s+CATALOG\b", text):
            return _show_create_catalog(session, tokens)
        if re.match(r"(?is)^SHOW\s+DATABASES\b", text):
            match = re.match(r"(?is)^SHOW\s+DATABASES\b", text)
            assert match is not None
            pattern = _show_like_pattern(text[match.end():])
            if pattern is None and _skip_sql_trivia(text, match.end()) < len(text):
                raise DorisError("SHOW DATABASES 仅支持 LIKE 字符串模式", code=1235,
                                 sqlstate="42000")
            names = session.iter_databases()
            if pattern is not None:
                matches = _like_matcher(pattern)
                names = (name for name in names if matches(name))
            return _named_result("Database", names, max_rows, max_bytes)
        if re.match(r"(?is)^SHOW\s+FULL\s+TABLES\b", text):
            return _show_tables(session, text, full=True, max_rows=max_rows,
                                max_bytes=max_bytes)
        if re.match(r"(?is)^SHOW\s+TABLES\b", text):
            return _show_tables(session, text, max_rows=max_rows,
                                max_bytes=max_bytes)
        if re.match(r"(?is)^SHOW\s+TABLE\s+STATUS\b", text):
            return _show_table_status(session, text, max_rows=max_rows,
                                      max_bytes=max_bytes)
        if re.match(r"(?is)^SHOW\s+(?:INDEX|INDEXES|KEYS)\b", text):
            return _show_indexes(session, text, max_rows=max_rows,
                                 max_bytes=max_bytes)
        if re.match(r"(?is)^SHOW\s+(?:FULL\s+)?(?:COLUMNS|FIELDS)\b", text):
            return _show_columns(session, text)
        if re.match(r"(?is)^SHOW\s+CREATE\s+TABLE\b", text):
            return _show_create_table(session, text)
    if head in {"DESC", "DESCRIBE"}:
        return _show_columns(session, text)
    if head == "SET":
        if any(token.value == "@" for token in tokens):
            raise DorisError("DorisCompat v1 不支持设置 MySQL 服务器变量", code=1235,
                             sqlstate="42000")
        charset_name = r"(?:[A-Za-z0-9_]+|'[A-Za-z0-9_]+'|\"[A-Za-z0-9_]+\")"
        if re.fullmatch(
                rf"(?ais)SET\s+(?:NAMES|CHARACTER\s+SET)\s+{charset_name}"
                rf"(?:\s+COLLATE\s+{charset_name})?", text):
            return Result([], [])
        autocommit = re.fullmatch(
            r"(?is)SET\s+(?:SESSION\s+)?AUTOCOMMIT\s*=\s*([01])", text)
        if autocommit:
            session.set_autocommit(autocommit.group(1) == "1")
            return Result([], [])
        raise DorisError(f"DorisCompat v1 暂不支持设置：{text}", code=1235,
                         sqlstate="42000")
    if head == "CREATE" and second == "TABLE":
        return _run_ddl(
            session, lambda: _create_table(session, text, parameters=parameters))
    if head == "DROP" and second == "TABLE":
        return _run_ddl(session, lambda: _drop_table(session, text))
    if head == "TRUNCATE":
        return _run_ddl(session, lambda: _truncate_table(session, text))
    if head == "ALTER" and second == "SYSTEM":
        return _alter_system(session, text)
    if head == "ADMIN":
        return _admin_command(tokens)
    if head == "REFRESH" and second == "CATALOG":
        return _refresh_catalog(session, tokens)
    if head == "SWITCH":
        raise DorisError("DorisCompat v1 暂不支持 SWITCH catalog", code=1235,
                         sqlstate="42000")
    if head == "ALTER" and second == "TABLE":
        return _run_ddl(session, lambda: _alter_table(session, text))
    if head == "BEGIN" and re.fullmatch(r"(?is)BEGIN(?:\s+WORK)?", text):
        session.begin()
        return Result([], [])
    if head == "START" and re.fullmatch(
            r"(?is)START\s+TRANSACTION", text):
        session.begin()
        return Result([], [])
    if head == "COMMIT" and re.fullmatch(r"(?is)COMMIT(?:\s+WORK)?", text):
        session.commit()
        return Result([], [])
    if head == "ROLLBACK" and re.fullmatch(r"(?is)ROLLBACK(?:\s+WORK)?", text):
        session.rollback()
        return Result([], [])
    if head == "SELECT":
        session.begin_if_needed()
        references_information_schema = any(
            token.kind in {"word", "identifier"}
            and token.value.casefold() == INFORMATION_SCHEMA
            and index > 0 and tokens[index - 1].kind == "word"
            and tokens[index - 1].value.upper() in {"FROM", "JOIN"}
            for index, token in enumerate(tokens))
        if (session.database and session.database.casefold() == INFORMATION_SCHEMA
                or references_information_schema):
            try:
                session.refresh_information_schema()
            except sqlite3.Error as exc:
                if "interrupted" in str(exc).lower():
                    raise DorisError("查询超过时间限制", code=3024) from None
                raise DorisError(str(exc), code=1105) from None
        return _execute_sqlite(session, text, max_rows=max_rows,
                               max_bytes=max_bytes, parameters=parameters)
    if head == "UPDATE":
        _update_statement_details(session, text)
        session.begin_if_needed()
        return _execute_sqlite(session, text, parameters=parameters)
    if head == "DELETE":
        _delete_statement_details(session, text)
        session.begin_if_needed()
        return _execute_sqlite(session, text, parameters=parameters)
    if head == "INSERT":
        overwrite = _parse_insert_overwrite(text)
        if overwrite is not None:
            session.begin_if_needed(immediate=True)
            return _insert_overwrite(session, overwrite, parameters=parameters)
        if any(token.kind == "word" and token.value.upper() == "RETURNING"
               for token in tokens):
            raise DorisError("DorisCompat v1 不支持 INSERT RETURNING",
                             code=1235, sqlstate="42000")
        _reject_sqlite_insert_conflict_syntax(tokens)
        text = _unwrap_parenthesized_insert_query(text)
        auto_target = _auto_increment_insert_target(session, text)
        session.begin_if_needed(immediate=auto_target is not None)
        return _execute_sqlite(session, text, parameters=parameters)
    raise DorisError(f"DorisCompat v1 暂不支持语句：{head}", code=1235,
                     sqlstate="42000")


def _ctas_as_token_index(tokens: list[_Token]) -> int | None:
    if (len(tokens) < 4
            or tokens[0].kind != "word" or tokens[0].value.upper() != "CREATE"
            or tokens[1].kind != "word" or tokens[1].value.upper() != "TABLE"):
        return None
    position = 2
    if (position + 2 < len(tokens)
            and tokens[position].kind == "word" and tokens[position].value.upper() == "IF"
            and tokens[position + 1].kind == "word" and tokens[position + 1].value.upper() == "NOT"
            and tokens[position + 2].kind == "word" and tokens[position + 2].value.upper() == "EXISTS"):
        position += 3
    if position >= len(tokens) or tokens[position].kind not in {"word", "identifier"}:
        return None
    position += 1
    while (position + 1 < len(tokens)
           and tokens[position].kind == "symbol" and tokens[position].value == "."
           and tokens[position + 1].kind in {"word", "identifier"}):
        position += 2
    if position < len(tokens) and tokens[position].kind == "symbol" and tokens[position].value == "(":
        return None
    depth = 0
    for index in range(position, len(tokens) - 1):
        token = tokens[index]
        if token.kind == "symbol" and token.value == "(":
            depth += 1
        elif token.kind == "symbol" and token.value == ")":
            depth = max(0, depth - 1)
        elif (depth == 0 and token.kind == "word" and token.value.upper() == "AS"
              and tokens[index + 1].kind == "word"
              and tokens[index + 1].value.upper() in {"SELECT", "WITH"}):
            return index
    return None


def _reject_external_write(session: DorisSession, statement: str) -> None:
    """Reject DML/DDL targeting or writing an allowlisted three-part snapshot relation."""
    tokens = _tokens(statement)
    as_index = _ctas_as_token_index(tokens)
    scan_tokens = tokens if as_index is None else tokens[:as_index]
    for index in range(len(scan_tokens) - 4):
        if (scan_tokens[index].kind in {"word", "identifier"}
                and scan_tokens[index + 1].value == "."
                and scan_tokens[index + 2].kind in {"word", "identifier"}
                and scan_tokens[index + 3].value == "."
                and scan_tokens[index + 4].kind in {"word", "identifier"}
                and session.is_external_catalog(scan_tokens[index].value)):
            label = "只读快照外部表" if has_snapshot_catalog(session.conn, scan_tokens[index].value) else "只读外部表"
            raise DorisError(f"{label}不支持写入或 DDL", code=1044, sqlstate="HY000")


def _reject_sqlite_insert_conflict_syntax(tokens: list[_Token]) -> None:
    if (len(tokens) >= 3
            and tokens[1].kind == "word" and tokens[1].value.upper() == "OR"
            and tokens[2].kind == "word"
            and tokens[2].value.upper() in {
                "ROLLBACK", "ABORT", "FAIL", "IGNORE", "REPLACE"}):
        raise DorisError("DorisCompat v1 不支持 SQLite 冲突处理或 UPSERT 语法",
                         code=1235, sqlstate="42000")
    if any(
            token.kind == "word" and token.value.upper() == "ON"
            and index + 1 < len(tokens)
            and tokens[index + 1].kind == "word"
            and tokens[index + 1].value.upper() == "CONFLICT"
            for index, token in enumerate(tokens)):
        raise DorisError("DorisCompat v1 不支持 SQLite 冲突处理或 UPSERT 语法",
                         code=1235, sqlstate="42000")


def _run_ddl(session: DorisSession, action) -> Result:
    """Execute DDL with MySQL/Doris implicit commit semantics."""
    session.begin_ddl()
    try:
        result = action()
    except BaseException:
        if session.in_transaction:
            session.rollback()
        raise
    session.commit()
    return result


def _create_database(session: DorisSession, statement: str) -> Result:
    match = re.match(r"(?is)^CREATE\s+DATABASE\s+(IF\s+NOT\s+EXISTS\s+)?", statement)
    if not match:
        raise DorisError("CREATE DATABASE 语法错误", code=1064, sqlstate="42000")
    database, end = _read_identifier(statement, match.end())
    if statement[end:].strip():
        raise DorisError("CREATE DATABASE 后有不支持的选项", code=1235,
                         sqlstate="42000")
    if database.casefold() == INFORMATION_SCHEMA:
        raise DorisError("information_schema 是只读系统数据库", code=1044,
                         sqlstate="42000")
    try:
        created = session.catalog.create_database(
            database, if_not_exists=bool(match.group(1)))
    except CatalogError as exc:
        raise DorisError(str(exc), code=1007, sqlstate="HY000") from None
    return Result([], [], affected_rows=1 if created else 0)


def _drop_database(session: DorisSession, statement: str) -> Result:
    match = re.match(r"(?is)^DROP\s+DATABASE\s+(IF\s+EXISTS\s+)?", statement)
    if not match:
        raise DorisError("DROP DATABASE 语法错误", code=1064, sqlstate="42000")
    database, end = _read_identifier(statement, match.end())
    if statement[end:].strip():
        raise DorisError("DROP DATABASE 后有不支持的选项", code=1235,
                         sqlstate="42000")
    if database.casefold() == INFORMATION_SCHEMA:
        raise DorisError("information_schema 是只读系统数据库", code=1044,
                         sqlstate="42000")
    savepoint = "doris_drop_database_physical"
    session.conn.execute(f"SAVEPOINT {savepoint}")
    try:
        existed = session.catalog.has_database(database)

        def drop_physical(table_name: str) -> None:
            session.conn.execute(f"DROP TABLE IF EXISTS {_quote(table_name)}")

        session.catalog.drop_database(
            database, if_exists=bool(match.group(1)),
            drop_physical=drop_physical)
        session.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except CatalogError as exc:
        session.conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
        session.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise DorisError(str(exc), code=1049, sqlstate="42000") from None
    except sqlite3.Error as exc:
        session.conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
        session.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise DorisError(str(exc), code=1105) from None
    if session.database == database:
        session.database = None
    return Result([], [], affected_rows=1 if existed else 0)


def _use_database(session: DorisSession, statement: str) -> Result:
    match = re.match(r"(?is)^USE\s+", statement)
    database, end = _read_identifier(statement, match.end())
    if statement[end:].strip():
        raise DorisError("USE 后有多余内容", code=1064, sqlstate="42000")
    session.use_database(database)
    return Result([], [])


def _named_result(name: str, values, max_rows: int | None,
                  max_bytes: int | None) -> Result:
    rows = []
    size = 0
    for value in values:
        row_size = _value_size(value)
        if ((max_rows is not None and len(rows) >= max_rows)
                or (max_bytes is not None and size + row_size > max_bytes)):
            return Result([name], rows, truncated=True)
        rows.append((value,))
        size += row_size
    return Result([name], rows)


def _show_backends(session: DorisSession) -> Result:
    """Return the one virtual local backend; no BE process is actually launched."""
    host, be_port = session.local_backend
    columns = [
        "BackendId", "Cluster", "IP", "HeartbeatPort", "BePort", "HttpPort",
        "BrpcPort", "ArrowFlightSqlPort", "LastStartTime", "LastHeartbeat", "Alive",
        "SystemDecommissioned", "ClusterDecommissioned", "TabletNum", "DataUsedCapacity",
        "AvailCapacity", "TotalCapacity", "UsedPct", "MaxDiskUsedPct", "RemoteUsedCapacity",
        "Tag", "ErrMsg", "Version", "Status", "HeartbeatFailureCounter", "NodeRole",
    ]
    row = (1, "default_cluster", host, be_port, be_port, 8040, -1, -1, None, None,
           "true", "false", "false", 0, "0.000", "0.000", "0.000", "0.00 %", "0.00 %",
           "0.000", '{"location":"default"}', "", "DorisCompat-v1", "{\"local\":true}",
           0, "MIX")
    return Result(columns, [row], column_types=["VARCHAR"] * len(columns))


def _alter_system(session: DorisSession, statement: str) -> Result:
    """Accept only the configured loopback backend registration as a no-op."""
    match = re.fullmatch(r"(?is)ALTER\s+SYSTEM\s+ADD\s+BACKEND\s+(['\"])([^'\"]+)\1", statement)
    if match is None:
        raise DorisError(
            "DorisCompat v1 仅支持 ALTER SYSTEM ADD BACKEND '<local-host>:<port>'",
            code=1235, sqlstate="42000")
    address = match.group(2)
    host, separator, raw_port = address.rpartition(":")
    if not separator or not host or not raw_port.isascii() or not raw_port.isdigit():
        raise DorisError("BACKEND 地址必须是 host:port", code=1235, sqlstate="42000")
    if raw_port.startswith("0") or not 1 <= int(raw_port) <= 65535:
        raise DorisError("BACKEND 端口必须是 1 到 65535", code=1235, sqlstate="42000")
    configured_host, configured_port = session.local_backend
    local_hosts = {"localhost", "127.0.0.1", "::1", "[::1]", configured_host.casefold()}
    if host.casefold() not in local_hosts or int(raw_port) != configured_port:
        raise DorisError(
            "DorisCompat v1 只允许配置的本地虚拟 BACKEND；不会注册远程 BE",
            code=1235, sqlstate="42000")
    return Result([], [])


_ALLOWED_CATALOG_PROPERTIES = frozenset({
    "type", "user", "password", "jdbc_url", "driver_url", "driver_class",
})


def _parse_catalog_properties(tokens: list[_Token], start: int) -> dict[str, str]:
    """Parse PROPERTIES ('k' = 'v', ...) from tokens without echoing values on error."""
    if (start >= len(tokens) or tokens[start].kind != "word"
            or tokens[start].value.upper() != "PROPERTIES"):
        raise DorisError("CREATE CATALOG 缺少 PROPERTIES (...) 子句",
                         code=1064, sqlstate="42000")
    pos = start + 1
    if pos >= len(tokens) or tokens[pos].kind != "symbol" or tokens[pos].value != "(":
        raise DorisError("CREATE CATALOG PROPERTIES 缺少左括号",
                         code=1064, sqlstate="42000")
    pos += 1
    properties: dict[str, str] = {}
    while pos < len(tokens):
        if tokens[pos].kind == "symbol" and tokens[pos].value == ")":
            if pos != len(tokens) - 1:
                raise DorisError("CREATE CATALOG PROPERTIES 后有不支持的内容",
                                 code=1235, sqlstate="42000")
            if not properties:
                raise DorisError("CREATE CATALOG PROPERTIES 不能为空",
                                 code=1064, sqlstate="42000")
            return properties
        if (pos + 2 >= len(tokens)
                or tokens[pos].kind != "string"
                or tokens[pos + 1].kind != "symbol" or tokens[pos + 1].value != "="
                or tokens[pos + 2].kind != "string"):
            raise DorisError("CREATE CATALOG 属性必须是字符串键值对",
                             code=1064, sqlstate="42000")
        key = tokens[pos].value.casefold()
        value = tokens[pos + 2].value
        if key in properties:
            raise DorisError(f"CREATE CATALOG 属性重复：{key}",
                             code=1064, sqlstate="42000")
        properties[key] = value
        pos += 3
        if pos < len(tokens) and tokens[pos].kind == "symbol" and tokens[pos].value == ",":
            pos += 1
            if pos < len(tokens) and tokens[pos].kind == "symbol" and tokens[pos].value == ")":
                raise DorisError("CREATE CATALOG PROPERTIES 不能有尾逗号",
                                 code=1064, sqlstate="42000")
        elif pos >= len(tokens) or tokens[pos].kind != "symbol" or tokens[pos].value != ")":
            raise DorisError("CREATE CATALOG PROPERTIES 语法错误",
                             code=1064, sqlstate="42000")
    raise DorisError("CREATE CATALOG PROPERTIES 缺少右括号",
                     code=1064, sqlstate="42000")


def _sanitize_driver_url(value: str) -> str:
    """Keep only scheme://host[:port]/path for display; never fetch or store secrets."""
    try:
        from urllib.parse import urlsplit
        parsed = urlsplit(value)
        if not parsed.scheme or not parsed.netloc:
            return "***"
        host = parsed.hostname or ""
        if parsed.port is not None:
            host = f"[{host}]:{parsed.port}" if ":" in host else f"{host}:{parsed.port}"
        elif ":" in host:
            host = f"[{host}]"
        return f"{parsed.scheme}://{host}{parsed.path}"
    except ValueError:
        return "***"


def _create_catalog(session: DorisSession, text: str, tokens: list[_Token]) -> Result:
    pos = 2
    if_not_exists = False
    if (pos + 2 < len(tokens)
            and tokens[pos].kind == "word" and tokens[pos].value.upper() == "IF"
            and tokens[pos + 1].kind == "word" and tokens[pos + 1].value.upper() == "NOT"
            and tokens[pos + 2].kind == "word" and tokens[pos + 2].value.upper() == "EXISTS"):
        if_not_exists = True
        pos += 3
    if pos >= len(tokens) or tokens[pos].kind not in {"word", "identifier"}:
        raise DorisError("CREATE CATALOG 缺少目录名", code=1064, sqlstate="42000")
    name = tokens[pos].value
    if len(name.encode("utf-8")) > MAX_IDENTIFIER_BYTES:
        raise DorisError("标识符超过 DorisCompat v1 的 256 字节限制",
                         code=1059, sqlstate="42000")
    pos += 1
    properties = _parse_catalog_properties(tokens, pos)
    unknown = sorted(set(properties) - _ALLOWED_CATALOG_PROPERTIES)
    if unknown:
        raise DorisError(
            f"CREATE CATALOG 不支持属性：{', '.join(unknown)}",
            code=1235, sqlstate="42000")
    catalog_type = properties.get("type", "").casefold()
    if catalog_type != "jdbc":
        raise DorisError("DorisCompat v1 仅支持 type='jdbc' 的 PostgreSQL Catalog",
                         code=1235, sqlstate="42000")
    driver_class = properties.get("driver_class")
    if driver_class is not None and driver_class != "org.postgresql.Driver":
        raise DorisError("DorisCompat v1 仅支持 org.postgresql.Driver",
                         code=1235, sqlstate="42000")
    if "user" not in properties or not properties["user"]:
        raise DorisError("CREATE CATALOG 缺少 user 属性", code=1064, sqlstate="42000")
    if "password" not in properties:
        raise DorisError("CREATE CATALOG 缺少 password 属性", code=1064, sqlstate="42000")
    if "jdbc_url" not in properties:
        raise DorisError("CREATE CATALOG 缺少 jdbc_url 属性", code=1064, sqlstate="42000")
    password = properties["password"]
    try:
        host, port, database, clean_url = parse_jdbc_pg_url(properties["jdbc_url"])
    except ExternalCatalogError as exc:
        raise DorisError(redact_secrets(str(exc), (password,)),
                         code=1235, sqlstate="42000") from None
    if name.casefold() == "internal":
        raise DorisError("不能创建保留目录 internal", code=1235, sqlstate="42000")
    if has_snapshot_catalog(session.conn, name):
        if if_not_exists:
            return Result([], [])
        raise DorisError(f"Catalog 已存在：{name}", code=1105, sqlstate="HY000")
    existing = get_live_catalog(session.conn, name)
    if existing is not None:
        if if_not_exists:
            if (session.catalog_secrets.get(existing["name"]) is None
                    and existing["host"].casefold() == host.casefold()
                    and existing["port"] == port
                    and existing["database"] == database
                    and existing["user"] == properties["user"]):
                session.catalog_secrets.set(existing["name"], password)
            return Result([], [])
        raise DorisError(f"Catalog 已存在：{name}", code=1105, sqlstate="HY000")
    if not is_pg_host_allowed(host, session.allowed_pg_hosts):
        raise DorisError(
            redact_secrets(f"不允许连接 PostgreSQL 主机：{host}", (password,)),
            code=1235, sqlstate="42000")
    safe_props = {
        "type": "jdbc",
        "user": properties["user"],
        "password": "***",
        "jdbc_url": clean_url,
    }
    if driver_class is not None:
        safe_props["driver_class"] = driver_class
    if "driver_url" in properties:
        safe_props["driver_url"] = _sanitize_driver_url(properties["driver_url"])
    create_sql = format_redacted_create_catalog(name, redact_properties(safe_props))
    save_live_catalog(
        session.conn,
        name=name,
        catalog_type="jdbc",
        host=host,
        port=port,
        database=database,
        user=properties["user"],
        driver_class=driver_class,
        redacted_properties=safe_props,
        create_sql=create_sql,
    )
    session.catalog_secrets.set(name, password)
    session.invalidate_live_catalog(name)
    return Result([], [])


def _drop_catalog(session: DorisSession, tokens: list[_Token]) -> Result:
    pos = 2
    if_exists = False
    if (pos + 1 < len(tokens)
            and tokens[pos].kind == "word" and tokens[pos].value.upper() == "IF"
            and tokens[pos + 1].kind == "word" and tokens[pos + 1].value.upper() == "EXISTS"):
        if_exists = True
        pos += 2
    if pos != len(tokens) - 1 or tokens[pos].kind not in {"word", "identifier"}:
        raise DorisError("DROP CATALOG 语法错误", code=1064, sqlstate="42000")
    name = tokens[pos].value
    if name.casefold() == "internal":
        raise DorisError("不能删除保留目录 internal", code=1235, sqlstate="42000")
    if has_snapshot_catalog(session.conn, name):
        raise DorisError("不能删除启动配置导入的本地快照 Catalog",
                         code=1235, sqlstate="42000")
    deleted = delete_live_catalog(session.conn, name)
    if not deleted and not if_exists:
        raise DorisError(f"Catalog 不存在：{name}", code=1105, sqlstate="HY000")
    session.catalog_secrets.delete(name)
    session.invalidate_live_catalog(name)
    return Result([], [])


def _show_catalogs(session: DorisSession, pattern: str | None) -> Result:
    columns = [
        "CatalogId", "CatalogName", "Type", "IsCurrent",
        "CreateTime", "LastUpdateTime", "Comment",
    ]
    rows: list[tuple] = [
        (0, "internal", "internal", "Yes", None, None, "DorisCompat local catalog"),
    ]
    next_id = 1
    seen = {"internal"}
    for snapshot_name in list_snapshot_catalog_names(session.conn):
        rows.append((
            next_id, snapshot_name, "local_snapshot", "No", None, None,
            "local JSONL snapshot catalog (read-only)",
        ))
        seen.add(snapshot_name.casefold())
        next_id += 1
    for live in list_live_catalogs(session.conn):
        if live["name"].casefold() in seen:
            continue
        comment = (
            "PostgreSQL catalog (read-only; credentials loaded)"
            if session.catalog_secrets.get(live["name"]) is not None
            else "PostgreSQL catalog (read-only; credentials not loaded in memory)"
        )
        rows.append((next_id, live["name"], "jdbc", "No", None, None, comment))
        next_id += 1
    if pattern is not None:
        matches = _like_matcher(pattern)
        rows = [row for row in rows if matches(str(row[1]))]
    return Result(columns, rows, column_types=["BIGINT", *(["VARCHAR"] * (len(columns) - 1))])


def _show_create_catalog(session: DorisSession, tokens: list[_Token]) -> Result:
    if len(tokens) != 4 or tokens[3].kind not in {"word", "identifier"}:
        raise DorisError("SHOW CREATE CATALOG 语法错误", code=1064, sqlstate="42000")
    name = tokens[3].value
    if name.casefold() == "internal":
        raise DorisError("DorisCompat v1 不支持 SHOW CREATE CATALOG internal",
                         code=1235, sqlstate="42000")
    if has_snapshot_catalog(session.conn, name):
        return Result(
            ["Catalog", "Create Catalog"],
            [(name, f"-- local JSONL snapshot catalog `{name}` (read-only)")],
            column_types=["VARCHAR", "VARCHAR"],
        )
    live = get_live_catalog(session.conn, name)
    if live is None:
        raise DorisError(f"Catalog 不存在：{name}", code=1105, sqlstate="HY000")
    return Result(
        ["Catalog", "Create Catalog"],
        [(live["name"], live["create_sql"])],
        column_types=["VARCHAR", "VARCHAR"],
    )


def _refresh_catalog(session: DorisSession, tokens: list[_Token]) -> Result:
    if len(tokens) != 3 or tokens[2].kind not in {"word", "identifier"}:
        raise DorisError("REFRESH CATALOG 语法错误", code=1064, sqlstate="42000")
    name = tokens[2].value
    if name.casefold() == "internal" or has_snapshot_catalog(session.conn, name):
        raise DorisError("仅支持刷新已注册的实时 PostgreSQL Catalog",
                         code=1235, sqlstate="42000")
    live = get_live_catalog(session.conn, name)
    if live is None:
        raise DorisError(f"Catalog 不存在：{name}", code=1105, sqlstate="HY000")
    if not is_pg_host_allowed(live["host"], session.allowed_pg_hosts):
        raise DorisError(
            f"不允许连接 PostgreSQL 主机：{live['host']}",
            code=1235, sqlstate="42000")
    password = session.catalog_secrets.get(live["name"])
    if password is None:
        raise DorisError(
            f"外部目录凭证未加载到内存：{live['name']}，请重新执行 CREATE CATALOG",
            code=1045, sqlstate="28000")
    try:
        with PgClient(
            live["host"], live["port"], live["database"], live["user"], password,
            timeout=PG_TIMEOUT,
        ) as client:
            client.ping()
    except PgClientError as exc:
        raise DorisError(redact_secrets(str(exc), (password,)),
                         code=1105, sqlstate="HY000") from None
    session.invalidate_live_catalog(live["name"])
    return Result([], [])


def _admin_command(tokens: list[_Token]) -> Result:
    """Accept only force_olap_table_replication_num='1' as a local single-node no-op."""
    if (len(tokens) == 9
            and tokens[1].kind == "word" and tokens[1].value.upper() == "SET"
            and tokens[2].kind == "word" and tokens[2].value.upper() == "FRONTEND"
            and tokens[3].kind == "word" and tokens[3].value.upper() == "CONFIG"
            and tokens[4].kind == "symbol" and tokens[4].value == "("
            and tokens[5].kind in {"string", "identifier"}
            and tokens[6].kind == "symbol" and tokens[6].value == "="
            and tokens[7].kind in {"string", "identifier"}
            and tokens[8].kind == "symbol" and tokens[8].value == ")"):
        key = tokens[5].value.casefold()
        value = tokens[7].value
        if key == "force_olap_table_replication_num" and value == "1":
            return Result([], [])
        raise DorisError(
            "DorisCompat v1 仅支持单节点 force_olap_table_replication_num = '1'",
            code=1235, sqlstate="42000")
    raise DorisError(
        "DorisCompat v1 不支持分布式 ADMIN 调度或副本管理命令",
        code=1235, sqlstate="42000")


def _show_like_pattern(rest: str) -> str | None:
    position = _skip_sql_trivia(rest, 0)
    if position >= len(rest):
        return None
    match = re.match(r"(?is)^LIKE\b", rest[position:])
    if match is None:
        return None
    tokens = _tokens(rest[position + match.end():])
    if len(tokens) != 1 or tokens[0].kind != "string":
        raise DorisError("SHOW LIKE 仅支持字符串字面量模式", code=1064,
                         sqlstate="42000")
    return tokens[0].value


def _like_matcher(pattern: str):
    expression = [r"\A"]
    minimum_length = 0
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            index += 1
            literal = pattern[index] if index < len(pattern) else "\\"
            expression.append(re.escape(literal))
            minimum_length += 1
        elif char == "%":
            if not expression or expression[-1] != ".*":
                expression.append(".*")
        elif char == "_":
            expression.append(".")
            minimum_length += 1
        else:
            expression.append(re.escape(char))
            minimum_length += 1
        if minimum_length > 256:
            return lambda _value: False
        index += 1
    expression.append(r"\Z")
    # Doris 的 SHOW … LIKE 区分大小写（实测 4.1.5：SHOW DATABASES LIKE
    # 'CS%' 不命中小写库名），因此不使用 re.IGNORECASE。
    compiled = re.compile("".join(expression), re.DOTALL)
    return lambda value: compiled.fullmatch(value) is not None


def _show_target(rest: str, default_database: str | None
                 ) -> tuple[str | None, str | None]:
    position = _skip_sql_trivia(rest, 0)
    database = default_database
    from_match = re.match(r"(?is)^(?:FROM|IN)\b\s*", rest[position:])
    if from_match is not None:
        database, end = _read_identifier(rest, position + from_match.end())
        rest = rest[end:]
    pattern = _show_like_pattern(rest)
    if pattern is None and _skip_sql_trivia(rest, 0) < len(rest):
        raise DorisError("SHOW 表查询仅支持 FROM/IN 和 LIKE", code=1235,
                         sqlstate="42000")
    return database, pattern


def _show_tables(session: DorisSession, statement: str, *, full: bool = False,
                 max_rows: int | None = None,
                 max_bytes: int | None = None) -> Result:
    prefix = (r"(?is)^SHOW\s+FULL\s+TABLES\b" if full
              else r"(?is)^SHOW\s+TABLES\b")
    match = re.match(prefix, statement)
    assert match is not None
    database, pattern = _show_target(statement[match.end():], session.database)
    database = _selected_database(session, database)
    if (database.casefold() != INFORMATION_SCHEMA
            and not session.catalog.has_database(database)):
        raise DorisError(f"未知数据库：{database}", code=1049, sqlstate="42000")
    names = session.iter_table_names(database)
    if pattern is not None:
        matches = _like_matcher(pattern)
        names = (name for name in names if matches(name))
    if not full:
        return _named_result(f"Tables_in_{database}", names, max_rows, max_bytes)
    rows = ((name, "SYSTEM VIEW" if database.casefold() == INFORMATION_SCHEMA
             else "BASE TABLE") for name in names)
    return _bounded_rows_result(
        [f"Tables_in_{database}", "Table_type"], rows,
        ["VARCHAR", "VARCHAR"], max_rows, max_bytes)


def _show_table_status(session: DorisSession, statement: str, *,
                       max_rows: int | None = None,
                       max_bytes: int | None = None) -> Result:
    match = re.match(r"(?is)^SHOW\s+TABLE\s+STATUS\b", statement)
    assert match is not None
    database, pattern = _show_target(statement[match.end():], session.database)
    database = _selected_database(session, database)
    if (database.casefold() != INFORMATION_SCHEMA
            and not session.catalog.has_database(database)):
        raise DorisError(f"未知数据库：{database}", code=1049, sqlstate="42000")
    names = session.iter_table_names(database)
    if pattern is not None:
        matches = _like_matcher(pattern)
        names = (name for name in names if matches(name))

    def rows():
        for name in names:
            record = session.table_record(database, name)
            if record is None:
                continue
            system_view = database.casefold() == INFORMATION_SCHEMA
            auto_column = next((column for column in record["columns"]
                                if column.get("auto_increment")), None)
            next_auto_increment = (
                session.catalog.auto_increment_high_watermark(record["physical"]) + 1
                if auto_column is not None and not system_view else None)
            yield (
                name, "SYSTEM" if system_view else "OLAP", 10, "Dynamic",
                None, None, None, None, None, None, next_auto_increment,
                None, None, None, "utf8mb4_general_ci", None, "",
                _table_comment(record["create_sql"]) or "")

    columns = [
        "Name", "Engine", "Version", "Row_format", "Rows", "Avg_row_length",
        "Data_length", "Max_data_length", "Index_length", "Data_free",
        "Auto_increment", "Create_time", "Update_time", "Check_time",
        "Collation", "Checksum", "Create_options", "Comment"]
    types = [
        "VARCHAR", "VARCHAR", "INT", "VARCHAR", "BIGINT", "BIGINT", "BIGINT",
        "BIGINT", "BIGINT", "BIGINT", "BIGINT", "DATETIME", "DATETIME",
        "DATETIME", "VARCHAR", "BIGINT", "VARCHAR", "VARCHAR"]
    return _bounded_rows_result(columns, rows(), types, max_rows, max_bytes)


def _bounded_rows_result(columns: list[str], rows, column_types: list[str],
                         max_rows: int | None, max_bytes: int | None) -> Result:
    results = []
    size = 0
    truncated = False
    for row in rows:
        row_size = sum(_value_size(value) for value in row)
        if ((max_rows is not None and len(results) >= max_rows)
                or (max_bytes is not None and size + row_size > max_bytes)):
            truncated = True
            break
        results.append(row)
        size += row_size
    return Result(columns, results, truncated=truncated, column_types=column_types)


def describe_table(session: DorisSession, statement: str,
                   parameter_count: int = 0) -> Result:
    """Validate a prepared ``DESC``/``DESCRIBE`` statement and return its schema."""
    if parameter_count:
        raise DorisError("DESCRIBE 预处理不支持参数占位符", code=1235,
                         sqlstate="42000")
    result = _show_columns(session, statement)
    return Result(result.columns, [], column_types=["VARCHAR"] * len(result.columns))


def _show_columns(session: DorisSession, statement: str) -> Result:
    match = re.match(r"(?is)^(?:SHOW\s+(?:FULL\s+)?(?:COLUMNS|FIELDS)\s+FROM|DESC(?:RIBE)?)\s+",
                     statement)
    if not match:
        raise DorisError("DESC/SHOW COLUMNS 语法错误", code=1064, sqlstate="42000")
    database, table_name, position = _read_qualified_identifier(statement, match.end())
    rest = statement[position:].strip()
    if rest:
        from_match = re.match(r"(?is)^(?:FROM|IN)\s+", rest)
        if not from_match:
            raise DorisError("列定义查询后有不支持的选项", code=1235,
                             sqlstate="42000")
        database, end = _read_identifier(rest, from_match.end())
        if rest[end:].strip():
            raise DorisError("列定义查询后有多余内容", code=1064, sqlstate="42000")
    database = _selected_database(session, database)
    record = session.table_record(database, table_name)
    if record is None:
        raise DorisError(f"表不存在：{database}.{table_name}", code=1146,
                         sqlstate="42S02")
    rows = []
    for column in record["columns"]:
            rows.append((
                column["name"], column["type"],
                "YES" if column["nullable"] else "NO",
                "true" if column["name"] in record["key_columns"] else "false",
                column["default"],
                "auto_increment" if column.get("auto_increment") else "",
                column.get("comment", "")))
    return Result(["Field", "Type", "Null", "Key", "Default", "Extra", "Comment"], rows)


def _show_indexes(session: DorisSession, statement: str, *,
                  max_rows: int | None = None,
                  max_bytes: int | None = None) -> Result:
    match = re.match(r"(?is)^SHOW\s+(?:INDEX|INDEXES|KEYS)\s+FROM\s+", statement)
    if match is None:
        raise DorisError("SHOW INDEX 语法错误", code=1064, sqlstate="42000")
    database, table_name, end = _read_qualified_identifier(statement, match.end())
    if statement[end:].strip():
        raise DorisError("SHOW INDEX 后有不支持的选项", code=1235,
                         sqlstate="42000")
    database = _selected_database(session, database)
    if (database.casefold() != INFORMATION_SCHEMA
            and not session.catalog.has_database(database)):
        raise DorisError(f"未知数据库：{database}", code=1049, sqlstate="42000")
    if session.table_record(database, table_name) is None:
        raise DorisError(f"表不存在：{database}.{table_name}", code=1146,
                         sqlstate="42S02")
    try:
        session.refresh_information_schema()
        cursor = session.conn.execute(
            "SELECT TABLE_NAME, NON_UNIQUE, INDEX_NAME, SEQ_IN_INDEX, COLUMN_NAME, "
            "COLLATION, CARDINALITY, SUB_PART, PACKED, NULLABLE, INDEX_TYPE, "
            "COMMENT, INDEX_COMMENT, IS_VISIBLE, EXPRESSION "
            "FROM temp._doris_info_statistics "
            "WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? "
            "ORDER BY INDEX_NAME, SEQ_IN_INDEX", (database, table_name))
        rows, truncated = _fetch_rows(cursor, max_rows, max_bytes)
        cursor.close()
    except DorisError:
        raise
    except sqlite3.Error as exc:
        if "interrupted" in str(exc).lower():
            raise DorisError("查询超过时间限制", code=3024) from None
        raise DorisError(str(exc), code=1105) from None

    formatted = [(
        row[0], row[1], row[2], row[3], row[4], row[5], row[6], row[7], row[8],
        "YES" if row[9] == "YES" else "", row[10], row[11], row[12], row[13], row[14])
        for row in rows]
    return Result(
        ["Table", "Non_unique", "Key_name", "Seq_in_index", "Column_name",
         "Collation", "Cardinality", "Sub_part", "Packed", "Null", "Index_type",
         "Comment", "Index_comment", "Visible", "Expression"],
        formatted, truncated=truncated)


def _show_create_table(session: DorisSession, statement: str) -> Result:
    match = re.match(r"(?is)^SHOW\s+CREATE\s+TABLE\s+", statement)
    database_name, logical_name, end = _read_qualified_identifier(statement, match.end())
    if statement[end:].strip():
        raise DorisError("SHOW CREATE TABLE 后有多余内容", code=1064,
                         sqlstate="42000")
    database = _selected_database(session, database_name)
    record = session.table_record(database, logical_name)
    if record is None:
        raise DorisError(f"表不存在：{database}.{logical_name}", code=1146,
                         sqlstate="42S02")
    create_sql = record["create_sql"]
    for constraint in session.catalog.constraints(database, logical_name):
        name = str(constraint["name"]).replace("`", "``")
        columns = ", ".join(
            "`" + str(column).replace("`", "``") + "`"
            for column in constraint["columns"])
        create_sql += f" CONSTRAINT `{name}` {constraint['constraint_type']} ({columns})"
    # 实测 Doris 4.1.5：SHOW CREATE TABLE information_schema.tables 的
    # Table 列为小写视图名；用户表保持声明时的名称大小写。
    table_name = (record["name"].lower()
                  if database.casefold() == INFORMATION_SCHEMA
                  else record["name"])
    return Result(["Table", "Create Table"], [(table_name, create_sql)])


def _parse_ctas(statement: str):
    match = re.match(r"(?is)^CREATE\s+TABLE\s+(IF\s+NOT\s+EXISTS\s+)?", statement)
    if match is None:
        return None
    database, table_name, position = _read_qualified_identifier(statement, match.end())
    position = _skip_sql_trivia(statement, position)
    if position < len(statement) and statement[position] == "(":
        return None
    tokens = _tokens(statement)
    depth = 0
    as_token = None
    for index, token in enumerate(tokens):
        if token.start < position:
            continue
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth = max(0, depth - 1)
        elif (depth == 0 and token.kind == "word"
              and token.value.upper() == "AS"
              and index + 1 < len(tokens)
              and tokens[index + 1].kind == "word"
              and tokens[index + 1].value.upper() in {"SELECT", "WITH"}):
            as_token = token
            break
    if as_token is None:
        return None
    select = statement[as_token.end:].strip()
    if first_keyword(select) != "SELECT":
        raise DorisError("CTAS 仅支持 AS SELECT", code=1235, sqlstate="42000")
    _validate_select_subset("SELECT", _tokens(select), select)

    options = statement[position:as_token.start]
    option_position = 0
    before_key = ""
    after_key = []

    def skip() -> None:
        nonlocal option_position
        option_position = _skip_sql_trivia(options, option_position)

    def consume(pattern: str):
        nonlocal option_position
        skip()
        found = re.match(pattern, options[option_position:], re.IGNORECASE | re.DOTALL)
        if found is None:
            return None
        start = option_position
        option_position += found.end()
        return start, option_position, found

    engine = consume(r"ENGINE\s*=\s*OLAP\b")
    if engine is not None:
        before_key = options[engine[0]:engine[1]].strip()

    table_comment: str | None = None

    def consume_comment() -> bool:
        nonlocal option_position, table_comment
        found = consume(r"COMMENT\b")
        if found is None:
            return False
        if table_comment is not None:
            raise DorisError("CTAS COMMENT 不能重复", code=1064, sqlstate="42000")
        skip()
        if option_position >= len(options) or options[option_position] not in "'\"":
            raise DorisError("CTAS COMMENT 缺少字符串字面量", code=1064,
                             sqlstate="42000")
        quote = options[option_position]
        table_comment, option_position = _quoted(
            options, option_position, string_literal=quote == "'")
        return True

    while consume_comment():
        pass

    skip()
    key_model = "DUPLICATE"
    key_columns = []
    key_match = re.match(
        r"(?is)(DUPLICATE|UNIQUE|AGGREGATE|PRIMARY)\s+KEY\s*", options[option_position:])
    if key_match is not None:
        model = key_match.group(1).upper()
        if model not in {"DUPLICATE", "UNIQUE"}:
            raise DorisError(f"CTAS 不支持 {model} KEY 表", code=1235,
                             sqlstate="42000")
        option_position += key_match.end()
        opening = _skip_sql_trivia(options, option_position)
        if opening >= len(options) or options[opening] != "(":
            raise DorisError("CTAS KEY 缺少列列表", code=1064, sqlstate="42000")
        key_text, option_position = _parenthesized(options, opening)
        key_items = _split_top_level(key_text)
        if not key_items or any(not item.strip() for item in key_items):
            raise DorisError("CTAS KEY 列不能为空", code=1064, sqlstate="42000")
        for item in key_items:
            name, end = _read_identifier(item, 0)
            if item[end:].strip():
                raise DorisError("CTAS KEY 列定义语法错误", code=1064,
                                 sqlstate="42000")
            key_columns.append(name)
        if len({name.casefold() for name in key_columns}) != len(key_columns):
            raise DorisError("CTAS KEY 列不能重复", code=1064, sqlstate="42000")
        key_model = model
    elif re.match(r"(?is)(?:AGGREGATE|PRIMARY)\s+KEY\b", options[option_position:]):
        model = re.match(r"(?is)(AGGREGATE|PRIMARY)", options[option_position:])
        assert model is not None
        raise DorisError(f"CTAS 不支持 {model.group(1).upper()} KEY 表",
                         code=1235, sqlstate="42000")

    while consume_comment():
        pass

    distributed = consume(r"DISTRIBUTED\s+BY\s+")
    if distributed is not None:
        distributed_start = distributed[0]
        remainder = options[option_position:]
        mode = re.match(r"(?is)(HASH\s*|RANDOM\b)", remainder)
        if mode is None:
            raise DorisError("DISTRIBUTED 仅支持 HASH 或 RANDOM", code=1235,
                             sqlstate="42000")
        option_position += mode.end()
        if mode.group(1).strip().upper() == "HASH":
            opening = _skip_sql_trivia(options, option_position)
            if opening >= len(options) or options[opening] != "(":
                raise DorisError("DISTRIBUTED HASH 缺少列列表", code=1064,
                                 sqlstate="42000")
            _, option_position = _parenthesized(options, opening)
        buckets = consume(r"BUCKETS\s+(?:\d+|AUTO)\b")
        if buckets is None:
            raise DorisError("DISTRIBUTED 缺少 BUCKETS 数量", code=1064,
                             sqlstate="42000")
        after_key.append(options[distributed_start:option_position].strip())

    while consume_comment():
        pass

    skip()
    if re.match(r"(?is)PARTITION\b|TABLET\b", options[option_position:]):
        raise DorisError("CTAS 不支持 Doris 物理分区或 tablet 定义",
                         code=1235, sqlstate="42000")
    properties = consume(r"PROPERTIES\s*")
    if properties is not None:
        opening = _skip_sql_trivia(options, option_position)
        if opening >= len(options) or options[opening] != "(":
            raise DorisError("PROPERTIES 缺少属性列表", code=1064,
                             sqlstate="42000")
        _, option_position = _parenthesized(options, opening)
        after_key.append(options[properties[0]:option_position].strip())

    while consume_comment():
        pass

    skip()
    if option_position != len(options):
        tail = options[option_position:].strip()
        if re.match(r"(?is)(?:PARTITION|TABLET)\b", tail):
            raise DorisError("CTAS 不支持 Doris 物理分区或 tablet 定义",
                             code=1235, sqlstate="42000")
        raise DorisError(f"CTAS 选项暂不支持：{tail}", code=1235,
                         sqlstate="42000")

    if table_comment is not None:
        escaped_comment = table_comment.translate(str.maketrans({
            "\\": "\\\\",
            "'": "''",
            "\n": "\\n",
            "\r": "\\r",
            "\t": "\\t",
            "\0": "\\0",
        }))
        after_key.insert(0, f"COMMENT '{escaped_comment}'")

    return (bool(match.group(1)), database, table_name, key_model,
            key_columns, (before_key, " ".join(after_key)), select)


def _create_table_as_select(session: DorisSession, ctas, *,
                            parameters: Sequence | None = None) -> Result:
    (if_not_exists, database, table_name, key_model, key_columns,
     create_options, select) = ctas
    database = _selected_database(session, database)
    if database.casefold() == INFORMATION_SCHEMA:
        raise DorisError("information_schema 是只读系统数据库", code=1044,
                         sqlstate="42000")
    if not session.catalog.has_database(database):
        raise DorisError(f"未知数据库：{database}", code=1049, sqlstate="42000")
    existing = session.catalog.table(database, table_name)
    if existing is not None:
        if if_not_exists:
            return Result([], [])
        raise DorisError(f"表已存在：{database}.{table_name}", code=1050,
                         sqlstate="42S01")

    described = describe_select(
        session, select, sum(token.kind == "symbol" and token.value == "?"
                             for token in _tokens(select)))
    if not described.columns:
        raise DorisError("CTAS 查询必须返回至少一列", code=1064, sqlstate="42000")
    if len({name.casefold() for name in described.columns}) != len(described.columns):
        raise DorisError("CTAS 输出列名不能重复", code=1060, sqlstate="42S21")
    columns: list[ColumnMetadata] = []
    for index, name in enumerate(described.columns):
        type_name = (described.column_types[index]
                     if index < len(described.column_types) else None) or "VARCHAR"
        columns.append({"name": name, "type": type_name,
                        "nullable": True, "default": None})
    declared = {column["name"].casefold(): column for column in columns}
    if not key_columns:
        key_columns = [columns[0]["name"]]
    if any(name.casefold() not in declared for name in key_columns):
        raise DorisError("CTAS KEY 必须引用输出列", code=1072, sqlstate="42000")
    key_columns = [declared[name.casefold()]["name"] for name in key_columns]
    if key_model == "UNIQUE":
        for name in key_columns:
            declared[name.casefold()]["nullable"] = False
    if any(_type_root(declared[name.casefold()]["type"])
           in {"ARRAY", "MAP", "STRUCT", "JSON"} for name in key_columns):
        raise DorisError("复杂类型不能用作 CTAS KEY 列", code=1235,
                         sqlstate="42000")

    create_sql = _render_create_sql(
        table_name, columns, key_columns, key_model,
        create_options=create_options)
    definitions = []
    for column in columns:
        definition = f"{_quote(column['name'])} {_sqlite_type(column['type'])}"
        if not column["nullable"]:
            definition += " NOT NULL"
        if _type_root(column["type"]) == "LARGEINT":
            definition += f" CHECK (DORIS_LARGEINT_VALID({_quote(column['name'])}) = 1)"
        if _type_root(column["type"]) == "BITMAP":
            definition += f" CHECK (DORIS_BITMAP_VALID({_quote(column['name'])}) = 1)"
        definitions.append(definition)
    if key_model == "UNIQUE":
        definitions.append("UNIQUE (" + ", ".join(
            _quote(name) for name in key_columns) + ")")

    savepoint = "doris_ctas"
    session.conn.execute(f"SAVEPOINT {savepoint}")
    try:
        physical = session.catalog.register_table(
            database, table_name, columns, key_columns, create_sql,
            key_model=key_model, if_not_exists=if_not_exists)
        if physical is None:
            session.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            return Result([], [])
        session.conn.execute(
            f"CREATE TABLE {_quote(physical)} ({', '.join(definitions)})")
        rewritten = _rewrite_sqlite_statement(
            session, select,
            bound_parameters=parameters is not None, parameters=parameters)
        session.conn.execute(
            f"INSERT INTO {_quote(physical)} {rewritten}", tuple(parameters or ()))
        session.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except DorisError:
        _rollback_savepoint(session.conn, savepoint)
        raise
    except CatalogError as exc:
        _rollback_savepoint(session.conn, savepoint)
        raise DorisError(str(exc), code=1050, sqlstate="42S01") from None
    except sqlite3.IntegrityError as exc:
        _rollback_savepoint(session.conn, savepoint)
        raise DorisError(str(exc), code=1062, sqlstate="23000") from None
    except sqlite3.Error as exc:
        _rollback_savepoint(session.conn, savepoint)
        if "interrupted" in str(exc).lower():
            raise DorisError("查询超过时间限制", code=3024) from None
        raise DorisError(str(exc), code=1064, sqlstate="42000") from None
    return Result([], [])


def _create_table(session: DorisSession, statement: str, *,
                  parameters: Sequence | None = None) -> Result:
    ctas = _parse_ctas(statement)
    if ctas is not None:
        return _create_table_as_select(session, ctas, parameters=parameters)
    match = re.match(r"(?is)^CREATE\s+TABLE\s+(IF\s+NOT\s+EXISTS\s+)?", statement)
    if not match:
        raise DorisError("CREATE TABLE 语法错误", code=1064, sqlstate="42000")
    database, table_name, position = _read_qualified_identifier(statement, match.end())
    position = _skip_space(statement, position)
    if position >= len(statement) or statement[position] != "(":
        raise DorisError("CREATE TABLE 缺少列定义", code=1064, sqlstate="42000")
    column_text, end = _parenthesized(statement, position)
    columns, definitions = _parse_columns(column_text)
    auto_columns = [index for index, column in enumerate(columns)
                    if column.get("auto_increment", False)]
    if len(auto_columns) > 1:
        raise DorisError("每张表最多支持一个 AUTO_INCREMENT 列", code=1235,
                         sqlstate="42000")
    for index in auto_columns:
        definitions[index] = definitions[index].removesuffix(" NOT NULL")
    key_model, key_columns, _tail = _parse_create_tail(statement[end:])
    declared = {column["name"].casefold(): column for column in columns}
    if any(column.casefold() not in declared for column in key_columns):
        raise DorisError(f"{key_model} KEY 必须引用已声明的列", code=1064,
                         sqlstate="42000")
    key_columns = [declared[name.casefold()]["name"] for name in key_columns]
    if any(_type_root(declared[name.casefold()]["type"]) in {"ARRAY", "MAP", "STRUCT", "JSON"}
           for name in key_columns):
        raise DorisError(f"复杂类型不能用作 {key_model} KEY 列", code=1235,
                         sqlstate="42000")
    if key_model == "UNIQUE":
        explicit_null = _explicit_nullable_columns(column_text)
        if any(name.casefold() in explicit_null for name in key_columns):
            raise DorisError("UNIQUE KEY 列必须声明 NOT NULL", code=1235,
                             sqlstate="42000")
        key_set = {name.casefold() for name in key_columns}
        for index, column in enumerate(columns):
            if column["name"].casefold() in key_set and column["nullable"]:
                column["nullable"] = False
                if not column.get("auto_increment", False):
                    definitions[index] += " NOT NULL"
    database = _selected_database(session, database)
    if database.casefold() == INFORMATION_SCHEMA:
        raise DorisError("information_schema 是只读系统数据库", code=1044,
                         sqlstate="42000")
    if not session.catalog.has_database(database):
        raise DorisError(f"未知数据库：{database}", code=1049, sqlstate="42000")

    create_options = _create_table_option_segments(statement)
    create_sql = _render_create_sql(
        table_name, columns, key_columns, key_model,
        create_options=create_options)
    session.conn.execute("SAVEPOINT doris_create_table")
    try:
        physical = session.catalog.register_table(
            database, table_name, columns, key_columns, create_sql,
            key_model=key_model, if_not_exists=bool(match.group(1)))
        if physical is None:
            session.conn.execute("RELEASE SAVEPOINT doris_create_table")
            return Result([], [])
        if key_model == "UNIQUE":
            definitions.append(
                "UNIQUE (" + ", ".join(_quote(name) for name in key_columns) + ")")
        definitions_sql = ", ".join(definitions)
        session.conn.execute(
            f"CREATE TABLE {_quote(physical)} ({definitions_sql})")
        if auto_columns:
            session.catalog.create_auto_increment(physical)
        session.conn.execute("RELEASE SAVEPOINT doris_create_table")
    except CatalogError as exc:
        session.conn.execute("ROLLBACK TO SAVEPOINT doris_create_table")
        session.conn.execute("RELEASE SAVEPOINT doris_create_table")
        raise DorisError(str(exc), code=1050, sqlstate="42S01") from None
    except sqlite3.Error as exc:
        session.conn.execute("ROLLBACK TO SAVEPOINT doris_create_table")
        session.conn.execute("RELEASE SAVEPOINT doris_create_table")
        raise DorisError(str(exc), code=1064, sqlstate="42000") from None
    return Result([], [])


def _resolve_overwrite_columns(record: dict, declared: list[str] | None) -> list[dict]:
    """Resolve an optional full-table ``INSERT OVERWRITE`` column list."""
    table_columns = list(record["columns"])
    if declared is None:
        return table_columns
    by_name = {column["name"].casefold(): column for column in table_columns}
    resolved: list[dict] = []
    seen: set[str] = set()
    for name in declared:
        folded = name.casefold()
        if folded in seen:
            raise DorisError(f"Column '{name}' specified twice", code=1110,
                             sqlstate="42000")
        column = by_name.get(folded)
        if column is None:
            raise DorisError(f"Unknown column '{name}' in 'field list'", code=1054,
                             sqlstate="42S22")
        seen.add(folded)
        resolved.append(column)
    if len(resolved) != len(table_columns):
        raise DorisError("INSERT OVERWRITE 不支持部分列列表", code=1235,
                         sqlstate="42000")
    return resolved


def _parse_insert_overwrite(statement: str):
    match = re.match(r"(?is)^INSERT\s+OVERWRITE\s+(?:TABLE\s+)?", statement)
    if match is None:
        return None
    database, table_name, position = _read_qualified_identifier(statement, match.end())
    position = _skip_sql_trivia(statement, position)
    columns: list[str] | None = None
    if position < len(statement) and statement[position] == "(":
        columns = []
        cursor = position + 1
        while True:
            cursor = _skip_sql_trivia(statement, cursor)
            if cursor < len(statement) and statement[cursor] == ")":
                raise DorisError("INSERT OVERWRITE 列列表不能为空", code=1064,
                                 sqlstate="42000")
            col_name, cursor = _read_identifier(statement, cursor)
            columns.append(col_name)
            cursor = _skip_sql_trivia(statement, cursor)
            if cursor >= len(statement):
                raise DorisError("INSERT OVERWRITE 列列表缺少右括号", code=1064,
                                 sqlstate="42000")
            if statement[cursor] == ",":
                cursor += 1
                continue
            if statement[cursor] == ")":
                position = _skip_sql_trivia(statement, cursor + 1)
                break
            raise DorisError("INSERT OVERWRITE 列列表语法错误", code=1064,
                             sqlstate="42000")
    if re.match(r"(?is)(?:PARTITION|TABLET)\b", statement[position:]):
        raise DorisError("INSERT OVERWRITE 不支持 Doris 物理分区或 tablet 语义",
                         code=1235, sqlstate="42000")
    select = statement[position:].strip()
    if first_keyword(select) != "SELECT":
        raise DorisError("INSERT OVERWRITE 仅支持完整 SELECT 源", code=1235,
                         sqlstate="42000")
    _validate_select_subset("SELECT", _tokens(select), select)
    return database, table_name, select, columns


def _insert_overwrite(session: DorisSession, target, *,
                      parameters: Sequence | None = None) -> Result:
    database, table_name, select, declared_columns = target
    database = _selected_database(session, database)
    if database.casefold() == INFORMATION_SCHEMA:
        raise DorisError("information_schema 是只读系统数据库", code=1044,
                         sqlstate="42000")
    record = session.table_record(database, table_name)
    if record is None:
        raise DorisError(f"表不存在：{database}.{table_name}", code=1146,
                         sqlstate="42S02")
    target_columns = _resolve_overwrite_columns(record, declared_columns)
    physical = record["physical"]
    auto_column = next((column for column in record["columns"]
                        if column.get("auto_increment")), None)
    stage = "_doris_overwrite_" + uuid.uuid4().hex
    stage_rowid = (_rowid_alias(record["columns"])
                   if auto_column is not None else "")
    rewritten = _rewrite_sqlite_statement(
        session, select,
        bound_parameters=parameters is not None, parameters=parameters)
    try:
        with _savepoint(session.conn, "doris_insert_overwrite"):
            session.conn.execute(
                f"CREATE TEMP TABLE {_quote(stage)} AS {rewritten}",
                tuple(parameters or ()))
            source = session.conn.execute(
                f"SELECT * FROM {_quote(stage)} LIMIT 0")
            source_count = len(source.description or ())
            source.close()
            if source_count != len(target_columns):
                raise DorisError("INSERT OVERWRITE 查询列数与目标表不匹配",
                                 code=1136, sqlstate="21S01")
            stage_columns = [str(row[1]) for row in session.conn.execute(
                f"PRAGMA table_info({_sql_string(stage)})")]
            temporary_columns = [f"_doris_overwrite_col_{uuid.uuid4().hex}_{index}"
                                 for index in range(source_count)]
            for old_name, temporary_name in zip(stage_columns, temporary_columns):
                session.conn.execute(
                    f"ALTER TABLE {_quote(stage)} RENAME COLUMN "
                    f"{_quote(old_name)} TO {_quote(temporary_name)}")
            for temporary_name, column in zip(temporary_columns, target_columns):
                session.conn.execute(
                    f"ALTER TABLE {_quote(stage)} RENAME COLUMN "
                    f"{_quote(temporary_name)} TO {_quote(column['name'])}")

            if auto_column is not None:
                auto_name = auto_column["name"]
                high_watermark = session.catalog.auto_increment_high_watermark(physical)
                prior_max = session.conn.execute(
                    f"SELECT MAX({_quote(auto_name)}) FROM {_quote(physical)}").fetchone()[0]
                if prior_max is not None:
                    if not isinstance(prior_max, int):
                        raise DorisError("AUTO_INCREMENT 存量值必须为整数",
                                         code=1235, sqlstate="42000")
                    high_watermark = max(high_watermark, prior_max)
                values = session.conn.execute(
                    f"SELECT {_quote(stage_rowid)}, {_quote(auto_name)} "
                    f"FROM {_quote(stage)} ORDER BY {_quote(stage_rowid)}").fetchall()
                for _rowid_value, value in values:
                    if value is not None and value != 0:
                        if not isinstance(value, int):
                            raise DorisError("AUTO_INCREMENT 值必须为整数",
                                             code=1235, sqlstate="42000")
                        high_watermark = max(high_watermark, value)
                generated_ids = []
                inserted_ids = []
                for rowid_value, value in values:
                    if value is None or value == 0:
                        if high_watermark >= (1 << 63) - 1:
                            raise DorisError("AUTO_INCREMENT 已达到 SQLite 整数上限",
                                             code=1467, sqlstate="HY000")
                        high_watermark += 1
                        session.conn.execute(
                            f"UPDATE {_quote(stage)} SET {_quote(auto_name)} = ? "
                            f"WHERE {_quote(stage_rowid)} = ?",
                            (high_watermark, rowid_value))
                        generated_ids.append(high_watermark)
                        inserted_ids.append(high_watermark)
                    else:
                        inserted_ids.append(int(value))

            session.conn.execute(f"DELETE FROM {_quote(physical)}")
            dest_cols = ", ".join(_quote(column["name"]) for column in record["columns"])
            insert = (f"INSERT INTO {_quote(physical)} ({dest_cols}) "
                      f"SELECT {dest_cols} FROM {_quote(stage)}")
            if record["key_model"] == "UNIQUE":
                keys = ", ".join(_quote(name) for name in record["key_columns"])
                updates = ", ".join(
                    f"{_quote(column['name'])} = excluded.{_quote(column['name'])}"
                    for column in record["columns"])
                insert += f" WHERE 1 ON CONFLICT ({keys}) DO UPDATE SET {updates}"
            affected = max(0, int(session.conn.execute(insert).rowcount))
            insert_id = 0
            if auto_column is not None:
                if high_watermark is not None:
                    session.catalog.set_auto_increment_high_watermark(
                        physical, high_watermark)
                if inserted_ids:
                    insert_id = generated_ids[0] if generated_ids else inserted_ids[0]
                    session.last_insert_id = insert_id
            session.conn.execute(f"DROP TABLE {_quote(stage)}")
    except DorisError:
        raise
    except CatalogError as exc:
        raise DorisError(str(exc), code=1105) from None
    except sqlite3.IntegrityError as exc:
        raise DorisError(str(exc), code=1062, sqlstate="23000") from None
    except sqlite3.Error as exc:
        if "interrupted" in str(exc).lower():
            raise DorisError("查询超过时间限制", code=3024) from None
        raise DorisError(str(exc), code=1064, sqlstate="42000") from None
    return Result([], [], affected_rows=affected, last_insert_id=insert_id)


def _drop_table(session: DorisSession, statement: str) -> Result:
    match = re.match(r"(?is)^DROP\s+TABLE\s+(IF\s+EXISTS\s+)?", statement)
    database, table_name, position = _read_qualified_identifier(statement, match.end())
    if statement[position:].strip():
        raise DorisError("DROP TABLE 后有不支持的选项", code=1235,
                         sqlstate="42000")
    database = _selected_database(session, database)
    if database.casefold() == INFORMATION_SCHEMA:
        raise DorisError("information_schema 是只读系统数据库", code=1044,
                         sqlstate="42000")
    try:
        with _savepoint(session.conn, "doris_drop_table_physical"):
            physical = session.catalog.drop_table(
                database, table_name, if_exists=bool(match.group(1)))
            if physical is not None:
                session.conn.execute(f"DROP TABLE IF EXISTS {_quote(physical)}")
    except CatalogError as exc:
        raise DorisError(str(exc), code=1051, sqlstate="42S02") from None
    except sqlite3.Error as exc:
        raise DorisError(str(exc), code=1105) from None
    return Result([], [], affected_rows=1 if physical is not None else 0)


def _truncate_table(session: DorisSession, statement: str) -> Result:
    match = re.match(r"(?is)^TRUNCATE\s+(?:TABLE\s+)?", statement)
    database, table_name, position = _read_qualified_identifier(statement, match.end())
    if statement[position:].strip():
        raise DorisError("TRUNCATE TABLE 后有多余内容", code=1064, sqlstate="42000")
    database = _selected_database(session, database)
    if database.casefold() == INFORMATION_SCHEMA:
        raise DorisError("information_schema 是只读系统数据库", code=1044,
                         sqlstate="42000")
    record = session.table_record(database, table_name)
    if record is None:
        raise DorisError(f"表不存在：{database}.{table_name}", code=1146,
                         sqlstate="42S02")
    try:
        cursor = session.conn.execute(
            f"DELETE FROM {_quote(record['physical'])}")
    except sqlite3.Error as exc:
        raise DorisError(str(exc), code=1105) from None
    return Result([], [], affected_rows=max(0, int(cursor.rowcount)))


def _alter_table(session: DorisSession, statement: str) -> Result:
    match = re.match(r"(?is)^ALTER\s+TABLE\s+", statement)
    database, table_name, position = _read_qualified_identifier(statement, match.end())
    database = _selected_database(session, database)
    if database.casefold() == INFORMATION_SCHEMA:
        raise DorisError("information_schema 是只读系统数据库", code=1044,
                         sqlstate="42000")
    action = statement[position:].strip()
    try:
        with _savepoint(session.conn, "doris_alter_table"):
            record = session.table_record(database, table_name)
            if record is None:
                raise DorisError(f"表不存在：{database}.{table_name}", code=1146,
                                 sqlstate="42S02")
            if re.match(r"(?is)^REPLACE\s+WITH\s+TABLE\b", action):
                _replace_table(session, database, table_name, action)
                return Result([], [])
            if re.match(r"(?is)^ADD\s+CONSTRAINT\b", action):
                _add_table_unique_constraint(
                    session, database, table_name, action, record)
                return Result([], [])
            columns = [dict(column) for column in record["columns"]]
            key_columns = list(record["key_columns"])
            create_options = _create_table_option_segments(record["create_sql"])
            add = re.match(r"(?is)^ADD\s+(?:COLUMN\s+)?", action)
            drop = re.match(r"(?is)^DROP\s+COLUMN\s+", action)
            rename = re.match(r"(?is)^RENAME\s+COLUMN\s+", action)
            modify = re.match(r"(?is)^MODIFY\s+(?:COLUMN\s+)?", action)
            table_rename = re.match(r"(?is)^RENAME\s+(?:TO\s+)?", action)
            if add:
                new_columns, definitions = _parse_columns(action[add.end():])
                if len(new_columns) != 1:
                    raise DorisError("一次只支持新增一列", code=1235,
                                     sqlstate="42000")
                new_column = new_columns[0]
                existing = _find_column(columns, new_column["name"])
                if existing is not None:
                    if _equivalent_add_column(existing, new_column):
                        return Result([], [], affected_rows=0)
                    raise DorisError(
                        f"Column '{new_column['name']}' already exists",
                        code=1060, sqlstate="42S21")
                if new_column.get("auto_increment"):
                    raise DorisError("ALTER TABLE ADD AUTO_INCREMENT 列暂不支持",
                                     code=1235, sqlstate="42000")
                session.conn.execute(
                    f"ALTER TABLE {_quote(record['physical'])} "
                    f"ADD COLUMN {definitions[0]}")
                columns = [*columns, new_column]
            elif drop:
                column_name, end = _read_identifier(action, drop.end())
                if action[end:].strip():
                    raise DorisError("DROP COLUMN 后有多余内容", code=1064,
                                     sqlstate="42000")
                column = _find_column(columns, column_name)
                if column is None:
                    raise DorisError(f"列不存在：{column_name}", code=1091,
                                     sqlstate="42000")
                canonical_name = column["name"]
                if column.get("auto_increment"):
                    raise DorisError("不能删除 AUTO_INCREMENT 列", code=1235,
                                     sqlstate="42000")
                if any(any(str(name).casefold() == canonical_name.casefold()
                           for name in constraint["columns"])
                       for constraint in session.catalog.constraints(database, table_name)):
                    raise DorisError("不能删除 UNIQUE 约束列", code=1235,
                                     sqlstate="42000")
                if any(name.casefold() == canonical_name.casefold()
                       for name in key_columns):
                    raise DorisError("不能删除 Duplicate Key 列", code=1235,
                                     sqlstate="42000")
                session.conn.execute(
                    f"ALTER TABLE {_quote(record['physical'])} "
                    f"DROP COLUMN {_quote(canonical_name)}")
                columns = [item for item in columns
                           if item["name"].casefold() != canonical_name.casefold()]
            elif modify:
                modified = _modify_column_definition(action[modify.end():], columns)
                target = _find_column(columns, modified["name"])
                assert target is not None
                if target.get("auto_increment") or any(
                        name.casefold() == target["name"].casefold()
                        for name in key_columns):
                    raise DorisError("不能修改 KEY 或 AUTO_INCREMENT 列", code=1235,
                                     sqlstate="42000")
                if any(any(str(name).casefold() == target["name"].casefold()
                           for name in constraint["columns"])
                       for constraint in session.catalog.constraints(database, table_name)):
                    raise DorisError("不能修改 UNIQUE 约束列", code=1235,
                                     sqlstate="42000")
                if not _compatible_modify_type(target["type"], modified["type"]):
                    raise DorisError("MODIFY COLUMN 仅支持安全的同存储类型变更",
                                     code=1235, sqlstate="42000")
                if target["nullable"] and not modified["nullable"]:
                    null_row = session.conn.execute(
                        f"SELECT 1 FROM {_quote(record['physical'])} "
                        f"WHERE {_quote(target['name'])} IS NULL LIMIT 1").fetchone()
                    if null_row is not None:
                        raise DorisError("列包含 NULL 值，不能设置为 NOT NULL",
                                         code=1138, sqlstate="22004")
                columns = [modified if column["name"].casefold()
                           == target["name"].casefold() else column for column in columns]
                _rebuild_modified_table(session, record, columns, key_columns)
            elif rename:
                old_name, end = _read_identifier(action, rename.end())
                to = re.match(r"(?is)\s+TO\s+", action[end:])
                if not to:
                    raise DorisError("RENAME COLUMN 缺少 TO", code=1064,
                                     sqlstate="42000")
                new_name, end = _read_identifier(action, end + to.end())
                if action[end:].strip():
                    raise DorisError("RENAME COLUMN 后有多余内容", code=1064,
                                     sqlstate="42000")
                column = _find_column(columns, old_name)
                if column is None:
                    raise DorisError(f"列不存在：{old_name}", code=1091,
                                     sqlstate="42000")
                canonical_name = column["name"]
                if any(item["name"].casefold() == new_name.casefold()
                       and item["name"].casefold() != canonical_name.casefold()
                       for item in columns):
                    raise DorisError(f"列已存在：{new_name}", code=1060,
                                     sqlstate="42S21")
                create_options = _rename_create_option_columns(
                    create_options, canonical_name, new_name)
                session.conn.execute(
                    f"ALTER TABLE {_quote(record['physical'])} "
                    f"RENAME COLUMN {_quote(canonical_name)} TO {_quote(new_name)}")
                columns = [dict(item, name=new_name)
                           if item["name"].casefold() == canonical_name.casefold()
                           else item for item in columns]
                key_columns = [new_name if name.casefold() == canonical_name.casefold()
                               else name for name in key_columns]
                session.catalog.rename_constraint_column(
                    database, table_name, canonical_name, new_name)
            elif table_rename and not rename:
                new_name, end = _read_identifier(action, table_rename.end())
                if action[end:].strip():
                    raise DorisError("RENAME TABLE 后有多余内容", code=1064,
                                     sqlstate="42000")
                if new_name == table_name:
                    return Result([], [])
                if session.catalog.table(database, new_name) is not None:
                    raise DorisError(f"表已存在：{database}.{new_name}", code=1050,
                                     sqlstate="42S01")
                renamed_sql = _render_create_sql(
                    new_name, columns, key_columns, record["key_model"],
                    create_options=create_options)

                def rename_physical(old_physical: str, new_physical: str) -> None:
                    session.conn.execute(
                        f"ALTER TABLE {_quote(old_physical)} "
                        f"RENAME TO {_quote(new_physical)}")

                session.catalog.rename_table(
                    database, table_name, new_name, renamed_sql,
                    rename_physical=rename_physical)
                table_name = new_name
            else:
                raise DorisError(f"ALTER TABLE 操作暂不支持：{action}", code=1235,
                                 sqlstate="42000")
            create_sql = _render_create_sql(
                table_name, columns, key_columns, record["key_model"],
                create_options=create_options)
            session.catalog.update_table(
                database, table_name, columns, key_columns, create_sql)
    except DorisError:
        raise
    except CatalogError as exc:
        if "约束名称已存在" in str(exc):
            raise DorisError(str(exc), code=1061, sqlstate="23000") from None
        code = 1050 if "表已存在" in str(exc) else 1146
        raise DorisError(str(exc), code=code, sqlstate="42S02") from None
    except sqlite3.IntegrityError as exc:
        message = str(exc)
        if "UNIQUE constraint failed" in message or "PRIMARY KEY" in message:
            raise DorisError(message, code=1062, sqlstate="23000") from None
        raise DorisError(message, code=1105) from None
    except sqlite3.Error as exc:
        raise DorisError(str(exc), code=1064, sqlstate="42000") from None
    return Result([], [])


def _replace_table(session: DorisSession, database: str, table_name: str,
                   action: str) -> None:
    match = re.match(r"(?is)^REPLACE\s+WITH\s+TABLE\b", action)
    assert match is not None
    source_database, source_name, position = _read_qualified_identifier(
        action, match.end())
    selected_source = (
        database if source_database is None
        else _selected_database(session, source_database)
    )
    if selected_source.casefold() != database.casefold():
        raise DorisError("REPLACE WITH TABLE 要求 source 与 target 位于同一逻辑数据库",
                         code=1235, sqlstate="42000")
    if source_name.casefold() == table_name.casefold():
        raise DorisError("REPLACE WITH TABLE 要求 source 与 target 是不同表",
                         code=1235, sqlstate="42000")

    position = _skip_sql_trivia(action, position)
    if re.match(r"(?is)(?:PARTITION|TABLET)\b", action[position:]):
        clause = re.match(r"(?is)(PARTITION|TABLET)", action[position:])
        assert clause is not None
        raise DorisError(
            f"REPLACE WITH TABLE 不支持 Doris {clause.group(1).upper()} 子句",
            code=1235, sqlstate="42000")
    properties_match = re.match(r"(?is)^PROPERTIES\b", action[position:])
    if properties_match is None:
        raise DorisError("REPLACE WITH TABLE 必须指定 PROPERTIES('swap'='False')",
                         code=1064, sqlstate="42000")
    position += properties_match.end()
    opening = _skip_sql_trivia(action, position)
    if opening >= len(action) or action[opening] != "(":
        raise DorisError("REPLACE WITH TABLE PROPERTIES 缺少属性列表",
                         code=1064, sqlstate="42000")
    property_text, end = _parenthesized(action, opening)
    trailing = _skip_sql_trivia(action, end)
    if trailing < len(action):
        clause = re.match(r"(?is)(PARTITION|TABLET)\b", action[trailing:])
        if clause is not None:
            raise DorisError(
                f"REPLACE WITH TABLE 不支持 Doris {clause.group(1).upper()} 子句",
                code=1235, sqlstate="42000")
        raise DorisError("REPLACE WITH TABLE PROPERTIES 后有不支持的内容",
                         code=1235, sqlstate="42000")

    properties: dict[str, str] = {}
    for item in _split_top_level(property_text):
        property_tokens = _tokens(item)
        def _is_quoted_string(token: _Token) -> bool:
            return token.kind == "string" or (
                token.kind == "identifier" and item[token.start] == '"')
        if (len(property_tokens) != 3
                or not _is_quoted_string(property_tokens[0])
                or property_tokens[1].value != "="
                or not _is_quoted_string(property_tokens[2])):
            raise DorisError("REPLACE WITH TABLE 属性必须为字符串键值对",
                             code=1064, sqlstate="42000")
        key = property_tokens[0].value.casefold()
        if key in properties:
            raise DorisError(f"REPLACE WITH TABLE 属性重复：{key}",
                             code=1064, sqlstate="42000")
        properties[key] = property_tokens[2].value
    unknown = set(properties) - {"swap"}
    if unknown:
        raise DorisError(
            f"REPLACE WITH TABLE 不支持属性：{', '.join(sorted(unknown))}",
            code=1235, sqlstate="42000")
    if "swap" not in properties:
        raise DorisError("REPLACE WITH TABLE 必须指定 swap='true' 或 'false'",
                         code=1064, sqlstate="42000")
    swap_value = properties["swap"].casefold()
    if swap_value not in {"false", "true"}:
        raise DorisError("REPLACE WITH TABLE 的 swap 属性仅支持 'true' 或 'false'",
                         code=1235, sqlstate="42000")
    swap = swap_value == "true"

    source = session.table_record(database, source_name)
    if source is None:
        raise DorisError(f"表不存在：{database}.{source_name}", code=1146,
                         sqlstate="42S02")
    source_options = _create_table_option_segments(source["create_sql"])
    target_create_sql = _render_create_sql(
        table_name, source["columns"], source["key_columns"],
        source["key_model"], create_options=source_options)

    if swap:
        target = session.table_record(database, table_name)
        if target is None:
            raise DorisError(f"表不存在：{database}.{table_name}", code=1146,
                             sqlstate="42S02")
        target_options = _create_table_option_segments(target["create_sql"])
        source_create_sql = _render_create_sql(
            source_name, target["columns"], target["key_columns"],
            target["key_model"], create_options=target_options)

        def swap_physical(old_target: str, old_source: str,
                          new_target: str, new_source: str) -> None:
            temp_physical = "_doris_swap_" + uuid.uuid4().hex
            session.conn.execute(
                f"ALTER TABLE {_quote(old_target)} RENAME TO {_quote(temp_physical)}")
            session.conn.execute(
                f"ALTER TABLE {_quote(old_source)} RENAME TO {_quote(new_target)}")
            session.conn.execute(
                f"ALTER TABLE {_quote(temp_physical)} RENAME TO {_quote(new_source)}")

        try:
            session.catalog.swap_tables(
                database, table_name, source_name,
                target_create_sql, source_create_sql,
                swap_physical=swap_physical)
        except CatalogError as exc:
            raise DorisError(str(exc), code=1146, sqlstate="42S02") from None
        return

    def replace_physical(old_physical: str, source_physical: str,
                         target_physical: str) -> None:
        session.conn.execute(f"DROP TABLE {_quote(old_physical)}")
        session.conn.execute(
            f"ALTER TABLE {_quote(source_physical)} RENAME TO {_quote(target_physical)}")

    try:
        session.catalog.replace_table(
            database, table_name, source_name, target_create_sql,
            replace_physical=replace_physical)
    except CatalogError as exc:
        raise DorisError(str(exc), code=1146, sqlstate="42S02") from None


def _add_table_unique_constraint(session: DorisSession, database: str,
                                 table_name: str, action: str,
                                 record: TableMetadata) -> None:
    start = re.match(r"(?is)^ADD\s+CONSTRAINT\b", action)
    assert start is not None
    constraint_name, position = _read_identifier(action, start.end())
    position = _skip_sql_trivia(action, position)
    kind = re.match(r"(?is)([A-Za-z_][A-Za-z0-9_]*)", action[position:])
    if kind is None:
        raise DorisError("ADD CONSTRAINT 缺少约束类型", code=1064,
                         sqlstate="42000")
    if kind.group(1).upper() != "UNIQUE":
        raise DorisError("DorisCompat v1 仅支持 ADD CONSTRAINT ... UNIQUE",
                         code=1235, sqlstate="42000")
    position += kind.end()
    position = _skip_sql_trivia(action, position)
    if position >= len(action) or action[position] != "(":
        raise DorisError("UNIQUE 约束缺少列列表", code=1064, sqlstate="42000")
    column_text, end = _parenthesized(action, position)
    if action[end:].strip():
        raise DorisError("UNIQUE 约束后有多余内容", code=1064,
                         sqlstate="42000")
    items = _split_top_level(column_text)
    if not items or any(not item.strip() for item in items):
        raise DorisError("UNIQUE 约束列不能为空或重复", code=1064,
                         sqlstate="42000")
    requested = []
    for item in items:
        column_name, end = _read_identifier(item, 0)
        if item[end:].strip():
            raise DorisError("UNIQUE 约束列定义语法错误", code=1064,
                             sqlstate="42000")
        column = _find_column(record["columns"], column_name)
        if column is None:
            raise DorisError(f"未知约束列：{column_name}", code=1072,
                             sqlstate="42000")
        requested.append(column["name"])
    if len({column.casefold() for column in requested}) != len(requested):
        raise DorisError("UNIQUE 约束列不能为空或重复", code=1064,
                         sqlstate="42000")

    existing = session.catalog.constraints(database, table_name)
    by_name = next((constraint for constraint in existing
                    if str(constraint["name"]).casefold()
                    == constraint_name.casefold()), None)
    if by_name is not None:
        identical = (
            by_name["constraint_type"] == "UNIQUE"
            and [str(column).casefold() for column in by_name["columns"]]
            == [column.casefold() for column in requested])
        if identical:
            return
        raise DorisError(f"约束名称已存在：{constraint_name}", code=1061,
                         sqlstate="23000")

    key_columns = {column.casefold() for column in record["key_columns"]}
    constraint_columns = {column.casefold() for column in requested}
    index_name = None
    if record["key_model"] != "UNIQUE" or constraint_columns != key_columns:
        index_name = "_doris_u_" + uuid.uuid4().hex
        columns_sql = ", ".join(_quote(column) for column in requested)
        session.conn.execute(
            f"CREATE UNIQUE INDEX {_quote(index_name)} "
            f"ON {_quote(record['physical'])} ({columns_sql})")
    session.catalog.add_constraint(
        database, table_name, constraint_name, "UNIQUE", requested, index_name)


def _is_comment_literal(source: str, token: _Token) -> bool:
    return token.kind == "string" or (
        token.kind == "identifier" and not source.startswith("`", token.start))


def _table_comment(create_sql: str) -> str | None:
    text = create_sql.strip().removesuffix(";").rstrip()
    match = re.match(r"(?is)^CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?", text)
    if match is not None:
        try:
            _, _, position = _read_qualified_identifier(text, match.end())
            position = _skip_sql_trivia(text, position)
            if position < len(text) and text[position] == "(":
                _, tail_start = _parenthesized(text, position)
                tail = text[tail_start:]
                tokens = _tokens(tail)
                depth = 0
                comment: str | None = None
                for index, token in enumerate(tokens):
                    if token.kind == "symbol" and token.value == "(":
                        depth += 1
                    elif token.kind == "symbol" and token.value == ")":
                        depth = max(0, depth - 1)
                    elif (depth == 0 and token.kind == "word"
                          and token.value.upper() == "COMMENT"
                          and index + 1 < len(tokens)
                          and _is_comment_literal(tail, tokens[index + 1])):
                        comment = tokens[index + 1].value
                return comment
        except DorisError:
            pass
    tokens = _tokens(text)
    if (len(tokens) >= 2 and tokens[-2].kind == "word"
            and tokens[-2].value.upper() == "COMMENT"
            and _is_comment_literal(text, tokens[-1])):
        return tokens[-1].value
    return None


def _find_column(columns: list[ColumnMetadata], name: str) -> ColumnMetadata | None:
    return next((column for column in columns
                 if column["name"].casefold() == name.casefold()), None)


def _equivalent_add_column(existing: ColumnMetadata, requested: ColumnMetadata) -> bool:
    """Return whether a duplicate ADD COLUMN has the same stored definition."""
    return (
        re.sub(r"\s+", "", existing["type"]).casefold()
        == re.sub(r"\s+", "", requested["type"]).casefold()
        and existing["nullable"] == requested["nullable"]
        and existing["default"] == requested["default"]
        and bool(existing.get("auto_increment")) == bool(requested.get("auto_increment"))
        and existing.get("comment") == requested.get("comment")
    )


def _create_table_option_segments(create_sql: str) -> tuple[str, str]:
    match = re.match(r"(?is)^CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?", create_sql)
    if not match:
        return "", ""
    try:
        _, _, position = _read_qualified_identifier(create_sql, match.end())
        position = _skip_space(create_sql, position)
        _, position = _parenthesized(create_sql, position)
    except DorisError:
        return "", ""
    tail = create_sql[position:].strip().removesuffix(";").rstrip()
    key_match = re.search(r"(?is)\b(?:DUPLICATE|UNIQUE)\s+KEY\s*\(", tail)
    if key_match is None:
        return "", ""
    _, key_end = _parenthesized(tail, tail.find("(", key_match.start()))
    return tail[:key_match.start()].strip(), tail[key_end:].strip()


def _rename_create_option_columns(options: tuple[str, str], old_name: str,
                                  new_name: str) -> tuple[str, str]:
    def replace(text: str, pattern: str) -> str:
        replacements = []
        replacement = (new_name if re.fullmatch(r"[\w$]+", new_name, re.UNICODE)
                       else "`" + new_name.replace("`", "``") + "`")
        for match in re.finditer(pattern, text):
            opening = text.find("(", match.start(), match.end())
            contents, _ = _parenthesized(text, opening)
            for token in _tokens(contents):
                if (token.kind in {"word", "identifier"}
                        and token.value.casefold() == old_name.casefold()):
                    replacements.append((opening + 1 + token.start,
                                         opening + 1 + token.end, replacement))
        return _apply_replacements(text, replacements)

    def rewrite(text: str) -> str:
        text = replace(text, r"(?is)\bPARTITION\s+BY\s+RANGE\s*\(")
        return replace(text, r"(?is)\bDISTRIBUTED\s+BY\s+HASH\s*\(")

    return rewrite(options[0]), rewrite(options[1])


def _modify_column_definition(definition: str,
                              columns: list[ColumnMetadata]) -> ColumnMetadata:
    parts = _split_top_level(definition)
    if len(parts) != 1 or not parts[0].strip():
        raise DorisError("一次只支持修改一列", code=1235, sqlstate="42000")
    parsed, _ = _parse_columns(parts[0])
    requested = parsed[0]
    current = _find_column(columns, requested["name"])
    if current is None:
        raise DorisError(f"列不存在：{requested['name']}", code=1091,
                         sqlstate="42000")
    tokens = _tokens(parts[0])
    has_default = any(token.kind == "word" and token.value.upper() == "DEFAULT"
                      for token in tokens)
    has_comment = any(token.kind == "word" and token.value.upper() == "COMMENT"
                      for token in tokens)
    if requested.get("auto_increment"):
        raise DorisError("MODIFY COLUMN 不支持 AUTO_INCREMENT", code=1235,
                         sqlstate="42000")
    updated = dict(current, type=requested["type"], nullable=requested["nullable"])
    if has_default:
        updated["default"] = requested["default"]
    if has_comment:
        updated["comment"] = requested.get("comment", "")
    return updated


def _compatible_modify_type(old_type: str, new_type: str) -> bool:
    if _sqlite_type(old_type) != _sqlite_type(new_type):
        return False
    if old_type.casefold() == new_type.casefold():
        return True
    old_root, new_root = _type_root(old_type), _type_root(new_type)
    integer_rank = {
        "TINYINT": 1, "INT1": 1, "SMALLINT": 2, "INT2": 2,
        "INT": 3, "INTEGER": 3, "INT4": 3, "BIGINT": 4, "INT8": 4,
    }
    if old_root in integer_rank and new_root in integer_rank:
        return integer_rank[new_root] >= integer_rank[old_root]

    old_string = re.fullmatch(r"(?is)(CHAR|VARCHAR)\s*\(\s*(\d+)\s*\)", old_type)
    new_string = re.fullmatch(r"(?is)(CHAR|VARCHAR)\s*\(\s*(\d+)\s*\)", new_type)
    if old_string and new_string and old_string.group(1).upper() == new_string.group(1).upper():
        old_width = old_string.group(2).lstrip("0") or "0"
        new_width = new_string.group(2).lstrip("0") or "0"
        return (len(new_width), new_width) >= (len(old_width), old_width)
    if (old_root == "VARCHAR" and new_root in {"STRING", "TEXT"}
            or old_root in {"STRING", "TEXT"} and new_root in {"STRING", "TEXT"}):
        return True

    old_decimal = re.fullmatch(
        r"(?is)(DECIMAL(?:V[23]?|32|64|128|256)?|NUMERIC)"
        r"\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)", old_type)
    new_decimal = re.fullmatch(
        r"(?is)(DECIMAL(?:V[23]?|32|64|128|256)?|NUMERIC)"
        r"\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)", new_type)
    if (old_decimal and new_decimal
            and old_decimal.group(1).upper() == new_decimal.group(1).upper()):
        old_precision, old_scale = int(old_decimal.group(2)), int(old_decimal.group(3))
        new_precision, new_scale = int(new_decimal.group(2)), int(new_decimal.group(3))
        return (new_precision - new_scale >= old_precision - old_scale
                and new_scale >= old_scale)
    return False


def _rebuild_modified_table(session: DorisSession, record: TableMetadata,
                            columns: list[ColumnMetadata],
                            key_columns: list[str]) -> None:
    physical = record["physical"]
    replacement = "_doris_rebuild_" + uuid.uuid4().hex
    definitions = []
    for column in columns:
        definition = f"{_quote(column['name'])} {_sqlite_type(column['type'])}"
        if not column["nullable"] and not column.get("auto_increment"):
            definition += " NOT NULL"
        if column["default"] is not None:
            definition += f" DEFAULT {column['default']}"
        if _type_root(column["type"]) == "LARGEINT":
            quoted_name = _quote(column["name"])
            definition += f" CHECK (DORIS_LARGEINT_VALID({quoted_name}) = 1)"
        definitions.append(definition)
    if record["key_model"] == "UNIQUE":
        definitions.append(
            "UNIQUE (" + ", ".join(_quote(name) for name in key_columns) + ")")
    index_and_trigger_sql = [row[0] for row in session.conn.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name = ? "
        "AND type IN ('index', 'trigger') AND sql IS NOT NULL ORDER BY type, name",
        (physical,))]
    names = ", ".join(_quote(column["name"]) for column in columns)
    session.conn.execute(
        f"CREATE TABLE {_quote(replacement)} ({', '.join(definitions)})")
    session.conn.execute(
        f"INSERT INTO {_quote(replacement)} ({names}) "
        f"SELECT {names} FROM {_quote(physical)}")
    session.conn.execute(f"DROP TABLE {_quote(physical)}")
    session.conn.execute(
        f"ALTER TABLE {_quote(replacement)} RENAME TO {_quote(physical)}")
    for statement in index_and_trigger_sql:
        session.conn.execute(statement)


def _render_create_sql(table_name: str, columns: list[ColumnMetadata],
                       key_columns: list[str], key_model: str, *,
                       create_options: tuple[str, str] = ("", "")) -> str:
    declarations = []
    for column in columns:
        declaration = f"`{column['name'].replace('`', '``')}` {column['type']}"
        if not column["nullable"]:
            declaration += " NOT NULL"
        if column["default"] is not None:
            declaration += f" DEFAULT {column['default']}"
        if column.get("auto_increment"):
            declaration += " AUTO_INCREMENT"
        if comment := column.get("comment"):
            declaration += " COMMENT '" + comment.replace("'", "''") + "'"
        declarations.append(declaration)
    keys = ", ".join(f"`{name.replace('`', '``')}`" for name in key_columns)
    table = table_name.replace("`", "``")
    before_key, after_key = create_options
    rendered = f"CREATE TABLE `{table}` ({', '.join(declarations)})"
    if before_key:
        rendered += f" {before_key}"
    if key_columns:
        rendered += f"\n{key_model} KEY({keys})"
    if after_key:
        rendered += f" {after_key}"
    return rendered


def _rollback_savepoint(conn: sqlite3.Connection, name: str) -> None:
    if not conn.in_transaction:
        return
    try:
        conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
        conn.execute(f"RELEASE SAVEPOINT {name}")
    except sqlite3.OperationalError as exc:
        if "no such savepoint" not in str(exc).lower():
            raise


@contextmanager
def _savepoint(conn: sqlite3.Connection, name: str) -> Iterator[None]:
    conn.execute(f"SAVEPOINT {name}")
    try:
        yield
    except BaseException:
        _rollback_savepoint(conn, name)
        raise
    else:
        conn.execute(f"RELEASE SAVEPOINT {name}")


def _explicit_nullable_columns(text: str) -> set[str]:
    """Return casefolded column names that explicitly declared NULL (outside DEFAULT)."""
    result: set[str] = set()
    for raw in _split_top_level(text):
        part = raw.strip()
        if not part:
            continue
        name, position = _read_identifier(part, 0)
        rest = part[position:].strip()
        match = re.match(
            r"(?is)^([A-Za-z][A-Za-z0-9_]*(?:\s*<[^>]*>)?(?:\s*\([^()]*\))?)(.*)$",
            rest)
        if not match:
            continue
        suffix = match.group(2).strip()
        _comment, suffix = _extract_column_comment(suffix)
        tokens = _tokens(suffix)
        for index, token in enumerate(tokens):
            if token.kind == "word" and token.value.upper() == "DEFAULT":
                break
            if token.kind == "word" and token.value.upper() == "NULL":
                if not (index > 0 and tokens[index - 1].kind == "word"
                        and tokens[index - 1].value.upper() == "NOT"):
                    result.add(name.casefold())
                    break
    return result


def _parse_columns(text: str) -> tuple[list[ColumnMetadata], list[str]]:
    metadata: list[ColumnMetadata] = []
    definitions: list[str] = []
    for raw in _split_top_level(text):
        part = raw.strip()
        if not part:
            continue
        name, position = _read_identifier(part, 0)
        rest = part[position:].strip()
        match = re.match(
            r"(?is)^([A-Za-z][A-Za-z0-9_]*(?:\s*<[^>]*>)?(?:\s*\([^()]*\))?)(.*)$",
            rest)
        if not match:
            raise DorisError(f"无法解析列定义：{part}", code=1064, sqlstate="42000")
        type_name = match.group(1).strip().upper()
        sql_type = _sqlite_type(type_name)
        suffix = match.group(2).strip()
        suffix_tokens = _tokens(suffix)
        auto_tokens = [token for token in suffix_tokens
                       if token.kind == "word"
                       and token.value.upper() == "AUTO_INCREMENT"]
        if len(auto_tokens) > 1:
            raise DorisError("AUTO_INCREMENT 列定义重复", code=1235,
                             sqlstate="42000")
        auto_increment = bool(auto_tokens)
        if auto_increment and _type_root(type_name) not in _AUTO_INCREMENT_INTEGER_TYPES:
            raise DorisError("AUTO_INCREMENT 只支持标量整数类型", code=1235,
                             sqlstate="42000")
        if auto_increment:
            token = auto_tokens[0]
            suffix = suffix[:token.start] + suffix[token.end:]
        comment, suffix = _extract_column_comment(suffix)
        not_null, default = _parse_column_suffix(suffix)
        if auto_increment and default is not None:
            raise DorisError("AUTO_INCREMENT 列不支持 DEFAULT", code=1235,
                             sqlstate="42000")
        column: ColumnMetadata = {
            "name": name,
            "type": type_name,
            "nullable": not not_null and not auto_increment,
            "default": default,
        }
        if auto_increment:
            column["auto_increment"] = True
        if comment is not None:
            column["comment"] = comment
        metadata.append(column)
        definition = f"{_quote(name)} {sql_type}"
        if not_null:
            definition += " NOT NULL"
        if default is not None:
            definition += f" DEFAULT {default}"
        if _type_root(type_name) == "LARGEINT":
            quoted_name = _quote(name)
            definition += f" CHECK (DORIS_LARGEINT_VALID({quoted_name}) = 1)"
        if _type_root(type_name) == "BITMAP":
            quoted_name = _quote(name)
            definition += f" CHECK (DORIS_BITMAP_VALID({quoted_name}) = 1)"
        definitions.append(definition)
    if not metadata:
        raise DorisError("表至少需要一列", code=1064, sqlstate="42000")
    return metadata, definitions


def _extract_column_comment(suffix: str) -> tuple[str | None, str]:
    tokens = _tokens(suffix)
    for index, token in enumerate(tokens):
        if token.kind != "word" or token.value.upper() != "COMMENT":
            continue
        if index + 2 != len(tokens) or tokens[index + 1].kind not in {"string", "identifier"}:
            raise DorisError("列 COMMENT 语法错误", code=1064, sqlstate="42000")
        return tokens[index + 1].value, suffix[:token.start].strip()
    return None, suffix.strip()


def _parse_column_suffix(suffix: str) -> tuple[bool, str | None]:
    tokens = _tokens(suffix)
    if any(token.kind == "word" and token.value.upper() == "UNSIGNED" for token in tokens):
        raise DorisError("DorisCompat v1 暂不支持 UNSIGNED 列类型", code=1235,
                         sqlstate="42000")
    default_token = next((token for token in tokens
                          if token.kind == "word" and token.value.upper() == "DEFAULT"), None)
    if default_token is None:
        return _parse_null_constraints(suffix), None
    not_null = _parse_null_constraints(suffix[:default_token.start])
    default_text = suffix[default_token.end:].strip()
    default_tokens = _tokens(default_text)
    if (len(default_tokens) >= 2
            and default_tokens[-2].kind == "word"
            and default_tokens[-2].value.upper() == "NOT"
            and default_tokens[-1].kind == "word"
            and default_tokens[-1].value.upper() == "NULL"):
        not_null = True
        default_text = default_text[:default_tokens[-2].start].rstrip()
    if not default_text:
        raise DorisError("DEFAULT 缺少值", code=1064, sqlstate="42000")
    return not_null, _normalize_default(default_text)


def _parse_null_constraints(text: str) -> bool:
    tokens = _tokens(text)
    not_null = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if (token.kind == "word" and token.value.upper() == "NOT"
                and index + 1 < len(tokens)
                and tokens[index + 1].kind == "word"
                and tokens[index + 1].value.upper() == "NULL"):
            not_null = True
            index += 2
        elif token.kind == "word" and token.value.upper() == "NULL":
            index += 1
        else:
            raise DorisError(f"列约束暂不支持：{text[token.start:]}", code=1235,
                             sqlstate="42000")
    return not_null


def _normalize_default(value: str) -> str:
    value = value.strip()
    if value[0] in "'\"":
        parsed, end = _quoted(value, 0, string_literal=True)
        if value[end:].strip():
            raise DorisError("DEFAULT 后有不支持的表达式", code=1235,
                             sqlstate="42000")
        return _sqlite_string_literal(parsed)
    if re.fullmatch(r"(?i)NULL|TRUE|FALSE|CURRENT_TIMESTAMP|CURRENT_DATE|CURRENT_TIME", value):
        return value.upper()
    if re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", value):
        return value
    if value.startswith("("):
        inner, end = _parenthesized(value, 0)
        if not value[end:].strip() and re.fullmatch(
                r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", inner.strip()):
            return f"({inner.strip()})"
    raise DorisError("DEFAULT 只支持 NULL、布尔、数字、字符串和当前时间", code=1235,
                     sqlstate="42000")


def _parse_create_tail(tail: str) -> tuple[str, list[str], str]:
    remaining = tail.strip()
    model_match = re.search(r"(?is)\b(DUPLICATE|UNIQUE|AGGREGATE|PRIMARY)\s+KEY\s*\(",
                            remaining)
    if model_match is None:
        raise DorisError("首版只支持显式 DUPLICATE 或 UNIQUE KEY 表", code=1235,
                         sqlstate="42000")
    key_model = model_match.group(1).upper()
    if key_model not in {"DUPLICATE", "UNIQUE"}:
        raise DorisError(f"首版不支持 {key_model} KEY 表", code=1235,
                         sqlstate="42000")
    open_position = remaining.find("(", model_match.start())
    key_text, close_position = _parenthesized(remaining, open_position)
    key_items = _split_top_level(key_text)
    if not key_items or any(not item.strip() for item in key_items):
        raise DorisError(f"{key_model} KEY 列不能为空或重复", code=1064,
                         sqlstate="42000")
    key_columns = []
    for item in key_items:
        name, item_end = _read_identifier(item, 0)
        if item[item_end:].strip():
            raise DorisError(f"{key_model} KEY 列定义语法错误", code=1064,
                             sqlstate="42000")
        key_columns.append(name)
    if len({name.casefold() for name in key_columns}) != len(key_columns):
        raise DorisError(f"{key_model} KEY 列不能为空或重复", code=1064,
                         sqlstate="42000")
    remaining = remaining[:model_match.start()] + remaining[close_position:]
    remaining = _strip_create_options(remaining)
    if remaining.strip():
        raise DorisError(f"CREATE TABLE 选项暂不支持：{remaining.strip()}",
                         code=1235, sqlstate="42000")
    return key_model, key_columns, remaining


def _strip_create_options(tail: str) -> str:
    remaining = tail
    while True:
        remaining = remaining.lstrip()
        if not remaining:
            return ""
        match = re.match(r"(?is)^ENGINE\s*=\s*OLAP\b", remaining)
        if match:
            remaining = remaining[match.end():]
            continue
        match = re.match(
            r"(?is)^DISTRIBUTED\s+BY\s+(?:HASH\s*\([^)]*\)|RANDOM)\s+BUCKETS\s+(?:\d+|AUTO)\b",
            remaining)
        if match:
            remaining = remaining[match.end():]
            continue
        match = re.match(r"(?is)^PARTITION\s+BY\s+RANGE\s*\(", remaining)
        if match:
            _, end = _parenthesized(remaining, match.end() - 1)
            position = _skip_space(remaining, end)
            if position < len(remaining) and remaining[position] == "(":
                _, end = _parenthesized(remaining, position)
            else:
                raise DorisError("PARTITION BY RANGE 缺少分区定义", code=1064,
                                 sqlstate="42000")
            remaining = remaining[end:]
            continue
        match = re.match(r"(?is)^PROPERTIES\s*\(", remaining)
        if match:
            _, end = _parenthesized(remaining, match.end() - 1)
            remaining = remaining[end:]
            continue
        match = re.match(r"(?is)^COMMENT\s+(['\"])", remaining)
        if match:
            _, end = _quoted(remaining, match.end() - 1,
                             string_literal=match.group(1) == "'")
            remaining = remaining[end:]
            continue
        raise DorisError(f"CREATE TABLE 选项暂不支持：{remaining}",
                         code=1235, sqlstate="42000")


def _sqlite_type(type_name: str) -> str:
    base = _type_root(type_name)
    integer_types = {"TINYINT", "SMALLINT", "INT", "INTEGER", "BIGINT",
                     "BOOLEAN", "BOOL", "YEAR", "INT1", "INT2", "INT4", "INT8"}
    float_types = {"FLOAT", "DOUBLE", "REAL"}
    decimal_types = _DECIMAL_TYPES
    text_types = {
        "CHAR", "VARCHAR", "STRING", "TEXT", "DATE", "DATEV2",
        "DATETIME", "DATETIMEV2", "TIME", "TIMEV2", "JSON", "JSONB",
        "IPV4", "IPV6", "VARIANT", "LARGEINT",
    }
    complex_types = {"ARRAY", "MAP", "STRUCT"}
    if base in {"HLL", "AGG_STATE", "QUANTILE_STATE"}:
        raise DorisError(f"DorisCompat v1 不支持 {base} 类型", code=1235,
                         sqlstate="42000")
    if base == "BITMAP":
        return "BLOB"
    if base in complex_types:
        if "<" not in type_name or not type_name.endswith(">"):
            raise DorisError(f"{base} 类型需要元素/字段定义", code=1064,
                             sqlstate="42000")
        return "TEXT"
    if base in integer_types:
        return "INTEGER"
    if base in float_types:
        return "REAL"
    if base in decimal_types:
        precision = re.fullmatch(
            r"(?is)(?:DECIMAL(?:V[23]?|32|64|128|256)?|NUMERIC)"
            r"\s*\(\s*(\d+)(?:\s*,\s*(\d+))?\s*\)", type_name)
        if "(" in type_name and precision is None:
            raise DorisError(f"DECIMAL 精度声明无效：{type_name}", code=1235,
                             sqlstate="42000")
        if precision:
            precision_text = precision.group(1).lstrip("0") or "0"
            scale_text = (precision.group(2) or "0").lstrip("0") or "0"
            if len(precision_text) > 2 or len(scale_text) > 2:
                raise DorisError(f"DECIMAL 精度超出 v1 范围：{type_name}", code=1235,
                                 sqlstate="42000")
            digits = int(precision_text)
            scale = int(scale_text)
            maximum = _DECIMAL_PRECISION_LIMITS.get(base, 38)
            if digits < 1 or digits > maximum or scale > digits:
                raise DorisError(f"DECIMAL 精度超出 v1 范围：{type_name}", code=1235,
                                 sqlstate="42000")
        return "TEXT COLLATE DORIS_DECIMAL"
    if base == "TIMEV2":
        fractional = re.fullmatch(r"(?is)TIMEV2\s*\(\s*(\d+)\s*\)", type_name)
        if "(" in type_name:
            fractional_digits = (fractional.group(1).lstrip("0")
                                 if fractional is not None else "")
            if (fractional is None or len(fractional_digits) > 1
                    or int(fractional_digits or "0") > 6):
                raise DorisError(f"TIMEV2 精度超出 v1 范围：{type_name}", code=1235,
                                 sqlstate="42000")
        return "TEXT"
    if base == "LARGEINT":
        return "TEXT COLLATE DORIS_LARGEINT"
    if base in text_types:
        return "TEXT"
    raise DorisError(f"DorisCompat v1 不支持列类型：{type_name}", code=1235,
                     sqlstate="42000")


def _sqlite_value_too_big(error: sqlite3.Error) -> bool:
    message = str(error).lower()
    return "too big" in message or "too large" in message


def _apply_replacements(statement: str,
                       replacements: list[tuple[int, int, str]]) -> str:
    if not replacements:
        return statement
    parts = []
    cursor = 0
    for start, end, replacement in sorted(replacements, key=lambda item: item[0]):
        if start < cursor:
            continue
        parts.extend((statement[cursor:start], replacement))
        cursor = end
    parts.append(statement[cursor:])
    return "".join(parts)


def _validate_like_patterns(statement: str, *, bound_parameters: bool = False) -> None:
    tokens = _tokens(statement)
    boundaries = {"AND", "OR", "WHERE", "GROUP", "HAVING", "QUALIFY", "ORDER", "LIMIT",
                  "ON", "JOIN", "FROM", "UNION", "INTERSECT", "EXCEPT"}
    allowed_following = boundaries | {"AS", "IS", "WHEN", "THEN", "ELSE", "END"}
    for index, operator in enumerate(tokens):
        if operator.kind != "word" or operator.value.upper() != "LIKE":
            continue
        pattern_index = index + 1
        if (pattern_index + 3 < len(tokens)
                and tokens[pattern_index].kind == "word"
                and tokens[pattern_index].value.upper() == "LOWER"
                and tokens[pattern_index + 1].value == "("
                and tokens[pattern_index + 2].kind == "symbol"
                and tokens[pattern_index + 2].value == "?"
                and tokens[pattern_index + 3].value == ")"):
            if not bound_parameters:
                raise DorisError(
                    "DorisCompat v1 的 LIKE 仅支持字符串字面量模式",
                    code=1235, sqlstate="42000")
            following = pattern_index + 4
        else:
            while pattern_index < len(tokens) and tokens[pattern_index].value == "(":
                pattern_index += 1
            if (pattern_index < len(tokens) and tokens[pattern_index].kind == "symbol"
                    and tokens[pattern_index].value == "?"):
                if not bound_parameters:
                    raise DorisError(
                        "DorisCompat v1 的 LIKE 仅支持字符串字面量模式",
                        code=1235, sqlstate="42000")
                following = pattern_index + 1
                while following < len(tokens) and tokens[following].value == ")":
                    following += 1
            elif (pattern_index < len(tokens)
                  and tokens[pattern_index].kind == "string"):
                pattern = tokens[pattern_index]
                raw_literal = statement[pattern.start + 1:pattern.end - 1]
                following = pattern_index + 1
                while following < len(tokens) and tokens[following].value == ")":
                    following += 1
                escaped_wildcard = r"\%" in raw_literal or r"\_" in raw_literal
                if escaped_wildcard:
                    raise DorisError(
                        "LIKE 字面量不支持反斜杠转义；请绑定模式并显式使用 ESCAPE",
                        code=1235, sqlstate="42000")
            else:
                raise DorisError(
                    "DorisCompat v1 的 LIKE 仅支持字符串字面量模式",
                    code=1235, sqlstate="42000")

        if (following < len(tokens) and tokens[following].kind == "word"
                and tokens[following].value.upper() == "ESCAPE"):
            escape_index = following + 1
            if (escape_index >= len(tokens)
                    or tokens[escape_index].kind != "string"
                    or len(tokens[escape_index].value) != 1):
                raise DorisError("LIKE ESCAPE 只支持一个字符的字符串字面量",
                                 code=1235, sqlstate="42000")
            following = escape_index + 1
        if following < len(tokens):
            token = tokens[following]
            if token.kind == "word" and token.value.upper() in allowed_following:
                continue
            if token.kind == "symbol" and token.value in {
                    ",", ";", ")", "=", "<", ">", "!"}:
                continue
            raise DorisError(
                "DorisCompat v1 的 LIKE 暂不支持表达式模式",
                code=1235, sqlstate="42000")


def _rewrite_string_literals(statement: str) -> str:
    replacements = []
    for token in _tokens(statement):
        if token.kind != "string":
            continue
        literal = _sqlite_string_literal(token.value)
        if literal != statement[token.start:token.end]:
            replacements.append((token.start, token.end, literal))
    if not replacements:
        return statement
    parts = []
    cursor = 0
    for start, end, literal in replacements:
        parts.extend((statement[cursor:start], literal))
        cursor = end
    parts.append(statement[cursor:])
    return "".join(parts)


def _delete_statement_details(session: DorisSession, statement: str):
    tokens = _tokens(statement)
    if (len(tokens) < 4 or tokens[0].kind != "word"
            or tokens[0].value.upper() != "DELETE"):
        raise DorisError("DELETE 语法错误", code=1064, sqlstate="42000")
    if (tokens[1].kind != "word" or tokens[1].value.upper() != "FROM"):
        raise DorisError("DorisCompat v1 仅支持 DELETE FROM 单表语法",
                         code=1235, sqlstate="42000")
    if any(token.kind == "word" and token.value.upper() == "RETURNING"
           for token in tokens[2:]):
        raise DorisError("DorisCompat v1 不支持 DELETE RETURNING",
                         code=1235, sqlstate="42000")
    if any(token.kind == "word" and token.value.upper() == "SELECT"
           for token in tokens[2:]):
        raise DorisError("DorisCompat v1 不支持 DELETE 子查询",
                         code=1235, sqlstate="42000")
    if tokens[2].kind not in {"word", "identifier"}:
        raise DorisError("DELETE 目标表语法错误", code=1064, sqlstate="42000")

    database = None
    table_name = tokens[2].value
    target_end_index = 2
    if (len(tokens) > 4 and tokens[3].value == "."
            and tokens[4].kind in {"word", "identifier"}):
        database = table_name
        table_name = tokens[4].value
        target_end_index = 4

    depth = 0
    where_index = None
    for index in range(target_end_index + 1, len(tokens)):
        token = tokens[index]
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth = max(0, depth - 1)
        elif (depth == 0 and token.kind == "word"
              and token.value.upper() == "WHERE"):
            where_index = index
            break
    if where_index is None or where_index + 1 == len(tokens):
        raise DorisError("DELETE 必须包含非空 WHERE 子句",
                         code=1064, sqlstate="42000")

    target_modifiers = tokens[target_end_index + 1:where_index]
    if any(token.kind == "word" and token.value.upper() == "PARTITION"
           for token in target_modifiers):
        raise DorisError("DorisCompat v1 不支持分区 DELETE",
                         code=1235, sqlstate="42000")
    alias = table_name
    if target_modifiers:
        if (len(target_modifiers) == 1
                and target_modifiers[0].kind in {"word", "identifier"}):
            alias = target_modifiers[0].value
        elif (len(target_modifiers) == 2
              and target_modifiers[0].kind == "word"
              and target_modifiers[0].value.upper() == "AS"
              and target_modifiers[1].kind in {"word", "identifier"}):
            alias = target_modifiers[1].value
        else:
            raise DorisError("DorisCompat v1 仅支持单表 DELETE 和目标别名",
                             code=1235, sqlstate="42000")

    selected = _selected_database(session, database)
    if selected.casefold() == INFORMATION_SCHEMA:
        raise DorisError("information_schema 是只读系统数据库",
                         code=1044, sqlstate="42000")
    record = session.table_record(selected, table_name)
    if record is None:
        raise DorisError(f"表不存在：{selected}.{table_name}", code=1146,
                         sqlstate="42S02")
    return (tokens[2].start, tokens[target_end_index].end,
            target_modifiers[-1].end if target_modifiers else tokens[target_end_index].end,
            selected, table_name, alias, record)


def _update_statement_details(session: DorisSession, statement: str):
    tokens = _tokens(statement)
    if len(tokens) < 3 or tokens[0].value.upper() != "UPDATE":
        raise DorisError("UPDATE 语法错误", code=1064, sqlstate="42000")
    target_index = 1
    if tokens[target_index].kind not in {"word", "identifier"}:
        raise DorisError("UPDATE 目标表语法错误", code=1064, sqlstate="42000")
    database = None
    table_name = tokens[target_index].value
    target_end_index = target_index
    if (target_index + 2 < len(tokens) and tokens[target_index + 1].value == "."
            and tokens[target_index + 2].kind in {"word", "identifier"}):
        database = table_name
        table_name = tokens[target_index + 2].value
        target_end_index = target_index + 2

    depth = 0
    set_index = None
    for index in range(target_end_index + 1, len(tokens)):
        token = tokens[index]
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth = max(0, depth - 1)
        elif (depth == 0 and token.kind == "word"
              and token.value.upper() == "SET"):
            set_index = index
            break
    if set_index is None:
        raise DorisError("UPDATE 缺少 SET", code=1064, sqlstate="42000")

    target_modifiers = tokens[target_end_index + 1:set_index]
    if any(token.kind == "word" and token.value.upper() == "PARTITION"
           for token in tokens):
        raise DorisError("DorisCompat v1 不支持分区 UPDATE", code=1235,
                         sqlstate="42000")
    if any(token.value == "," or token.kind == "word"
           and token.value.upper() in {"JOIN", "FROM"}
           for token in target_modifiers):
        raise DorisError("DorisCompat v1 仅支持单表 UPDATE", code=1235,
                         sqlstate="42000")
    depth = 0
    for token in tokens[set_index + 1:]:
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth = max(0, depth - 1)
        elif (depth == 0 and token.kind == "word"
              and token.value.upper() in {"JOIN", "FROM"}):
            raise DorisError("DorisCompat v1 仅支持单表 UPDATE", code=1235,
                             sqlstate="42000")
    if any(token.kind == "word" and token.value.upper() == "RETURNING"
           for token in tokens[set_index + 1:]):
        raise DorisError("DorisCompat v1 不支持 UPDATE RETURNING", code=1235,
                         sqlstate="42000")

    alias = table_name
    if target_modifiers:
        if (len(target_modifiers) == 1
                and target_modifiers[0].kind in {"word", "identifier"}):
            alias = target_modifiers[0].value
        elif (len(target_modifiers) == 2
              and target_modifiers[0].kind == "word"
              and target_modifiers[0].value.upper() == "AS"
              and target_modifiers[1].kind in {"word", "identifier"}):
            alias = target_modifiers[1].value
        else:
            raise DorisError("UPDATE 目标表别名语法错误", code=1064,
                             sqlstate="42000")
    selected = _selected_database(session, database)
    if selected.casefold() == INFORMATION_SCHEMA:
        raise DorisError("information_schema 是只读系统数据库", code=1044,
                         sqlstate="42000")
    record = session.table_record(selected, table_name)
    if record is None:
        raise DorisError(f"表不存在：{selected}.{table_name}", code=1146,
                         sqlstate="42S02")
    target_end = tokens[target_end_index].end
    replacement_end = (target_modifiers[-1].end if target_modifiers else target_end)
    return (tokens[1].start, target_end, replacement_end, set_index,
            selected, table_name, alias, record)


def _rewrite_largeint_update_literals(session: DorisSession,
                                      statement: str) -> str:
    details = _update_statement_details(session, statement)
    set_index, record = details[3], details[7]
    tokens = _tokens(statement)
    replacements = []
    depth = 0
    segment_start = set_index + 1
    for index in range(segment_start, len(tokens) + 1):
        token = tokens[index] if index < len(tokens) else None
        if token is not None and token.value == "(":
            depth += 1
        elif token is not None and token.value == ")":
            depth = max(0, depth - 1)
        boundary = token is None or depth == 0 and (
            token.value == "," or token.kind == "word"
            and token.value.upper() in {"WHERE", "ORDER", "LIMIT"})
        if not boundary:
            continue
        equals = next((candidate for candidate in range(segment_start, index)
                       if tokens[candidate].value == "="), None)
        if equals is not None and equals > segment_start:
            column = _find_column(record["columns"], tokens[equals - 1].value)
            if column is not None and _type_root(column["type"]) == "LARGEINT":
                rhs = tokens[equals + 1:index]
                if rhs:
                    start, end = rhs[0].start, rhs[-1].end
                    replacement = _largeint_literal_replacement(statement[start:end])
                    if replacement is not None:
                        replacements.append((start, end, replacement))
        if token is not None and token.value == ",":
            segment_start = index + 1
        else:
            break
    return _apply_replacements(statement, replacements)


def _rewrite_update_statement(session: DorisSession, statement: str) -> str:
    (target_start, _target_end, replacement_end, set_index,
     database, table_name, alias, record) = _update_statement_details(
         session, statement)
    tokens = _tokens(statement)
    assignments = set()
    depth = 0
    segment_start = set_index + 1
    for index in range(segment_start, len(tokens) + 1):
        token = tokens[index] if index < len(tokens) else None
        if token is not None and token.value == "(":
            depth += 1
        elif token is not None and token.value == ")":
            depth = max(0, depth - 1)
        boundary = (token is None or depth == 0 and (
            token.value == "," or token.kind == "word"
            and token.value.upper() in {"WHERE", "ORDER", "LIMIT"}))
        if not boundary:
            continue
        end_index = index
        equals = next((candidate for candidate in range(segment_start, end_index)
                       if tokens[candidate].value == "="), None)
        if equals is not None:
            lhs = tokens[segment_start:equals]
            if len(lhs) in {3, 5} and all(
                    (part.kind in {"word", "identifier"} if offset % 2 == 0
                     else part.value == ".")
                    for offset, part in enumerate(lhs)):
                qualifier_matches = (
                    len(lhs) == 3 and lhs[0].value.casefold() in {
                        alias.casefold(), table_name.casefold()}
                    or len(lhs) == 5 and database is not None
                    and lhs[0].value.casefold() == database.casefold()
                    and lhs[2].value.casefold() == table_name.casefold())
                if qualifier_matches:
                    assignments.add(segment_start)
        if token is not None and token.value == ",":
            segment_start = index + 1
        elif token is not None:
            break

    replacements = [(target_start, replacement_end,
                     f"{_quote(record['physical'])} AS {_quote(alias)}")]
    target_database = database.casefold() if database else None
    for index, token in enumerate(tokens):
        if token.start < replacement_end or token.kind not in {"word", "identifier"}:
            continue
        if (index + 4 < len(tokens)
                and tokens[index + 1].value == "."
                and tokens[index + 2].kind in {"word", "identifier"}
                and tokens[index + 3].value == "."
                and tokens[index + 4].kind in {"word", "identifier"}
                and target_database == token.value.casefold()
                and table_name.casefold() == tokens[index + 2].value.casefold()):
            if index in assignments:
                replacements.append((token.start, tokens[index + 3].end, ""))
            else:
                replacements.append((token.start, tokens[index + 2].end,
                                     _quote(alias)))
        elif (index + 2 < len(tokens)
              and tokens[index + 1].value == "."
              and tokens[index + 2].kind in {"word", "identifier"}
              and token.value.casefold() in {
                  alias.casefold(), table_name.casefold()}):
            if index in assignments:
                replacements.append((token.start, tokens[index + 1].end, ""))
            elif token.value.casefold() != alias.casefold():
                replacements.append((token.start, token.end, _quote(alias)))
    return _apply_replacements(statement, replacements)


def _rewrite_datetime_casts(statement: str) -> str:
    """Rewrite ``CAST(expr AS DATETIME/DATE)`` so SQLite doesn't truncate to numeric year."""
    tokens = _tokens(statement)
    replacements: list[tuple[int, int, str]] = []
    index = 0
    datetime_types = {"DATETIME", "DATETIMEV2", "TIMESTAMP", "TIMESTAMPV2"}
    date_types = {"DATE", "DATEV2"}
    while index < len(tokens) - 1:
        token = tokens[index]
        if (token.kind != "word" or token.value.upper() != "CAST"
                or tokens[index + 1].value != "("):
            index += 1
            continue
        depth = 0
        closing = None
        as_index = None
        for candidate in range(index + 1, len(tokens)):
            current = tokens[candidate]
            if current.value == "(":
                depth += 1
            elif current.value == ")":
                depth -= 1
                if depth == 0:
                    closing = candidate
                    break
            elif (depth == 1 and current.kind == "word"
                  and current.value.upper() == "AS"):
                as_index = candidate
        if closing is None or as_index is None or as_index + 1 >= closing:
            index += 1
            continue
        type_token = tokens[as_index + 1]
        if type_token.kind != "word":
            index += 1
            continue
        type_name = type_token.value.upper()
        type_end = as_index + 2
        if (type_end + 2 < closing
                and tokens[type_end].value == "("
                and tokens[type_end + 1].value.isdigit()
                and tokens[type_end + 2].value == ")"):
            type_end += 3
        if type_end != closing:
            index += 1
            continue
        if type_name in datetime_types:
            func = "DORIS_CAST_DATETIME"
        elif type_name in date_types:
            func = "DORIS_CAST_DATE"
        else:
            index += 1
            continue
        inner = statement[tokens[index + 1].end:tokens[as_index].start].strip()
        replacements.append((
            token.start,
            tokens[closing].end,
            f"{func}({_rewrite_datetime_casts(inner)})",
        ))
        index = closing + 1
    return _apply_replacements(statement, replacements)


def _rewrite_datetime_units(statement: str) -> str:
    tokens = _tokens(statement)
    replacements = []
    unit_arguments = {"TIMESTAMPDIFF": 0, "TIMESTAMPADD": 0, "DATE_TRUNC": 1}
    for index, token in enumerate(tokens[:-1]):
        if (token.kind != "word" or token.value.upper() not in unit_arguments
                or tokens[index + 1].value != "("):
            continue
        depth = 0
        closing = None
        for candidate in range(index + 1, len(tokens)):
            if tokens[candidate].value == "(":
                depth += 1
            elif tokens[candidate].value == ")":
                depth -= 1
                if depth == 0:
                    closing = candidate
                    break
        if closing is None:
            continue
        opening = tokens[index + 1]
        spans = _split_top_level_spans(statement[opening.end:tokens[closing].start])
        argument = unit_arguments[token.value.upper()]
        if argument >= len(spans):
            continue
        start, end = spans[argument]
        raw = statement[opening.end + start:opening.end + end]
        unit_tokens = _tokens(raw)
        if (len(unit_tokens) == 1 and unit_tokens[0].kind == "word"
                and raw.strip() == unit_tokens[0].value):
            leading = len(raw) - len(raw.lstrip())
            trailing_end = len(raw.rstrip())
            replacements.append((opening.end + start + leading,
                                 opening.end + start + trailing_end,
                                 _sql_string(unit_tokens[0].value)))
    return _apply_replacements(statement, replacements)


def _reject_exact_numeric_arithmetic(session: DorisSession, statement: str) -> None:
    tokens = _tokens(statement)
    tables, aliases = _referenced_tables(session, statement)
    exact_types = _DECIMAL_TYPES | {"LARGEINT"}
    arithmetic = _DECIMAL_ARITHMETIC_OPERATORS
    for index, token in enumerate(tokens):
        if token.kind not in {"word", "identifier"}:
            continue
        end = index
        type_name = None
        if (index + 4 < len(tokens) and tokens[index + 1].value == "."
                and tokens[index + 2].kind in {"word", "identifier"}
                and tokens[index + 3].value == "."
                and tokens[index + 4].kind in {"word", "identifier"}):
            record = session.table_record(token.value, tokens[index + 2].value)
            type_name = _column_type(record, tokens[index + 4].value)
            end = index + 4
        elif (index + 2 < len(tokens) and tokens[index + 1].value == "."
              and tokens[index + 2].kind in {"word", "identifier"}):
            record = aliases.get(token.value.casefold())
            type_name = _column_type(record, tokens[index + 2].value)
            end = index + 2
        else:
            type_name = _column_type_unqualified(tables, token.value)
        if type_name is None or _type_root(type_name) not in exact_types:
            continue
        start = index
        while True:
            changed = False
            if start > 0 and tokens[start - 1].value == "(":
                depth = 0
                for closing in range(start - 1, len(tokens)):
                    if tokens[closing].value == "(":
                        depth += 1
                    elif tokens[closing].value == ")":
                        depth -= 1
                        if depth == 0:
                            start, end = start - 1, max(end, closing)
                            changed = True
                            break
            if end + 1 < len(tokens) and tokens[end + 1].value == ")":
                depth = 0
                for opening in range(end + 1, -1, -1):
                    if tokens[opening].value == ")":
                        depth += 1
                    elif tokens[opening].value == "(":
                        depth -= 1
                        if depth == 0 and opening <= start:
                            start, end = opening, end + 1
                            changed = True
                            break
            if not changed:
                break
        left_operator = (start > 0 and tokens[start - 1].kind == "symbol"
                         and tokens[start - 1].value in arithmetic)
        right_operator = (end + 1 < len(tokens)
                          and tokens[end + 1].kind == "symbol"
                          and tokens[end + 1].value in arithmetic)
        if left_operator or right_operator:
            raise DorisError(
                f"DorisCompat v1 暂不支持 { _type_root(type_name) } 算术表达式",
                code=1235, sqlstate="42000")


def _rewrite_memory_block_relation(session: DorisSession, statement: str) -> str:
    """Rewrite the fixed USL memory_block TVF shape into a connection-local table."""
    tokens = _tokens(statement)
    matches = []
    for index, token in enumerate(tokens):
        if (token.kind != "word" or token.value.upper() not in {"FROM", "JOIN"}
                or index + 10 >= len(tokens)):
            continue
        relation = tokens[index + 1:index + 11]
        if not (relation[0].kind == "word" and relation[0].value.casefold() == "memory_block"
                and relation[1].value == "(" and relation[2].kind == "identifier"
                and relation[2].value.casefold() == "session_id" and relation[3].value == "="
                and relation[4].kind in {"string", "identifier"} and relation[5].value == ","
                and relation[6].kind == "identifier" and relation[6].value.casefold() == "name"
                and relation[7].value == "=" and relation[8].kind in {"string", "identifier"}
                and relation[9].value == ")"):
            continue
        matches.append((token, relation[4].value, relation[8].value, relation[9]))
    calls = [token for index, token in enumerate(tokens[:-1])
             if token.kind == "word" and token.value.casefold() == "memory_block"
             and tokens[index + 1].value == "("]
    if not matches:
        if calls:
            raise DorisError("memory_block 仅支持命名 session_id 和 name 的 FROM/JOIN 读取", code=1235, sqlstate="42000")
        return statement
    if len(matches) != 1 or len(calls) != 1:
        raise DorisError("每条查询只支持一个 memory_block", code=1235, sqlstate="42000")
    keyword, session_id, name, closing = matches[0]
    physical = session.materialize_memory_block(session_id, name)
    return statement[:keyword.start] + f'{keyword.value} "{physical}"' + statement[closing.end:]



_MYSQL_ASYNC_SERVER_VARIABLES = {
    "socket": ("VARCHAR", "CAST(NULL AS TEXT)"),
    "max_allowed_packet": ("BIGINT", None),
    "wait_timeout": ("BIGINT", None),
}


def _mysql_async_server_variable_tokens(tokens: list[_Token], start: int) -> tuple[str, int]:
    """Parse one ``@@[session.|global.]name`` token sequence."""
    if (start + 2 >= len(tokens) or tokens[start].value != "@"
            or tokens[start + 1].value != "@" or tokens[start + 2].kind != "word"
            or tokens[start].end != tokens[start + 1].start
            or tokens[start + 1].end != tokens[start + 2].start):
        raise DorisError("DorisCompat v1 不支持 MySQL 用户变量或此服务器变量语法",
                         code=1193, sqlstate="HY000")
    end = start + 3
    name = tokens[start + 2].value.casefold()
    if (name in {"session", "global"} and end + 1 < len(tokens)
            and tokens[end].value == "." and tokens[end - 1].end == tokens[end].start
            and tokens[end].end == tokens[end + 1].start
            and tokens[end + 1].kind == "word"):
        name = tokens[end + 1].value.casefold()
        end += 2
    if name not in _MYSQL_ASYNC_SERVER_VARIABLES:
        raise DorisError(f"Unknown system variable '{name}'", code=1193,
                         sqlstate="HY000")
    return name, end


def _mysql_async_server_variable(tokens: list[_Token]) -> str | None:
    """Return the supported ``@@`` variable name, rejecting every other @ form."""
    if not any(token.value == "@" for token in tokens):
        return None
    name, end = _mysql_async_server_variable_tokens(tokens, 0)
    if end != len(tokens):
        raise DorisError("DorisCompat v1 不支持此 MySQL 服务器变量语法",
                         code=1193, sqlstate="HY000")
    return name


def _rewrite_mysql_async_server_variables(session: DorisSession, statement: str) -> str:
    """Rewrite the three mysql_async startup variables outside literals/comments only."""
    tokens = _tokens(statement)
    replacements = []
    index = 0
    while index < len(tokens):
        if tokens[index].value != "@":
            index += 1
            continue
        name, end = _mysql_async_server_variable_tokens(tokens, index)
        _type_name, replacement = _MYSQL_ASYNC_SERVER_VARIABLES[name]
        if replacement is None:
            value = (session.mysql_max_allowed_packet
                     if name == "max_allowed_packet" else session.mysql_wait_timeout)
            replacement = f"CAST({value} AS INTEGER)"
        replacements.append((tokens[index].start, tokens[end - 1].end, replacement))
        index = end
    return _apply_replacements(statement, replacements)


# ---------------------------------------------------------------------------
# 跨类型比较谓词改写。语义全部以真实 Doris 4.1.5 实测为准：
# - 文本列 × 数值：整串严格解析为精确十进制（失败为 NULL），双方精确比较；
# - 文本列 × DOUBLE 列、DOUBLE/FLOAT 列 × 数值：双方转 DOUBLE；
# - FLOAT 列 × 字符串：字符串按 32 位 FLOAT 解析（实测 flt = '16777217' 命中）；
# - LARGEINT 列：与整数/字符串/参数按精确十进制比较（实测 2^53 邻域不失真）；
# - DATE/DATETIME 列：双方归一化为微秒整数键（DATE 提升为当天零点）；
# - BOOLEAN 列 × 字符串：trim 后按 true/false 词表（1/0/t/f/true/false/yes/no/on/off）；
# - JSON 列参与比较/JSON 列 IN 字符串、IPV4/IPV6 列 × 数值：与 Doris 一致报 1235。
# ---------------------------------------------------------------------------
_TEXT_TYPE_ROOTS = frozenset({"VARCHAR", "CHAR", "STRING", "TEXT"})
_DATE_TYPE_ROOTS = frozenset({"DATE", "DATEV2", "DATETIME", "DATETIMEV2"})
_BOOL_TYPE_ROOTS = frozenset({"BOOLEAN", "BOOL"})
_INT_TYPE_ROOTS = frozenset({"TINYINT", "SMALLINT", "INT", "INTEGER", "BIGINT",
                             "INT1", "INT2", "INT4", "INT8"})
_FLOAT_TYPE_ROOTS = frozenset({"FLOAT", "DOUBLE", "REAL"})
_JSON_TYPE_ROOTS = frozenset({"JSON", "JSONB"})
_IP_TYPE_ROOTS = frozenset({"IPV4", "IPV6"})
_DECIMAL_TYPE_ROOT_PATTERN = re.compile(
    r"(?is)^(?:DECIMAL(?:V[23]?|32|64|128|256)?|NUMERIC)\b")
_NUMBER_LITERAL_GRAMMAR = re.compile(
    r"[+-]?(?:(?:[0-9]+(?:\.[0-9]*)?)|(?:\.[0-9]+))(?:[eE][+-]?[0-9]+)?")
_COMPARISON_BOUNDARY_WORDS = frozenset({
    "AND", "OR", "NOT", "IS", "IN", "LIKE", "BETWEEN", "WHERE", "HAVING",
    "ON", "WHEN", "THEN", "ELSE", "BY", "SELECT", "DISTINCT", "ASC", "DESC",
    "XOR", "QUALIFY", "COLLATE", "ESCAPE", "REGEXP", "GLOB", "USING",
})
_COMPARISON_TAIL_WORDS = frozenset({
    "AND", "OR", "NOT", "IS", "IN", "LIKE", "BETWEEN", "THEN", "ELSE", "END",
    "AS", "ASC", "DESC", "ORDER", "GROUP", "HAVING", "LIMIT", "OFFSET",
    "WHEN", "WHERE", "QUALIFY", "UNION", "INTERSECT", "EXCEPT", "COLLATE",
    "JOIN", "ON", "USING", "FROM", "XOR", "REGEXP", "GLOB", "ESCAPE", "BY",
})
_NON_OPERAND_WORDS = frozenset({
    "AND", "OR", "NOT", "IS", "IN", "LIKE", "BETWEEN", "CASE", "WHEN", "THEN",
    "ELSE", "END", "SELECT", "FROM", "WHERE", "AS", "ON", "BY", "ASC", "DESC",
    "DISTINCT", "HAVING", "LIMIT", "OFFSET", "ORDER", "GROUP", "UNION",
    "INTERSECT", "EXCEPT", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER", "CROSS",
    "FULL", "USING", "COLLATE", "ESCAPE", "REGEXP", "GLOB", "XOR", "EXISTS",
    "ROWS", "RANGE", "UNBOUNDED", "PRECEDING", "FOLLOWING", "CURRENT",
    "PARTITION", "OVER", "QUALIFY", "SET", "VALUES", "WITH", "ALL", "DIV",
    "MOD", "INTERVAL", "TO",
})
_COMPARISON_VALUE_KINDS = frozenset(
    {"number", "boolword", "param-int", "param-float"})
_COMPARISON_NUMERIC_COLUMN_CATEGORIES = frozenset({"int", "float", "li"})
# 实测 Doris 4.1.5：文本列与数字字面量比较时按 decimalv3(38,6) cast；
# 字面量整数部分超过 32 位时溢出（规划期恒假，实测 5e37/9.99e37/33 位整数
# 均为 VEMPTYSET）；|值| >= 1e38 时转 double 语义（EXPLAIN 二分实测：
# 9.99e37 恒假，1e38/-1e38/1.2e38/1e127 均为 CAST(vc AS double)）。
_COMPARISON_DOUBLE_FALLBACK_LIMIT = Decimal("1e38")
_COMPARISON_DOUBLE_FALLBACK_LIMIT_FLOAT = 1e38
_COMPARISON_INTEGER_TEXT = re.compile(r"[+-]?[0-9]+")
_COMPARISON_PROJECTION_END_WORDS = frozenset({
    "FROM", "WHERE", "GROUP", "HAVING", "LIMIT", "OFFSET", "QUALIFY",
    "ORDER", "UNION", "INTERSECT", "EXCEPT",
})


def _comparison_type_category(root: str) -> str:
    root = _type_root(root)
    if root in _TEXT_TYPE_ROOTS:
        return "text"
    if root in _DATE_TYPE_ROOTS:
        return "date"
    if root in _BOOL_TYPE_ROOTS:
        return "bool"
    if root in _INT_TYPE_ROOTS:
        return "int"
    if root in _FLOAT_TYPE_ROOTS:
        return "float"
    if root == "LARGEINT":
        return "li"
    if root in _JSON_TYPE_ROOTS:
        return "json"
    if root in _IP_TYPE_ROOTS:
        return "ip"
    if _DECIMAL_TYPE_ROOT_PATTERN.match(root):
        return "dec"
    return "other"


def _comparison_operand_is_numeric(operand: dict) -> bool:
    if operand["kind"] in _COMPARISON_VALUE_KINDS:
        return True
    return (operand["kind"] == "column"
            and _comparison_type_category(operand["root"])
            in _COMPARISON_NUMERIC_COLUMN_CATEGORIES)


def _comparison_boundary_before(tokens: list[_Token], index: int) -> bool:
    if index < 0:
        return True
    token = tokens[index]
    if token.kind == "symbol" and token.value in {
            "(", ",", "=", "<", ">", "<=", ">=", "<>", "!="}:
        return True
    return (token.kind == "word"
            and token.value.upper() in _COMPARISON_BOUNDARY_WORDS)


def _comparison_boundary_after(tokens: list[_Token], index: int) -> bool:
    if index >= len(tokens):
        return True
    token = tokens[index]
    if token.kind == "symbol" and token.value in {
            ")", ",", ";", "=", "<", ">", "<=", ">=", "<>", "!="}:
        return True
    return (token.kind == "word"
            and token.value.upper() in _COMPARISON_TAIL_WORDS)


def _comparison_param_kind(value) -> str:
    if value is None:
        return "param-null"
    if isinstance(value, bool) or isinstance(value, int):
        return "param-int"
    if isinstance(value, float):
        return "param-float"
    if isinstance(value, str):
        return "param-str"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "param-bytes"
    return "param-unknown"


def _comparison_param_operand(tokens: list[_Token], index: int,
                              parameter_values, param_prefix: list[int]) -> dict:
    position = param_prefix[index]
    if parameter_values is not None and position < len(parameter_values):
        value = parameter_values[position]
    else:
        # PREPARE 校验以 (0,)*n 整数占位执行改写，与运行时占位一致。
        value = 0
    return {"kind": _comparison_param_kind(value), "start": tokens[index].start,
            "end": tokens[index].end, "start_index": index, "end_index": index,
            "value": value}


def _comparison_number_is_huge(operand: dict, statement: str) -> bool:
    """数字字面量是否 |值| >= 1e38（实测：此时 Doris 对文本列转 double）。"""
    if operand["kind"] != "number":
        return False
    text = statement[operand["start"]:operand["end"]].strip()
    if not _NUMBER_LITERAL_GRAMMAR.fullmatch(text):
        return False
    try:
        return Decimal(text).copy_abs() >= _COMPARISON_DOUBLE_FALLBACK_LIMIT
    except (InvalidOperation, ValueError):
        return False


def _comparison_operand_is_huge_double(operand: dict, statement: str) -> bool:
    if operand["kind"] == "number":
        return _comparison_number_is_huge(operand, statement)
    if operand["kind"] == "param-float":
        value = operand.get("value")
        return (isinstance(value, float)
                and abs(value) >= _COMPARISON_DOUBLE_FALLBACK_LIMIT_FLOAT)
    return False


def _comparison_word_operand(tokens: list[_Token], index: int,
                             tables, aliases, session: DorisSession, *,
                             forward: bool) -> dict | None:
    """解析裸列引用（最多三段），返回操作数描述或 None。"""
    token = tokens[index]
    upper = token.value.upper()
    if upper == "NULL":
        return {"kind": "null", "start": token.start, "end": token.end,
                "start_index": index, "end_index": index}
    if upper in {"TRUE", "FALSE"}:
        return {"kind": "boolword", "start": token.start, "end": token.end,
                "start_index": index, "end_index": index}
    if upper in _NON_OPERAND_WORDS or token.value[:1].isdigit():
        return None
    parts = [token.value]
    start = end = index
    if forward:
        while (end + 2 < len(tokens) and tokens[end + 1].value == "."
               and tokens[end + 2].kind in {"word", "identifier"}
               and len(parts) < 3):
            parts.append(tokens[end + 2].value)
            end += 2
    else:
        while (start - 2 >= 0 and tokens[start - 1].value == "."
               and tokens[start - 2].kind in {"word", "identifier"}
               and len(parts) < 3):
            parts.insert(0, tokens[start - 2].value)
            start -= 2
    if len(parts) == 1:
        root = _column_type_unqualified(tables, parts[0])
    elif len(parts) == 2:
        record = aliases.get(parts[0].casefold())
        root = _column_type(record, parts[1]) if record is not None else None
    else:
        record = session.table_record(parts[0], parts[1])
        root = _column_type(record, parts[2]) if record is not None else None
    return {"kind": "column", "start": tokens[start].start,
            "end": tokens[end].end, "root": root or "",
            "start_index": start, "end_index": end,
            "parts": parts}


def _comparison_number_span(tokens: list[_Token], statement: str,
                            first: int, last: int, *, forward: bool) -> int | None:
    """校验 tokens[first..last] 是完整数字字面量，返回其起始下标或 None。"""
    if forward:
        if not _NUMBER_LITERAL_GRAMMAR.fullmatch(
                statement[tokens[first].start:tokens[last].end]):
            return None
        return first
    start = last
    if (start - 1 >= first and tokens[start - 1].kind == "symbol"
            and tokens[start - 1].value == "."):
        if (start - 2 >= first and tokens[start - 2].kind == "word"
                and tokens[start - 2].value[:1].isdigit()):
            start -= 2
        else:
            start -= 1
    if (start - 1 >= first and tokens[start - 1].kind == "symbol"
            and tokens[start - 1].value in {"+", "-"}):
        start -= 1
    if not _NUMBER_LITERAL_GRAMMAR.fullmatch(
            statement[tokens[start].start:tokens[last].end]):
        return None
    return start


def _comparison_left_operand(tokens: list[_Token], index: int, statement: str,
                             tables, aliases, session: DorisSession,
                             parameter_values, param_prefix: list[int]) -> dict | None:
    """操作数结束于 index - 1；返回操作数描述或 None（类型未知）。"""
    position = index - 1
    if position < 0:
        return None
    token = tokens[position]
    if token.kind == "symbol" and token.value == "?":
        if not _comparison_boundary_before(tokens, position - 1):
            return None
        return _comparison_param_operand(tokens, position, parameter_values,
                                         param_prefix)
    if token.kind == "string":
        if not _comparison_boundary_before(tokens, position - 1):
            return None
        return {"kind": "string", "start": token.start, "end": token.end,
                "start_index": position, "end_index": position}
    if token.kind == "word" and token.value[:1].isdigit():
        start = _comparison_number_span(tokens, statement, 0, position,
                                        forward=False)
        if start is None or not _comparison_boundary_before(tokens, start - 1):
            return None
        return {"kind": "number", "start": tokens[start].start, "end": token.end,
                "start_index": start, "end_index": position}
    if token.kind in {"word", "identifier"}:
        operand = _comparison_word_operand(tokens, position, tables, aliases,
                                           session, forward=False)
        if operand is None:
            return None
        if not _comparison_boundary_before(tokens, operand["start_index"] - 1):
            return None
        return operand
    return None


def _comparison_right_operand(tokens: list[_Token], index: int, statement: str,
                              tables, aliases, session: DorisSession,
                              parameter_values, param_prefix: list[int]) -> dict | None:
    """操作数起始于 index；返回 (操作数, 下一 token 下标) 或 None。"""
    if index >= len(tokens):
        return None
    token = tokens[index]
    if token.kind == "symbol" and token.value == "?":
        if not _comparison_boundary_after(tokens, index + 1):
            return None
        return (_comparison_param_operand(tokens, index, parameter_values,
                                          param_prefix), index + 1)
    if token.kind == "string":
        if not _comparison_boundary_after(tokens, index + 1):
            return None
        return ({"kind": "string", "start": token.start, "end": token.end,
                 "start_index": index, "end_index": index}, index + 1)
    if token.kind == "symbol" and token.value in {"+", "-", "."}:
        last = index
        if token.value in {"+", "-"}:
            if (index + 1 >= len(tokens) or tokens[index + 1].kind != "word"
                    or not tokens[index + 1].value[:1].isdigit()):
                return None
            last = index + 1
        if (last + 2 < len(tokens) and tokens[last + 1].kind == "symbol"
                and tokens[last + 1].value == "."
                and tokens[last + 2].kind == "word"
                and tokens[last + 2].value[:1].isdigit()):
            last += 2
        number_start = _comparison_number_span(tokens, statement, index, last,
                                               forward=True)
        if number_start is None:
            return None
        if not _comparison_boundary_after(tokens, last + 1):
            return None
        return ({"kind": "number", "start": tokens[number_start].start,
                 "end": tokens[last].end, "start_index": number_start,
                 "end_index": last}, last + 1)
    if token.kind == "word" and token.value[:1].isdigit():
        last = index
        if (last + 2 < len(tokens) and tokens[last + 1].kind == "symbol"
                and tokens[last + 1].value == "."
                and tokens[last + 2].kind == "word"
                and tokens[last + 2].value[:1].isdigit()):
            last += 2
        number_start = _comparison_number_span(tokens, statement, index, last,
                                               forward=True)
        if number_start is None:
            return None
        if not _comparison_boundary_after(tokens, last + 1):
            return None
        return ({"kind": "number", "start": tokens[number_start].start,
                 "end": tokens[last].end, "start_index": number_start,
                 "end_index": last}, last + 1)
    if token.kind in {"word", "identifier"}:
        operand = _comparison_word_operand(tokens, index, tables, aliases,
                                           session, forward=True)
        if operand is None:
            return None
        if not _comparison_boundary_after(tokens, operand["end_index"] + 1):
            return None
        return (operand, operand["end_index"] + 1)
    return None


def _comparison_operator(tokens: list[_Token], index: int):
    token = tokens[index]
    if token.kind != "symbol":
        return None
    value = token.value
    nxt = tokens[index + 1] if index + 1 < len(tokens) else None
    if value == "=":
        return ("=", index + 1)
    if value == "<":
        if nxt is not None and nxt.kind == "symbol" and nxt.value == ">":
            return ("<>", index + 2)
        if nxt is not None and nxt.kind == "symbol" and nxt.value == "=":
            return ("<=", index + 2)
        return ("<", index + 1)
    if value == ">":
        if nxt is not None and nxt.kind == "symbol" and nxt.value == "=":
            return (">=", index + 2)
        return (">", index + 1)
    if value == "!" and nxt is not None and nxt.kind == "symbol" \
            and nxt.value == "=":
        return ("!=", index + 2)
    return None


def _matching_paren(tokens: list[_Token], open_index: int) -> int | None:
    depth = 0
    for index in range(open_index, len(tokens)):
        if tokens[index].value == "(":
            depth += 1
        elif tokens[index].value == ")":
            depth -= 1
            if depth == 0:
                return index
    return None


def _comparison_element_spans(tokens: list[_Token], open_index: int,
                              close_index: int) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    depth = 0
    start = open_index + 1
    for index in range(open_index + 1, close_index):
        token = tokens[index]
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth -= 1
        elif token.value == "," and depth == 0:
            spans.append((start, index))
            start = index + 1
    spans.append((start, close_index))
    return spans


def _comparison_element_operand(tokens: list[_Token], start: int, end: int,
                                statement: str, tables, aliases,
                                session: DorisSession, parameter_values,
                                param_prefix: list[int]) -> dict | None:
    if start >= end:
        return None
    token = tokens[start]
    if token.kind == "symbol" and token.value == "?":
        if end - start != 1:
            return None
        return _comparison_param_operand(tokens, start, parameter_values,
                                         param_prefix)
    if token.kind == "string":
        if end - start != 1:
            return None
        return {"kind": "string", "start": token.start, "end": token.end}
    number_start = _comparison_number_span(tokens, statement, start, end - 1,
                                           forward=True)
    if number_start is not None:
        return {"kind": "number", "start": tokens[number_start].start,
                "end": tokens[end - 1].end}
    if token.kind in {"word", "identifier"}:
        operand = _comparison_word_operand(tokens, start, tables, aliases,
                                           session, forward=True)
        if operand is None or operand["end"] != tokens[end - 1].end:
            return None
        return operand
    return None


def _comparison_exact_literal(operand: dict, statement: str) -> str | None:
    """把数字/布尔字面量改为字符串字面量，避免 SQLite 将超出 64 位的整数
    解析成 REAL 损失精度（实测 LARGEINT 比较 2^127-1 依赖精确文本）。"""
    if operand["kind"] == "number":
        return _sql_string(statement[operand["start"]:operand["end"]])
    if operand["kind"] == "boolword":
        return _sql_string(statement[operand["start"]:operand["end"]].upper()
                           .replace("TRUE", "1").replace("FALSE", "0"))
    return None


def _comparison_exact_arg(operand: dict, statement: str) -> str:
    literal = _comparison_exact_literal(operand, statement)
    if literal is not None:
        return literal
    return statement[operand["start"]:operand["end"]]


def _comparison_pair_rewrite(session: DorisSession, statement: str,
                             left: dict, right: dict, operator: str) -> str | None:
    """按实测 Doris 规则改写单个比较对；不改写返回 None，需报错时抛出。"""
    left_category = (_comparison_type_category(left["root"])
                     if left["kind"] == "column" else left["kind"])
    right_category = (_comparison_type_category(right["root"])
                      if right["kind"] == "column" else right["kind"])
    left_text = statement[left["start"]:left["end"]]
    right_text = statement[right["start"]:right["end"]]

    if left_category == "json" or right_category == "json":
        raise DorisError(
            "DorisCompat v1 不支持 JSON 列参与比较谓词："
            f"({left_text} {operator} {right_text})",
            code=1235, sqlstate="42000")
    if ((left_category == "ip" and _comparison_operand_is_numeric(right))
            or (right_category == "ip" and _comparison_operand_is_numeric(left))):
        raise DorisError(
            "DorisCompat v1 不支持 IPV4/IPV6 列与数值操作数比较："
            f"({left_text} {operator} {right_text})",
            code=1235, sqlstate="42000")

    def locate(category: str):
        """返回 (列侧操作数, 另一侧操作数, 另一侧类别)；无该类列返回 None。"""
        if left["kind"] == "column" and left_category == category:
            return left, right, right_category
        if right["kind"] == "column" and right_category == category:
            return right, left, left_category
        return None

    # --- DATE/DATETIME 列：双方都包规范化键（NULL 字面量与 NULL 参数不动）。
    # 带数字时区偏移/时区词的字符串按字面偏移换算到会话时区后比较
    # （实测默认 UTC 会话与 Asia/Shanghai 会话两组探针）。
    # 实测 DATE/DATETIME 列与 FLOAT/DOUBLE/LARGEINT 列比较时对方 cast 为
    # datetimev2（紧凑数字解释），同一键函数即可表达。
    date_pair = locate("date")
    if date_pair is not None:
        _column, other, other_category = date_pair
        if other["kind"] in {"null", "param-null"}:
            return None
        if other_category in {"dec", "bool", "json", "ip"}:
            return None
        return (f"DORIS_DT_KEY({left_text}) {operator} "
                f"DORIS_DT_KEY({right_text})")

    # --- BOOLEAN 列：字符串/字符串参数按词表转换，数值与列比较保持原样
    bool_pair = locate("bool")
    if bool_pair is not None:
        _column, other, other_category = bool_pair
        if other["kind"] in {"string", "param-str", "param-bytes"}:
            other_text = statement[other["start"]:other["end"]]
            wrapped = f"DORIS_TO_BOOL({other_text})"
            if _column is left:
                return f"{left_text} {operator} {wrapped}"
            return f"{wrapped} {operator} {right_text}"
        return None

    # --- 文本列：实测 CAST(vc AS decimalv3(38,6))；字面量 |值| >= 2^127 时
    # Doris 转用 double 语义（EXPLAIN：CAST(vc AS double)）
    text_pair = locate("text")
    if text_pair is not None:
        _column, other, other_category = text_pair
        if other_category in {"int", "li"} or other["kind"] in {
                "number", "boolword", "param-int", "param-float"}:
            if _comparison_operand_is_huge_double(other, statement):
                return (f"DORIS_TO_DOUBLE({left_text}) {operator} "
                        f"DORIS_TO_DOUBLE({right_text})")
            return (f"DORIS_NUM_CMP({_comparison_exact_arg(left, statement)}, "
                    f"{_comparison_exact_arg(right, statement)}) {operator} 0")
        if other_category == "float":
            return (f"DORIS_TO_DOUBLE({left_text}) {operator} "
                    f"DORIS_TO_DOUBLE({right_text})")
        if other["kind"] == "param-bytes":
            wrapped = f"DORIS_TO_TEXT({right_text if _column is left else left_text})"
            if _column is left:
                return f"{left_text} {operator} {wrapped}"
            return f"{wrapped} {operator} {right_text}"
        return None

    # --- 整数列
    int_pair = locate("int")
    if int_pair is not None:
        _column, other, other_category = int_pair
        if other_category == "float":
            return (f"DORIS_TO_DOUBLE({left_text}) {operator} "
                    f"DORIS_TO_DOUBLE({right_text})")
        if other["kind"] == "param-bytes":
            wrapped = f"DORIS_TO_TEXT({right_text if _column is left else left_text})"
            if _column is left:
                return f"{left_text} {operator} {wrapped}"
            return f"{wrapped} {operator} {right_text}"
        return None

    # --- FLOAT/DOUBLE 列
    float_pair = locate("float")
    if float_pair is not None:
        column, other, other_category = float_pair
        if other_category in {"dec", "bool", "json", "ip"}:
            return None
        if other["kind"] in {"null", "param-null"}:
            return None
        column_text = statement[column["start"]:column["end"]]
        column_function = ("DORIS_TO_FLOAT"
                           if _type_root(column["root"]) == "FLOAT"
                           else "DORIS_TO_DOUBLE")
        if other_category in {"int", "li", "float"} or other["kind"] in {
                "number", "boolword", "param-int", "param-float"}:
            # 列侧用列自身的 cast 函数，数值侧转 DOUBLE，操作数保持原序。
            if column is left:
                return (f"{column_function}({left_text}) {operator} "
                        f"DORIS_TO_DOUBLE({right_text})")
            return (f"DORIS_TO_DOUBLE({left_text}) {operator} "
                    f"{column_function}({right_text})")
        if other["kind"] in {"string", "param-str", "param-bytes"}:
            other_text = statement[other["start"]:other["end"]]
            return (f"{column_function}({column_text}) {operator} "
                    f"{column_function}({other_text})")
        return None

    # --- LARGEINT 列：整数（int 字面量/int 参数/整数列）按精确 128 位比较
    # （实测 EXPLAIN 无 cast，`li <> bi` 溢出行仍命中）；字符串/decimal/float
    # 按双方 cast decimalv3(38,6) 量化（实测 `li <> '1.5'` 对 2^127-1 行
    # 因 cast 溢出而不命中）
    li_pair = locate("li")
    if li_pair is not None:
        _column, other, other_category = li_pair
        if other_category in {"dec", "bool", "json", "ip", "date"}:
            return None
        if other["kind"] in {"null", "param-null"}:
            return None
        if other_category == "float":
            return (f"DORIS_TO_DOUBLE({left_text}) {operator} "
                    f"DORIS_TO_DOUBLE({right_text})")
        if (other_category == "int" or other["kind"] in {"boolword", "param-int"}
                or (other["kind"] == "number"
                    and _COMPARISON_INTEGER_TEXT.fullmatch(
                        statement[other["start"]:other["end"]].strip()))):
            return (f"DORIS_LI_CMP({_comparison_exact_arg(left, statement)}, "
                    f"{_comparison_exact_arg(right, statement)}) {operator} 0")
        if other_category == "text" or other["kind"] in {
                "string", "param-str", "param-bytes", "param-float", "number"}:
            # 非整数字面量（含小数/指数）实测走 decimalv3(38,6) cast
            # （EXPLAIN：li = 1.0000004 -> CAST(li AS decimalv3(38,6)) = 1.000000）。
            return (f"DORIS_NUM_CMP({_comparison_exact_arg(left, statement)}, "
                    f"{_comparison_exact_arg(right, statement)}) {operator} 0")
        return None
    return None


def _comparison_in_rewrite(session: DorisSession, statement: str, tokens: list[_Token],
                           word_index: int, negated: bool, tables, aliases,
                           parameter_values, param_prefix: list[int]):
    left = _comparison_left_operand(tokens, word_index - (1 if negated else 0),
                                    statement, tables, aliases, session,
                                    parameter_values, param_prefix)
    if left is None or left["kind"] != "column":
        return None
    open_index = word_index + 1
    if open_index >= len(tokens) or tokens[open_index].value != "(":
        return None
    close_index = _matching_paren(tokens, open_index)
    if close_index is None:
        return None
    category = _comparison_type_category(left["root"])
    spans = _comparison_element_spans(tokens, open_index, close_index)
    elements = []
    for element_start, element_end in spans:
        operand = _comparison_element_operand(
            tokens, element_start, element_end, statement, tables, aliases,
            session, parameter_values, param_prefix)
        if operand is None:
            return None
        elements.append(operand)
    if not elements:
        return None

    def expression() -> str:
        elements_text = ", ".join(
            statement[element["start"]:element["end"]] for element in elements)
        return (f"{statement[left['start']:left['end']]} IN ({elements_text})")

    if category == "json":
        stringy = any(
            element["kind"] in {"string", "param-str", "param-bytes"}
            or (element["kind"] == "column" and _comparison_type_category(
                element["root"]) not in _COMPARISON_NUMERIC_COLUMN_CATEGORIES)
            for element in elements)
        if stringy:
            raise DorisError(
                f"DorisCompat v1 不支持 JSON 列参与 IN 谓词：{expression()}",
                code=1235, sqlstate="42000")
        return None
    if category == "ip":
        if any(_comparison_operand_is_numeric(element) for element in elements):
            raise DorisError(
                f"DorisCompat v1 不支持 IPV4/IPV6 列与数值元素比较：{expression()}",
                code=1235, sqlstate="42000")
        return None

    left_text = statement[left["start"]:left["end"]]

    def element_text(element: dict) -> str:
        return statement[element["start"]:element["end"]]

    if category == "text":
        if not any(_comparison_operand_is_numeric(element)
                   for element in elements):
            return None
        # 实测：列表含 |值| >= 2^127 的元素时整列表转 double（EXPLAIN：
        # CAST(vc AS double) IN (...)）；否则统一 decimalv3(38,6)，
        # 溢出元素为 NULL（实测 IN (1, 1e32) -> IN (1.000000, NULL)）。
        huge = any(_comparison_operand_is_huge_double(element, statement)
                   for element in elements)
        if huge:
            parts = []
            for element in elements:
                text = element_text(element)
                if element["kind"] in {"null", "param-null"}:
                    parts.append(text)
                else:
                    parts.append(f"DORIS_TO_DOUBLE({text})")
            chain = f"DORIS_TO_DOUBLE({left_text}) IN ({', '.join(parts)})"
        else:
            chain = " OR ".join(
                f"DORIS_NUM_CMP({left_text}, "
                f"{_comparison_exact_literal(element, statement) or element_text(element)}) = 0"
                for element in elements)
    elif category == "date":
        wrapped = ", ".join(
            element_text(element) if element["kind"] in {"null", "param-null"}
            else f"DORIS_DT_KEY({element_text(element)})"
            for element in elements)
        chain = f"DORIS_DT_KEY({left_text}) IN ({wrapped})"
    elif category == "bool":
        if not any(element["kind"] in {"string", "param-str", "param-bytes"}
                   for element in elements):
            return None
        parts = []
        for element in elements:
            text = element_text(element)
            parts.append(text if element["kind"] not in {
                "string", "param-str", "param-bytes"}
                else f"DORIS_TO_BOOL({text})")
        chain = f"{left_text} IN ({', '.join(parts)})"
    elif category == "float":
        column_function = ("DORIS_TO_FLOAT"
                           if _type_root(left["root"]) == "FLOAT"
                           else "DORIS_TO_DOUBLE")
        parts = []
        for element in elements:
            text = element_text(element)
            if element["kind"] in {"null", "param-null"}:
                parts.append(text)
            elif element["kind"] in {"string", "param-str", "param-bytes"}:
                parts.append(f"{column_function}({text})")
            else:
                parts.append(f"DORIS_TO_DOUBLE({text})")
        chain = f"DORIS_TO_DOUBLE({left_text}) IN ({', '.join(parts)})"
    elif category == "li":
        # 整数元素（int 字面量/boolword/int 参数/整数列）精确 128 位比较
        # （实测 li = int 无 cast）；字符串/float 参数按 decimalv3(38,6)
        # 量化（实测 li = '1.0000004' 命中 li=1）。
        def li_element_function(element: dict) -> str:
            if element["kind"] in {"boolword", "param-int"}:
                return "DORIS_LI_CMP"
            if element["kind"] == "number" and _COMPARISON_INTEGER_TEXT.fullmatch(
                    statement[element["start"]:element["end"]].strip()):
                return "DORIS_LI_CMP"
            if element["kind"] == "column" and _comparison_type_category(
                    element["root"]) == "int":
                return "DORIS_LI_CMP"
            return "DORIS_NUM_CMP"

        chain = " OR ".join(
            f"{li_element_function(element)}({left_text}, "
            f"{_comparison_exact_literal(element, statement) or element_text(element)}) = 0"
            for element in elements)
    else:
        return None
    if negated:
        chain = f"NOT ({chain})"
    start = left["start"]
    end = tokens[close_index].end
    next_index = close_index + 1
    return (start, end, chain), next_index, (left["start_index"], next_index - 1)


def _comparison_between_rewrite(session: DorisSession, statement: str,
                                tokens: list[_Token], word_index: int,
                                negated: bool, tables, aliases,
                                parameter_values, param_prefix: list[int]):
    left = _comparison_left_operand(tokens, word_index - (1 if negated else 0),
                                    statement, tables, aliases, session,
                                    parameter_values, param_prefix)
    if left is None or left["kind"] != "column":
        return None
    located = _comparison_right_operand(tokens, word_index + 1, statement,
                                        tables, aliases, session,
                                        parameter_values, param_prefix)
    if located is None:
        return None
    lower, lower_next = located
    if (lower_next >= len(tokens) or tokens[lower_next].kind != "word"
            or tokens[lower_next].value.upper() != "AND"):
        return None
    upper_located = _comparison_right_operand(tokens, lower_next + 1, statement,
                                              tables, aliases, session,
                                              parameter_values, param_prefix)
    if upper_located is None:
        return None
    upper, upper_next = upper_located
    # 实测 Doris 4.1.5：BETWEEN 等价于 (col >= lo) AND (col <= hi)，
    # 两侧按各自操作数对独立转换；无法转换的一侧保留原文。
    lower_raw = (f"{statement[left['start']:left['end']]} >= "
                 f"{statement[lower['start']:lower['end']]}")
    upper_raw = (f"{statement[left['start']:left['end']]} <= "
                 f"{statement[upper['start']:upper['end']]}")
    lower_text = _comparison_pair_rewrite(session, statement, left, lower, ">=")
    if lower_text is None:
        lower_text = lower_raw
    upper_text = _comparison_pair_rewrite(session, statement, left, upper, "<=")
    if upper_text is None:
        upper_text = upper_raw
    body = f"({lower_text} AND {upper_text})"
    if negated:
        body = f"NOT {body}"
    return (left["start"], upper["end"], body), upper_next, (
        left["start_index"], upper_next - 1)


def _comparison_paren_depths(tokens: list[_Token]) -> list[int]:
    """depth[i] = tokens[i] 所处的括号深度。"""
    depths = [0] * len(tokens)
    depth = 0
    for index, token in enumerate(tokens):
        depths[index] = depth
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth = max(0, depth - 1)
    return depths


def _projection_item_spans(tokens: list[_Token],
                           depths: list[int]) -> list[tuple[int, int]]:
    """收集所有 SELECT（含子查询/集合分支/INSERT 源查询）投影项的
    token 区间 [start, end)。用于为被改写的投影比较补列别名。"""
    items: list[tuple[int, int]] = []
    for index, token in enumerate(tokens):
        if token.kind != "word" or token.value.upper() != "SELECT":
            continue
        depth = depths[index]
        cursor = index + 1
        while (cursor < len(tokens) and depths[cursor] == depth
               and tokens[cursor].kind == "word"
               and tokens[cursor].value.upper() in {"DISTINCT", "ALL"}):
            cursor += 1
        item_start = cursor
        terminated = False
        for probe in range(cursor, len(tokens)):
            if depths[probe] != depth:
                if tokens[probe].value == ")" and depths[probe] < depth:
                    terminated = True
                    item_end = probe
                    break
                continue
            if tokens[probe].value == ",":
                items.append((item_start, probe))
                item_start = probe + 1
            elif (tokens[probe].kind == "word"
                  and tokens[probe].value.upper()
                  in _COMPARISON_PROJECTION_END_WORDS):
                terminated = True
                item_end = probe
                break
        if not terminated:
            item_end = len(tokens)
        if item_end > item_start:
            items.append((item_start, item_end))
    return items


def _projection_alias_replacements(
        statement: str, tokens: list[_Token], depths: list[int],
        items: list[tuple[int, int]],
        rewrite_spans: list[tuple[int, int]]) -> list[tuple[int, int, str]]:
    """为投影列表中含改写比较的项追加带引号别名（别名 = 改写前的项原文），
    保持 HEAD 与真实 Doris 的结果列标签——即使改写发生在表达式内部
    （CASE WHEN / 窗口 / COALESCE 等）。项尾带显式 AS 别名或隐式别名时
    保持原别名不改写标签。"""
    replacements: list[tuple[int, int, str]] = []
    for item_start, item_end in items:
        last_token_index = item_end - 1
        rewritten = any(item_start <= span_start and span_end <= last_token_index
                        for span_start, span_end in rewrite_spans)
        if not rewritten:
            continue
        # 项尾别名检测复用 QUALIFY 的规则（explicit_as / implicit 保持
        # 原别名；'CASE ... END flag' 的隐式别名同理）。
        item_text = statement[tokens[item_start].start:tokens[last_token_index].end]
        _output_name, kind, _alias_start, _alias_end = _qualify_item_info(item_text)
        if kind in {"explicit_as", "implicit"}:
            continue
        if not item_text.strip():
            continue
        quoted = '"' + item_text.strip().replace('"', '""') + '"'
        replacements.append((tokens[last_token_index].end,
                             tokens[last_token_index].end, f" AS {quoted}"))
    return replacements


def _rewrite_cross_type_comparisons(session: DorisSession, statement: str, *,
                                    parameters: Sequence | None = None,
                                    context=None) -> str:
    tokens = _tokens(statement)
    if len(tokens) < 3:
        return statement
    has_predicate = False
    for token in tokens:
        if token.kind == "symbol" and token.value in {
                "=", "<", ">", "!"}:
            has_predicate = True
            break
        if token.kind == "word" and token.value.upper() in {
                "IN", "BETWEEN"}:
            has_predicate = True
            break
    if not has_predicate:
        return statement
    tables, aliases = _referenced_tables(session, statement)
    if context is not None:
        _context_kind, alias, record = context
        tables.append(record)
        aliases[alias.casefold()] = record
    parameter_values = tuple(parameters) if parameters is not None else None
    param_prefix = [0] * (len(tokens) + 1)
    for index, token in enumerate(tokens):
        param_prefix[index + 1] = param_prefix[index] + (
            1 if token.kind == "symbol" and token.value == "?" else 0)
    # 在当前（多轮改写后）的 token 序列上重新定位 UPDATE 的 SET 关键字，
    # 取 depth-0 的最后一个 SET（目标别名可能与 SET 同名）。
    assign_operator_indexes: set[int] = set()
    if context is not None and context[0] == "update":
        set_index = None
        depth = 0
        for probe in range(1, len(tokens)):
            token = tokens[probe]
            if token.value == "(":
                depth += 1
            elif token.value == ")":
                depth -= 1
            elif depth == 0 and token.kind == "word" \
                    and token.value.upper() == "SET":
                set_index = probe
        if set_index is not None:
            depth = 0
            set_end = len(tokens)
            for probe in range(set_index + 1, len(tokens)):
                token = tokens[probe]
                if token.value == "(":
                    depth += 1
                elif token.value == ")":
                    depth -= 1
                elif (depth == 0 and token.kind == "word"
                      and token.value.upper() in {"WHERE", "ORDER", "LIMIT"}):
                    set_end = probe
                    break
            # 只把每个赋值段的赋值号标记为"非比较"（SET a = 9 的 '='），
            # SET 表达式内部的比较谓词（如 CASE WHEN vc = 1）照常改写——
            # 实测 Doris 两种写法均做类型转换。
            depth = 0
            looking_for_assignment = True
            for probe in range(set_index + 1, set_end):
                token = tokens[probe]
                if token.value == "(":
                    depth += 1
                elif token.value == ")":
                    depth = max(0, depth - 1)
                elif depth == 0 and token.value == ",":
                    looking_for_assignment = True
                elif (depth == 0 and looking_for_assignment
                      and token.kind == "symbol" and token.value == "="):
                    assign_operator_indexes.add(probe)
                    looking_for_assignment = False

    depths = _comparison_paren_depths(tokens)
    projection_items = _projection_item_spans(tokens, depths)
    replacements: list[tuple[int, int, str]] = []
    rewrite_token_spans: list[tuple[int, int]] = []
    depth = 0
    index = 0

    while index < len(tokens):
        token = tokens[index]
        if token.value == "(":
            depth += 1
            index += 1
            continue
        if token.value == ")":
            depth = max(0, depth - 1)
            index += 1
            continue
        if token.kind == "word":
            upper = token.value.upper()
            negated = False
            word_index = index
            if upper == "NOT" and index + 1 < len(tokens):
                nxt = tokens[index + 1]
                if nxt.kind == "word" and nxt.value.upper() in {"IN", "BETWEEN"}:
                    negated = True
                    word_index = index + 1
                    upper = nxt.value.upper()
                else:
                    upper = ""
            handled = None
            if upper == "IN":
                handled = _comparison_in_rewrite(
                    session, statement, tokens, word_index, negated, tables,
                    aliases, parameter_values, param_prefix)
            elif upper == "BETWEEN":
                handled = _comparison_between_rewrite(
                    session, statement, tokens, word_index, negated, tables,
                    aliases, parameter_values, param_prefix)
            if handled is not None:
                span, next_index, token_span = handled
                replacements.append(span)
                rewrite_token_spans.append(token_span)
                index = next_index
                continue
        operator = _comparison_operator(tokens, index)
        if operator is not None and index not in assign_operator_indexes:
            operator_text, operator_end = operator
            left = _comparison_left_operand(tokens, index, statement, tables,
                                            aliases, session,
                                            parameter_values, param_prefix)
            if left is not None:
                located = _comparison_right_operand(
                    tokens, operator_end, statement, tables, aliases, session,
                    parameter_values, param_prefix)
                if located is not None:
                    right, right_next = located
                    rewritten = _comparison_pair_rewrite(
                        session, statement, left, right, operator_text)
                    if rewritten is not None:
                        replacements.append(
                            (left["start"], right["end"], rewritten))
                        rewrite_token_spans.append((left["start_index"],
                                                    right_next - 1))
                        index = right_next
                        continue
        index += 1
    if projection_items and rewrite_token_spans:
        replacements.extend(_projection_alias_replacements(
            statement, tokens, depths, projection_items, rewrite_token_spans))
    return _apply_replacements(statement, replacements)


def _rewrite_sqlite_statement(session: DorisSession, statement: str, *,
                              bound_parameters: bool = False,
                              parameters: Sequence | None = None) -> str:
    if first_keyword(statement) == "INSERT":
        statement = _unwrap_parenthesized_insert_query(statement)
        statement = _rewrite_implicit_insert_defaults(session, statement)
    # UPDATE/DELETE 目标表（含别名）不在 FROM 里，提前捕获逻辑表名对应的
    # 表元数据，供跨类型比较改写解析列类型（在目标表名物化之前）。
    # SET 位置在改写后的 token 序列上重新定位（context 只带语句类别）。
    comparison_context = None
    statement_head = first_keyword(statement)
    if statement_head == "UPDATE":
        details = _update_statement_details(session, statement)
        comparison_context = ("update", details[6], details[7])
    elif statement_head == "DELETE":
        details = _delete_statement_details(session, statement)
        comparison_context = ("delete", details[5], details[6])
    statement = _rewrite_mysql_async_server_variables(session, statement)
    _validate_like_patterns(statement, bound_parameters=bound_parameters)
    statement = _rewrite_memory_block_relation(session, statement)
    if first_keyword(statement) == "SELECT":
        _reject_exact_numeric_arithmetic(session, statement)
    rewritten = _rewrite_string_literals(statement)
    tokens = _tokens(rewritten)
    distinct_modifiers = [
        (token.start, tokens[index + 1].end, token.value.upper())
        for index, token in enumerate(tokens[:-1])
        if (token.kind == "word"
            and token.value.upper() in {"UNION", "INTERSECT", "EXCEPT"}
            and tokens[index + 1].kind == "word"
            and tokens[index + 1].value.upper() == "DISTINCT")]
    rewritten = _apply_replacements(rewritten, distinct_modifiers)
    tokens = _tokens(rewritten)
    replacements = []
    for index, token in enumerate(tokens):
        if token.kind != "word" or token.value.upper() != "CURRENT_TIMESTAMP":
            continue
        if index + 1 < len(tokens) and tokens[index + 1].value == "(":
            replacements.append((token.start, token.end, "DORIS_CURRENT_TIMESTAMP"))
        else:
            replacements.append((token.start, token.end, "DORIS_CURRENT_TIMESTAMP()"))
    rewritten = _rewrite_datetime_units(
        _rewrite_datetime_casts(
            _apply_replacements(rewritten, replacements)))
    if first_keyword(statement) == "UPDATE":
        rewritten = _rewrite_largeint_update_literals(session, rewritten)
        rewritten = _rewrite_update_statement(session, rewritten)
    if first_keyword(statement) == "SELECT":
        rewritten = _rewrite_database_qualified_columns(session, rewritten)
    if first_keyword(statement) == "INSERT":
        rewritten = _rewrite_insert_literals(session, rewritten)
    rewritten = _rewrite_decimal_aggregates(session, rewritten)
    rewritten = _rewrite_decimal_aggregate_aliases(session, rewritten)
    rewritten = _rewrite_decimal_comparison_literals(rewritten)
    rewritten = _rewrite_cross_type_comparisons(
        session, rewritten, parameters=parameters, context=comparison_context)
    rewritten = _rewrite_complex_access(session, rewritten)
    if first_keyword(statement) == "INSERT":
        rewritten = _rewrite_unique_key_insert(session, rewritten)
    rewritten = _rewrite_table_references(
        session, rewritten, {"FROM", "JOIN", "INTO"})
    return _rewrite_qualify(rewritten)


_QUALIFY_TAIL_KEYWORDS = frozenset({
    "ORDER", "LIMIT", "OFFSET", "FETCH", "UNION", "INTERSECT", "EXCEPT",
})
_QUALIFY_SET_KEYWORDS = frozenset({"UNION", "INTERSECT", "EXCEPT"})
_QUALIFY_NON_ALIAS_KEYWORDS = frozenset({
    "NULL", "TRUE", "FALSE", "END", "THEN", "ELSE", "WHEN", "CASE",
    "AND", "OR", "NOT", "IS", "IN", "LIKE", "BETWEEN", "EXISTS",
    "FROM", "WHERE", "GROUP", "HAVING", "QUALIFY", "ORDER", "LIMIT",
    "UNION", "INTERSECT", "EXCEPT", "AS", "ON", "USING", "COLLATE",
})
_QUALIFY_PREFIX_KEYWORDS = frozenset({
    "AND", "OR", "NOT", "IS", "IN", "LIKE", "BETWEEN", "GLOB", "MATCH",
    "REGEXP", "COLLATE", "ESCAPE", "WHEN", "THEN", "ELSE", "CASE", "DISTINCT",
    "ALL", "AS",
})


class _QualifyState:
    def __init__(self, haystack: str) -> None:
        self._lower = haystack.casefold()
        self._counter = 0

    def fresh_name(self, prefix: str) -> str:
        while True:
            candidate = f"_doris_qualify_{prefix}_{self._counter}"
            self._counter += 1
            if candidate.casefold() not in self._lower:
                self._lower += f" {candidate.casefold()}"
                return candidate

    def fresh_helper(self) -> str:
        while True:
            candidate = f"_doris_qualify_{self._counter}"
            self._counter += 1
            if candidate.casefold() not in self._lower:
                self._lower += f" {candidate.casefold()}"
                return candidate


def _qualify_needs_param_numbering(tokens: list[_Token]) -> bool:
    """Return True if any QUALIFY predicate with `?` moves ahead of `?` in FROM..QUALIFY."""
    def scan(start: int, end: int) -> bool:
        index = start
        while index < end:
            token = tokens[index]
            if token.value == "(":
                depth = 1
                close = index + 1
                while close < end and depth > 0:
                    if tokens[close].value == "(":
                        depth += 1
                    elif tokens[close].value == ")":
                        depth -= 1
                    close += 1
                if scan(index + 1, close - 1):
                    return True
                index = close
                continue
            if token.kind == "word" and token.value.upper() == "SELECT":
                depth = 0
                from_idx = None
                qualify_idx = None
                cursor = index + 1
                while cursor < end:
                    tok = tokens[cursor]
                    if tok.value == "(":
                        depth += 1
                    elif tok.value == ")":
                        if depth == 0:
                            break
                        depth -= 1
                    elif depth == 0 and tok.kind == "word":
                        upper = tok.value.upper()
                        if upper == "FROM" and from_idx is None:
                            from_idx = cursor
                        elif upper == "QUALIFY" and qualify_idx is None:
                            qualify_idx = cursor
                        elif (upper in _QUALIFY_SET_KEYWORDS
                              or qualify_idx is not None
                              and upper in _QUALIFY_TAIL_KEYWORDS):
                            break
                    cursor += 1
                if qualify_idx is not None:
                    before_start = from_idx if from_idx is not None else index + 1
                    before_has_param = any(
                        tok.kind == "symbol" and tok.value == "?"
                        for tok in tokens[before_start:qualify_idx])
                    after_has_param = any(
                        tok.kind == "symbol" and tok.value == "?"
                        for tok in tokens[qualify_idx + 1:cursor])
                    if before_has_param and after_has_param:
                        return True
            index += 1
        return False

    return scan(0, len(tokens))


def _number_positional_params(statement: str, tokens: list[_Token]) -> str:
    replacements: list[tuple[int, int, str]] = []
    param_index = 1
    for index, token in enumerate(tokens):
        if token.kind == "symbol" and token.value == "?":
            if (index + 1 < len(tokens)
                    and tokens[index + 1].kind == "word"
                    and tokens[index + 1].value.isdigit()
                    and tokens[index + 1].start == token.end):
                continue
            replacements.append((token.start, token.end, f"?{param_index}"))
            param_index += 1
    return _apply_replacements(statement, replacements)


def _qualify_item_info(item_text: str) -> tuple[str, str, int | None, int | None]:
    """Return (output_name, kind, alias_start, alias_end) for one projection item.

    kind is 'explicit_as', 'implicit', 'column', or 'expr'.
    """
    stripped = item_text.strip()
    if not stripped:
        raise DorisError("QUALIFY 投影列表无效", code=1064, sqlstate="42000")
    tokens = _tokens(item_text)
    if not tokens:
        raise DorisError("QUALIFY 投影列表无效", code=1064, sqlstate="42000")
    if (len(tokens) == 1 and tokens[0].value == "*") or (
            tokens[-1].value == "*" and len(tokens) >= 2 and tokens[-2].value == "."):
        raise DorisError(
            "DorisCompat v1 的 QUALIFY 暂不支持 SELECT * 投影，请显式列出列",
            code=1235, sqlstate="42000")
    # Check for top-level AS alias at the end.
    depth = 0
    for index, token in enumerate(tokens):
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth -= 1
        elif (depth == 0 and token.kind == "word" and token.value.upper() == "AS"
              and index > 0 and index + 2 == len(tokens)
              and tokens[-1].kind in {"word", "identifier"}):
            return tokens[-1].value, "explicit_as", token.start, tokens[-1].end
    # Single identifier / column name.
    if len(tokens) == 1 and tokens[0].kind in {"word", "identifier"}:
        return tokens[0].value, "column", None, None
    # Qualified column name (t.col, db.t.col, cat.db.t.col).
    if (len(tokens) >= 3 and len(tokens) % 2 == 1
            and all(tokens[i].kind in {"word", "identifier"} for i in range(0, len(tokens), 2))
            and all(tokens[i].value == "." for i in range(1, len(tokens), 2))):
        return tokens[-1].value, "column", None, None
    # Implicit alias without AS (e.g. `NOW() ts`, `t.col alias`, `CASE ... END flag`).
    if len(tokens) >= 2 and tokens[-1].kind in {"word", "identifier"}:
        last = tokens[-1]
        prev = tokens[-2]
        if ((last.kind == "identifier"
             or last.value.upper() not in _QUALIFY_NON_ALIAS_KEYWORDS)
                and (prev.value == ")"
                     or prev.kind == "string"
                     or (prev.kind == "word"
                         and prev.value.upper() not in _QUALIFY_PREFIX_KEYWORDS))):
            return last.value, "implicit", last.start, last.end
    return stripped, "expr", None, None


def _split_qualify_projection_spans(text: str) -> list[tuple[int, int]]:
    """Split a SELECT projection on top-level commas without tracking `<`/`>`."""
    tokens = _tokens(text)
    spans: list[tuple[int, int]] = []
    start = 0
    depth = 0
    for token in tokens:
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth -= 1
        elif depth == 0 and token.kind == "symbol" and token.value == ",":
            spans.append((start, token.start))
            start = token.end
    spans.append((start, len(text)))
    return spans


def _rewrite_qualify_range(text: str, state: _QualifyState) -> str:
    tokens = _tokens(text)
    if not any(token.kind == "word" and token.value.upper() == "QUALIFY"
               for token in tokens):
        return text

    # First, rewrite any parenthesized subqueries (inside-out).
    paren_replacements: list[tuple[int, int, str]] = []
    index = 0
    while index < len(tokens):
        if tokens[index].value == "(":
            depth = 1
            close = index + 1
            has_qualify = False
            while close < len(tokens) and depth > 0:
                if tokens[close].value == "(":
                    depth += 1
                elif tokens[close].value == ")":
                    depth -= 1
                elif tokens[close].kind == "word" and tokens[close].value.upper() == "QUALIFY":
                    has_qualify = True
                close += 1
            if depth == 0 and has_qualify:
                inner_start = tokens[index].end
                inner_end = tokens[close - 1].start
                rewritten_inner = _rewrite_qualify_range(text[inner_start:inner_end], state)
                if rewritten_inner != text[inner_start:inner_end]:
                    paren_replacements.append((inner_start, inner_end, rewritten_inner))
            index = close
            continue
        index += 1
    if paren_replacements:
        text = _apply_replacements(text, paren_replacements)
        tokens = _tokens(text)
        if not any(token.kind == "word" and token.value.upper() == "QUALIFY"
                   for token in tokens):
            return text

    # Rewrite depth-0 SELECT ... QUALIFY ... branches.
    replacements: list[tuple[int, int, str]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.value == "(":
            depth = 1
            index += 1
            while index < len(tokens) and depth > 0:
                if tokens[index].value == "(":
                    depth += 1
                elif tokens[index].value == ")":
                    depth -= 1
                index += 1
            continue
        if token.kind == "word" and token.value.upper() == "SELECT":
            select_tok = token
            distinct_clause = ""
            proj_tok_idx = index + 1
            if (proj_tok_idx < len(tokens) and tokens[proj_tok_idx].kind == "word"
                    and tokens[proj_tok_idx].value.upper() in {"DISTINCT", "ALL"}):
                if tokens[proj_tok_idx].value.upper() == "DISTINCT":
                    distinct_clause = "DISTINCT "
                proj_start = tokens[proj_tok_idx].end
                proj_tok_idx += 1
            else:
                proj_start = select_tok.end

            depth = 0
            from_tok = None
            qualify_tok = None
            qualify_tok_idx = None
            qualify_end_idx = None
            cursor = proj_tok_idx
            while cursor < len(tokens):
                tok = tokens[cursor]
                if tok.value == "(":
                    depth += 1
                elif tok.value == ")":
                    depth -= 1
                elif depth == 0 and tok.kind == "word":
                    upper = tok.value.upper()
                    if upper == "FROM" and from_tok is None:
                        from_tok = tok
                    elif upper == "QUALIFY":
                        if qualify_tok is not None:
                            raise DorisError(
                                "同一个 SELECT 查询中不能有多个 QUALIFY 子句",
                                code=1064, sqlstate="42000")
                        qualify_tok = tok
                        qualify_tok_idx = cursor
                    elif (upper in _QUALIFY_SET_KEYWORDS
                          or qualify_tok is not None
                          and upper in _QUALIFY_TAIL_KEYWORDS):
                        qualify_end_idx = cursor
                        break
                cursor += 1
            if qualify_tok is not None:
                assert qualify_tok_idx is not None
                proj_end = from_tok.start if from_tok is not None else qualify_tok.start
                proj_text = text[proj_start:proj_end]
                from_where = (text[from_tok.start:qualify_tok.start].rstrip()
                              if from_tok is not None else "")
                pred_stop_idx = (qualify_end_idx if qualify_end_idx is not None
                                 else len(tokens))
                if pred_stop_idx <= qualify_tok_idx + 1:
                    raise DorisError("QUALIFY 缺少谓词表达式",
                                     code=1064, sqlstate="42000")
                pred_end = (tokens[qualify_end_idx].start
                            if qualify_end_idx is not None else len(text))
                predicate = text[qualify_tok.end:tokens[pred_stop_idx - 1].end].strip()
                if not predicate:
                    raise DorisError("QUALIFY 缺少谓词表达式",
                                     code=1064, sqlstate="42000")

                spans = _split_qualify_projection_spans(proj_text)
                raw_items = [_qualify_item_info(proj_text[s:e]) for s, e in spans]
                name_counts: dict[str, int] = {}
                for out_name, _kind, _a_start, _a_end in raw_items:
                    folded = out_name.casefold()
                    name_counts[folded] = name_counts.get(folded, 0) + 1

                inner_parts: list[str] = []
                outer_parts: list[str] = []
                for (span_start, span_end), (out_name, kind, a_start, a_end) in zip(
                        spans, raw_items):
                    item_text = proj_text[span_start:span_end]
                    quoted_out = _quote(out_name)
                    if name_counts[out_name.casefold()] > 1:
                        internal = state.fresh_name("col")
                        if kind in {"explicit_as", "implicit"} and a_start is not None:
                            inner_parts.append(
                                item_text[:a_start].rstrip() + f" AS {internal}")
                        else:
                            inner_parts.append(f"{item_text.strip()} AS {internal}")
                        outer_parts.append(f"{internal} AS {quoted_out}")
                    elif kind == "expr":
                        inner_parts.append(f"{item_text.strip()} AS {quoted_out}")
                        outer_parts.append(quoted_out)
                    else:
                        inner_parts.append(item_text.strip())
                        outer_parts.append(quoted_out)

                helper_alias = state.fresh_helper()
                sub_alias = state.fresh_name("sub")
                from_prefix = f" {from_where}" if from_where else ""
                rewritten_select = (
                    f"SELECT {distinct_clause}{', '.join(outer_parts)} "
                    f"FROM (SELECT {', '.join(inner_parts)}, ({predicate}\n) AS {helper_alias}"
                    f"{from_prefix}) AS {sub_alias} "
                    f"WHERE {helper_alias}"
                )
                if qualify_end_idx is not None:
                    # Keep trailing whitespace between SELECT...QUALIFY and ORDER/LIMIT/UNION.
                    rewritten_select += " "
                replacements.append((select_tok.start, pred_end, rewritten_select))
            index = cursor
            continue
        index += 1
    return _apply_replacements(text, replacements)


def _rewrite_qualify(statement: str) -> str:
    tokens = _tokens(statement)
    if not any(token.kind == "word" and token.value.upper() == "QUALIFY"
               for token in tokens):
        return statement
    if _qualify_needs_param_numbering(tokens):
        statement = _number_positional_params(statement, tokens)
    return _rewrite_qualify_range(statement, _QualifyState(statement))


def describe_select(session: DorisSession, statement: str,
                    parameter_count: int, *,
                    cte_outputs: dict[str, list[tuple[str, str | None]]] | None = None) -> Result:
    """Return SELECT metadata without fetching rows or starting a transaction."""
    text = statement.strip().removesuffix(";").rstrip()
    with with_sql_limits(session.max_sql_tokens, session.max_sql_nesting):
        tokens = _tokens(text)
        _validate_select_subset(first_keyword(text), tokens, text)
        rewritten = _rewrite_sqlite_statement(
            session, text, bound_parameters=True)
    try:
        cursor = session.conn.execute(
            f"SELECT * FROM ({rewritten}) LIMIT 0", (0,) * parameter_count)
        columns = [str(column[0]) for column in cursor.description or ()]
        cursor.close()
    except sqlite3.Error as exc:
        if is_sqlite_busy_error(exc):
            raise DorisError("Lock wait timeout exceeded; try restarting transaction",
                             code=1205, sqlstate="HY000") from None
        raise DorisError(str(exc), code=1064, sqlstate="42000") from None
    column_limit = session.max_result_columns
    if len(columns) > column_limit:
        raise DorisError(
            f"查询结果最多返回 {column_limit} 列",
            code=1235, sqlstate="42000")
    return Result(columns, [], column_types=(
        [None] * len(columns) if "_doris_memory_block" in rewritten
        else _infer_projection_types(
            session, text, columns,
            cte_outputs={} if cte_outputs is None else cte_outputs)))


def validate_prepared_insert(session: DorisSession, statement: str,
                             parameter_count: int) -> None:
    """Compile an INSERT with EXPLAIN so PREPARE never applies its writes."""
    text = statement.strip().removesuffix(";").rstrip()
    tokens = _tokens(text)
    if any(token.kind == "word" and token.value.upper() == "RETURNING"
           for token in tokens):
        raise DorisError("DorisCompat v1 不支持 INSERT RETURNING",
                         code=1235, sqlstate="42000")
    _reject_sqlite_insert_conflict_syntax(tokens)
    overwrite = _parse_insert_overwrite(text)
    if overwrite is not None:
        database = _selected_database(session, overwrite[0])
        if database.casefold() == INFORMATION_SCHEMA:
            raise DorisError("information_schema 是只读系统数据库",
                             code=1044, sqlstate="42000")
        record = session.table_record(database, overwrite[1])
        if record is None:
            raise DorisError(f"表不存在：{database}.{overwrite[1]}",
                             code=1146, sqlstate="42S02")
        _resolve_overwrite_columns(record, overwrite[3])
        rewritten = _rewrite_sqlite_statement(
            session, overwrite[2], bound_parameters=True)
        try:
            cursor = session.conn.execute(
                f"EXPLAIN {rewritten}", (0,) * parameter_count)
            cursor.close()
        except sqlite3.Error as exc:
            raise DorisError(str(exc), code=1064, sqlstate="42000") from None
        return
    rewritten = _rewrite_sqlite_statement(
        session, text, bound_parameters=True)
    try:
        cursor = session.conn.execute(
            f"EXPLAIN {rewritten}", (0,) * parameter_count)
        cursor.close()
    except sqlite3.Error as exc:
        raise DorisError(str(exc), code=1064, sqlstate="42000") from None


def validate_prepared_update(session: DorisSession, statement: str,
                             parameter_count: int) -> None:
    """Compile an UPDATE with EXPLAIN so PREPARE never applies its writes."""
    text = statement.strip().removesuffix(";").rstrip()
    _update_statement_details(session, text)
    rewritten = _rewrite_sqlite_statement(
        session, text, bound_parameters=True)
    try:
        cursor = session.conn.execute(
            f"EXPLAIN {rewritten}", (0,) * parameter_count)
        cursor.close()
    except sqlite3.Error as exc:
        raise DorisError(str(exc), code=1064, sqlstate="42000") from None


def validate_prepared_delete(session: DorisSession, statement: str,
                             parameter_count: int) -> None:
    """Compile a DELETE with EXPLAIN without applying its writes."""
    text = statement.strip().removesuffix(";").rstrip()
    _delete_statement_details(session, text)
    rewritten = _rewrite_sqlite_statement(
        session, text, bound_parameters=True)
    try:
        cursor = session.conn.execute(
            f"EXPLAIN {rewritten}", (0,) * parameter_count)
        cursor.close()
    except sqlite3.Error as exc:
        raise DorisError(str(exc), code=1064, sqlstate="42000") from None


def _implicit_default_expression(column: ColumnMetadata) -> str:
    """Return the local DorisCompat default for an omitted required column."""
    root = _type_root(column["type"])
    if root in {"VARCHAR", "CHAR", "STRING", "TEXT", "JSON", "JSONB", "IP",
                "IPV4", "IPV6", "VARIANT", "TIME", "TIMEV2"}:
        return "''"
    if root in {"TINYINT", "SMALLINT", "INT", "INTEGER", "BIGINT", "INT1", "INT2",
                "INT4", "INT8", "BOOLEAN", "BOOL", "YEAR"}:
        return "0"
    if root in {"FLOAT", "DOUBLE", "REAL"}:
        return "0.0"
    if root in _DECIMAL_TYPES or root == "LARGEINT":
        return "'0'"
    if root in {"DATE", "DATETIME"}:
        raise DorisError(
            f"DorisCompat cannot infer an implicit value for required {root} column "
            f"{column['name']}", code=1364, sqlstate="HY000")
    raise DorisError(
        f"DorisCompat cannot infer an implicit value for required column {column['name']} "
        f"of type {column['type']}", code=1364, sqlstate="HY000")


def _unwrap_parenthesized_insert_query(statement: str) -> str:
    """Unwrap outer parentheses wrapping an entire INSERT ... (SELECT|WITH ...) query."""
    tokens = _tokens(statement)
    if (len(tokens) < 4
            or tokens[0].kind != "word" or tokens[0].value.upper() != "INSERT"
            or tokens[1].kind != "word" or tokens[1].value.upper() != "INTO"):
        return statement

    def matching_close(opening: int, end: int) -> int | None:
        depth = 0
        for index in range(opening, end):
            if tokens[index].kind == "symbol" and tokens[index].value == "(":
                depth += 1
            elif tokens[index].kind == "symbol" and tokens[index].value == ")":
                depth -= 1
                if depth == 0:
                    return index
        return None

    cursor = 2
    if cursor >= len(tokens) or tokens[cursor].kind not in {"word", "identifier"}:
        return statement
    cursor += 1
    while (cursor + 1 < len(tokens)
           and tokens[cursor].kind == "symbol" and tokens[cursor].value == "."
           and tokens[cursor + 1].kind in {"word", "identifier"}):
        cursor += 2
    peek = cursor
    while (peek < len(tokens)
           and tokens[peek].kind == "symbol" and tokens[peek].value == "("):
        peek += 1
    starts_with_query = (
        peek > cursor and peek < len(tokens)
        and tokens[peek].kind == "word"
        and tokens[peek].value.upper() in {"SELECT", "WITH"})
    if peek > cursor and not starts_with_query:
        close = matching_close(cursor, len(tokens))
        if close is None:
            return statement
        cursor = close + 1

    end = len(tokens) - 1
    if end >= cursor and tokens[end].kind == "symbol" and tokens[end].value == ";":
        end -= 1

    pairs: list[tuple[int, int]] = []
    start = cursor
    while (start < end
           and tokens[start].kind == "symbol" and tokens[start].value == "("
           and tokens[end].kind == "symbol" and tokens[end].value == ")"):
        if matching_close(start, end + 1) != end:
            return statement
        pairs.append((start, end))
        inner = tokens[start + 1]
        if inner.kind == "word" and inner.value.upper() in {"SELECT", "WITH"}:
            outer_start = tokens[pairs[0][0]].start
            opening_pad = (
                " " if outer_start > 0 and not statement[outer_start - 1].isspace()
                else "")
            replacements = []
            for index, (open_idx, close_idx) in enumerate(pairs):
                replacements.append((
                    tokens[open_idx].start, tokens[open_idx].end,
                    opening_pad if index == 0 else ""))
                replacements.append((tokens[close_idx].start, tokens[close_idx].end, ""))
            return _apply_replacements(statement, replacements)
        if inner.kind == "symbol" and inner.value == "(":
            start += 1
            end -= 1
            continue
        return statement
    return statement


def _rewrite_implicit_insert_defaults(session: DorisSession, statement: str) -> str:
    """Fill omitted local NOT NULL columns for explicit-list INSERT compatibility.

    This deliberately applies only to explicit target lists. Explicit DEFAULT or NULL
    expressions remain in their original positions, and auto-increment values retain
    their dedicated allocation path.
    """
    tokens = _tokens(statement)
    if (len(tokens) < 3 or tokens[0].value.upper() != "INSERT"
            or tokens[1].kind != "word" or tokens[1].value.upper() != "INTO"):
        return statement
    database, table_name, position = _read_qualified_identifier(statement, tokens[1].end)
    position = _skip_space(statement, position)
    if position >= len(statement) or statement[position] != "(":
        return statement
    target_text, target_end = _parenthesized(statement, position)
    database = _selected_database(session, database)
    record = session.table_record(database, table_name)
    if record is None:
        return statement
    target_columns = [_read_identifier(item, 0)[0] for item in _split_top_level(target_text)]
    target_names = {name.casefold() for name in target_columns}
    omitted = [
        column for column in record["columns"]
        if (not column["nullable"] and column["default"] is None
            and not column.get("auto_increment")
            and column["name"].casefold() not in target_names)
    ]
    if not omitted:
        return statement
    defaults = [_implicit_default_expression(column) for column in omitted]
    expanded_target = target_text.rstrip() + ", " + ", ".join(
        _quote(column["name"]) for column in omitted)
    source_position = _skip_sql_trivia(statement, target_end)
    source_tokens = _tokens(statement[source_position:])
    depth = 0
    source = None
    for token in source_tokens:
        if token.value == "(":
            depth += 1
            continue
        if token.value == ")":
            depth = max(0, depth - 1)
            continue
        if (depth == 0 and token.kind == "word"
                and token.value.upper() in {"VALUES", "SELECT"}):
            source = token
            break
    if source is None:
        return statement
    source_start = source_position + source.start
    if source.value.upper() == "VALUES":
        replacements: list[tuple[int, int, str]] = [(position + 1, target_end - 1, expanded_target)]
        row_position = _skip_sql_trivia(statement, source_position + source.end)
        while row_position < len(statement) and statement[row_position] == "(":
            _contents, row_end = _parenthesized(statement, row_position)
            replacements.append((row_end - 1, row_end - 1, ", " + ", ".join(defaults)))
            row_position = _skip_sql_trivia(statement, row_end)
            if row_position >= len(statement) or statement[row_position] != ",":
                break
            row_position = _skip_sql_trivia(statement, row_position + 1)
        return _apply_replacements(statement, replacements)

    all_tokens = _tokens(statement)
    source_index = next(index for index, token in enumerate(all_tokens)
                        if token.start == source_start)
    select_indexes: list[int] = []
    depth = 0
    for index, token in enumerate(all_tokens[source_index:], source_index):
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and token.kind == "word" and token.value.upper() == "SELECT":
            select_indexes.append(index)
    replacements = [(position + 1, target_end - 1, expanded_target)]
    projection_boundaries = {
        "FROM", "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT", "UNION", "INTERSECT", "EXCEPT"}
    for select_index in select_indexes:
        projection_end = len(statement)
        depth = 0
        for token in all_tokens[select_index + 1:]:
            if token.value == "(":
                depth += 1
            elif token.value == ")":
                depth = max(0, depth - 1)
            elif (depth == 0 and ((token.kind == "word"
                                  and token.value.upper() in projection_boundaries)
                                 or token.value == ";")):
                projection_end = token.start
                break
        replacements.append((projection_end, projection_end, ", " + ", ".join(defaults)))
    return _apply_replacements(statement, replacements)


def _auto_increment_insert_target(
        session: DorisSession, statement: str
        ) -> tuple[TableMetadata, ColumnMetadata] | None:
    tokens = _tokens(statement)
    if (len(tokens) < 3 or tokens[0].kind != "word"
            or tokens[0].value.upper() != "INSERT"
            or tokens[1].kind != "word" or tokens[1].value.upper() != "INTO"):
        return None
    database, table_name, position = _read_qualified_identifier(
        statement, tokens[1].end)
    database = _selected_database(session, database)
    record = session.table_record(database, table_name)
    if record is None:
        return None
    column = next((column for column in record["columns"]
                   if column.get("auto_increment")), None)
    if column is None:
        return None
    position = _skip_space(statement, position)
    if position < len(statement) and statement[position] == "(":
        columns_text, _ = _parenthesized(statement, position)
        declared = {item["name"].casefold() for item in record["columns"]}
        hidden_rowids = {"rowid", "_rowid_", "oid"} - declared
        for item in _split_top_level(columns_text):
            column_name, end = _read_identifier(item, 0)
            if item[end:].strip():
                raise DorisError("INSERT 列列表语法错误", code=1064,
                                 sqlstate="42000")
            if column_name.casefold() in hidden_rowids:
                raise DorisError(
                    "AUTO_INCREMENT INSERT 不支持显式指定 SQLite rowid 别名",
                    code=1235, sqlstate="42000")
    return record, column


def _rowid_alias(columns: list[ColumnMetadata]) -> str:
    names = {column["name"].casefold() for column in columns}
    alias = next((name for name in ("rowid", "_rowid_", "oid")
                  if name.casefold() not in names), None)
    if alias is None:
        raise DorisError(
            "AUTO_INCREMENT 暂不支持同时声明 rowid、_rowid_ 和 oid 列",
            code=1235, sqlstate="42000")
    return alias


def _prepare_auto_increment_values(
        statement: str, bindings: tuple, record: TableMetadata,
        column: ColumnMetadata) -> tuple[str, tuple]:
    tokens = _tokens(statement)
    _, _, position = _read_qualified_identifier(statement, tokens[1].end)
    position = _skip_space(statement, position)
    if position < len(statement) and statement[position] == "(":
        column_text, position = _parenthesized(statement, position)
        insert_columns = [_read_identifier(item, 0)[0]
                          for item in _split_top_level(column_text)]
    else:
        insert_columns = [item["name"] for item in record["columns"]]
    auto_index = next((index for index, name in enumerate(insert_columns)
                       if name.casefold() == column["name"].casefold()), None)
    if auto_index is None:
        return statement, bindings
    values = next((token for token in tokens
                   if token.start >= position and token.kind == "word"
                   and token.value.upper() == "VALUES"), None)
    if values is None:
        return _prepare_auto_increment_select(statement, position, auto_index), bindings

    parameter_positions = {}
    parameter_index = 0
    for token in tokens:
        if token.kind == "symbol" and token.value == "?":
            parameter_positions[token.start] = parameter_index
            parameter_index += 1
    updated_bindings = list(bindings)
    replacements = []
    position = _skip_sql_trivia(statement, values.end)
    while position < len(statement) and statement[position] == "(":
        contents, end = _parenthesized(statement, position)
        spans = _split_top_level_spans(contents)
        if auto_index < len(spans):
            start, stop = spans[auto_index]
            raw_value = contents[start:stop]
            left_trim = len(raw_value) - len(raw_value.lstrip())
            right_trim = len(raw_value.rstrip())
            expression = raw_value.strip()
            absolute_start = position + 1 + start + left_trim
            absolute_end = position + 1 + start + right_trim
            unwrapped = expression
            while unwrapped.startswith("("):
                try:
                    inner, closing = _parenthesized(unwrapped, 0)
                except DorisError:
                    break
                if unwrapped[closing:].strip():
                    break
                unwrapped = inner.strip()
            if re.fullmatch(
                    r"[+-]?(?:0+(?:\.0*)?|\.0+)(?:[eE][+-]?\d+)?",
                    unwrapped):
                replacements.append((absolute_start, absolute_end, "NULL"))
            else:
                expression_tokens = _tokens(expression)
                parameter_value = (
                    parameter_positions.get(absolute_start)
                    if len(expression_tokens) == 1
                    and expression_tokens[0].kind == "symbol"
                    and expression_tokens[0].value == "?" else None)
                if (parameter_value is not None
                        and parameter_value < len(updated_bindings)
                        and isinstance(updated_bindings[parameter_value], (int, float))
                        and updated_bindings[parameter_value] == 0):
                    updated_bindings[parameter_value] = None
                elif unwrapped.upper() != "NULL":
                    replacements.append((
                        absolute_start, absolute_end,
                        f"NULLIF({expression}, 0)"))
        position = _skip_sql_trivia(statement, end)
        if position >= len(statement) or statement[position] != ",":
            break
        position = _skip_sql_trivia(statement, position + 1)
    return _apply_replacements(statement, replacements), tuple(updated_bindings)


def _prepare_auto_increment_select(statement: str, position: int,
                                  auto_index: int) -> str:
    tokens = _tokens(statement)
    select = next((token for token in tokens
                   if token.start >= position and token.kind == "word"
                   and token.value.upper() == "SELECT"), None)
    if select is None:
        return statement
    depth = 0
    from_start = len(statement)
    for token in tokens:
        if token.start < select.end:
            continue
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth = max(0, depth - 1)
        elif (depth == 0 and token.kind == "word"
              and token.value.upper() == "FROM"):
            from_start = token.start
            break
    projection_start = select.end
    first_projection_tokens = _tokens(statement[projection_start:from_start])
    if (first_projection_tokens and first_projection_tokens[0].kind == "word"
            and first_projection_tokens[0].value.upper() == "DISTINCT"):
        projection_start += first_projection_tokens[0].end
    spans = _split_top_level_spans(statement[projection_start:from_start])
    if auto_index >= len(spans):
        return statement
    start, stop = spans[auto_index]
    text = statement[projection_start + start:projection_start + stop]
    left = len(text) - len(text.lstrip())
    right = len(text.rstrip())
    expression = text.strip()
    expression_tokens = _tokens(expression)
    depth = 0
    alias_start = None
    for token in expression_tokens:
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth -= 1
        elif (depth == 0 and token.kind == "word"
              and token.value.upper() == "AS"):
            alias_start = token.start
            break
    if alias_start is None and len(expression_tokens) > 1:
        last = expression_tokens[-1]
        previous = expression_tokens[-2]
        reserved = {"END", "NULL", "TRUE", "FALSE", "ASC", "DESC", "COLLATE"}
        if (last.kind in {"word", "identifier"}
                and last.value.upper() not in reserved
                and not last.value.isdigit()
                and previous.value not in {".", "+", "-", "*", "/", "%", "="}):
            alias_start = last.start
    value_expression = (expression if alias_start is None
                        else expression[:alias_start].rstrip())
    alias = ("" if alias_start is None
             else " " + expression[alias_start:].strip())
    replacement = f"NULLIF({value_expression}, 0){alias}"
    return _apply_replacements(statement, [(
        projection_start + start + left,
        projection_start + start + right,
        replacement)])


def _execute_auto_increment_insert(session: DorisSession, statement: str,
                                   bindings: tuple, record: TableMetadata,
                                   column: ColumnMetadata) -> Result:
    physical = record["physical"]
    auto_name = column["name"]
    rowid = _rowid_alias(record["columns"])
    tokens = _tokens(statement)
    insertion = tokens[-1].end
    rewritten = (statement[:insertion]
                 + f" RETURNING {_quote(rowid)}, {_quote(auto_name)}"
                 + statement[insertion:])
    try:
        with _savepoint(session.conn, "doris_auto_increment_insert"):
            session.conn.execute(
                "UPDATE _doris_catalog_autoincrement "
                "SET high_watermark = high_watermark WHERE physical = ?",
                (physical,))
            high_watermark = session.catalog.auto_increment_high_watermark(physical)
            prior_max = session.conn.execute(
                f"SELECT MAX({_quote(auto_name)}) FROM {_quote(physical)}"
            ).fetchone()[0]
            if prior_max is not None:
                if not isinstance(prior_max, int):
                    raise DorisError("AUTO_INCREMENT 存量值必须为整数",
                                     code=1235, sqlstate="42000")
                high_watermark = max(high_watermark, prior_max)
            cursor = session.conn.execute(rewritten, bindings)
            returned = sorted(cursor.fetchall(), key=lambda row: int(row[0]))
            affected = max(0, int(cursor.rowcount))
            if not returned:
                return Result([], [], affected_rows=affected)
            generated_ids = []
            inserted_ids = []
            for rowid_value, value in returned:
                if value is None or value == 0:
                    if high_watermark >= (1 << 63) - 1:
                        raise DorisError("AUTO_INCREMENT 已达到 SQLite 整数上限",
                                         code=1467, sqlstate="HY000")
                    high_watermark += 1
                    session.conn.execute(
                        f"UPDATE {_quote(physical)} SET {_quote(auto_name)} = ? "
                        f"WHERE {_quote(rowid)} = ?", (high_watermark, rowid_value))
                    generated_ids.append(high_watermark)
                    inserted_ids.append(high_watermark)
                elif isinstance(value, int):
                    high_watermark = max(high_watermark, value)
                    inserted_ids.append(value)
                else:
                    raise DorisError("AUTO_INCREMENT 值必须为整数",
                                     code=1235, sqlstate="42000")
            session.catalog.set_auto_increment_high_watermark(
                physical, high_watermark)
            insert_id = generated_ids[0] if generated_ids else inserted_ids[0]
    except CatalogError as exc:
        raise DorisError(str(exc), code=1105) from None
    session.last_insert_id = insert_id
    return Result([], [], affected_rows=affected, last_insert_id=insert_id)


def _execute_sqlite(session: DorisSession, statement: str, *,
                    max_rows: int | None = None,
                    max_bytes: int | None = None,
                    parameters: Sequence | None = None) -> Result:
    if first_keyword(statement) == "INSERT":
        statement = _unwrap_parenthesized_insert_query(statement)
        auto_target = _auto_increment_insert_target(session, statement)
    else:
        auto_target = None
    bindings = tuple(parameters or ())
    if auto_target is not None:
        statement, bindings = _prepare_auto_increment_values(
            statement, bindings, auto_target[0], auto_target[1])
    rewritten = _rewrite_sqlite_statement(
        session, statement,
        bound_parameters=parameters is not None,
        parameters=bindings if parameters is not None else None)
    try:
        if auto_target is not None:
            return _execute_auto_increment_insert(
                session, rewritten, bindings, auto_target[0], auto_target[1])
        if max_bytes is not None and first_keyword(statement) == "SELECT":
            probe = session.conn.execute(
                f"SELECT * FROM ({rewritten}) LIMIT 0", bindings)
            column_count = len(probe.description or ())
            probe.close()
            column_limit = session.max_result_columns
            if column_count > column_limit:
                raise DorisError(
                    f"查询结果最多返回 {column_limit} 列",
                    code=1235, sqlstate="42000")
        cursor = session.conn.execute(rewritten, bindings)
        if cursor.description is not None:
            names = [str(column[0]) for column in cursor.description]
            rows, truncated = _fetch_rows(cursor, max_rows, max_bytes)
            column_types = (
                [None] * len(names) if "_doris_memory_block" in rewritten
                else _infer_projection_types(session, statement, names))
            return Result(names, rows, truncated=truncated, column_types=column_types)
        return Result([], [], affected_rows=max(0, int(cursor.rowcount)),
                      last_insert_id=int(cursor.lastrowid or 0))
    except DorisError:
        raise
    except sqlite3.IntegrityError as exc:
        message = str(exc)
        if "DORIS_BITMAP_VALID" in message:
            raise DorisError("无效的本地 BITMAP 序列化", code=1105,
                             sqlstate="HY000") from None
        if "DORIS_LARGEINT_VALID" in message:
            raise DorisError("LARGEINT 值必须是有符号 128 位整数",
                             code=1264, sqlstate="22003") from None
        if "UNIQUE constraint failed" in message or "PRIMARY KEY" in message:
            raise DorisError(message, code=1062, sqlstate="23000") from None
        raise DorisError(message, code=1064, sqlstate="42000") from None
    except sqlite3.Error as exc:
        message = str(exc)
        if ("BITMAP_" in statement.upper()
                and "user-defined" in message.lower()):
            raise DorisError("无效的本地 BITMAP 序列化", code=1105,
                             sqlstate="HY000") from None
        if "interrupted" in message.lower():
            raise DorisError("查询超过时间限制", code=3024) from None
        if is_sqlite_busy_error(exc):
            raise DorisError("Lock wait timeout exceeded; try restarting transaction",
                             code=1205, sqlstate="HY000") from None
        if _sqlite_value_too_big(exc):
            raise DorisError("单个 SQLite 值超过 DorisCompat v1 的 8 MiB 限制",
                             code=1406, sqlstate="22001") from None
        raise DorisError(message, code=1064, sqlstate="42000") from None


def _fetch_rows(cursor, max_rows: int | None, max_bytes: int | None):
    if max_rows is None and max_bytes is None:
        return [tuple(row) for row in cursor.fetchall()], False
    rows: list[tuple] = []
    size = 0
    while (raw := cursor.fetchone()) is not None:
        if max_rows is not None and len(rows) >= max_rows:
            return rows, True
        row = tuple(raw)
        row_size = 0
        for value in row:
            row_size += _value_size(value)
            if max_bytes is not None and size + row_size > max_bytes:
                return rows, True
        rows.append(row)
        size += row_size
    return rows, False


def _value_size(value) -> int:
    if value is None:
        return 1
    if isinstance(value, memoryview):
        size = value.nbytes
    elif isinstance(value, (bytes, bytearray)):
        size = len(value)
    else:
        text = value if isinstance(value, str) else str(value)
        size = _utf8_size(text)
    return size + 9


def _utf8_size(value: str) -> int:
    if value.isascii():
        return len(value)
    return sum(len(value[start:start + _UTF8_SIZE_CHUNK_CHARS].encode("utf-8"))
               for start in range(0, len(value), _UTF8_SIZE_CHUNK_CHARS))


def _canonical_largeint_literal(value: str) -> str:
    digits = value.lstrip("+-").lstrip("0") or "0"
    if len(digits) > 39:
        raise DorisError("LARGEINT 值超出有符号 128 位范围",
                         code=1264, sqlstate="22003")
    parsed = int(value)
    if not -(1 << 127) <= parsed < (1 << 127):
        raise DorisError("LARGEINT 值超出有符号 128 位范围",
                         code=1264, sqlstate="22003")
    return _sql_string(str(parsed))


def _largeint_literal_replacement(value: str) -> str | None:
    tokens = _tokens(value)
    if (len(tokens) == 1 and tokens[0].kind == "word"
            and re.fullmatch(r"[0-9]+", tokens[0].value)):
        return _canonical_largeint_literal(tokens[0].value)
    if (len(tokens) == 2 and tokens[0].kind == "symbol"
            and tokens[0].value in {"+", "-"} and tokens[1].kind == "word"
            and re.fullmatch(r"[0-9]+", tokens[1].value)):
        return _canonical_largeint_literal(tokens[0].value + tokens[1].value)
    if (len(tokens) == 1 and tokens[0].kind == "string"
            and re.fullmatch(r"[+-]?[0-9]+", tokens[0].value)):
        return _canonical_largeint_literal(tokens[0].value)
    return None


def _rewrite_insert_literals(session: DorisSession, statement: str) -> str:
    tokens = _tokens(statement)
    into_index = next((index for index, token in enumerate(tokens)
                       if token.kind == "word" and token.value.upper() == "INTO"), None)
    if into_index is None or into_index + 1 >= len(tokens):
        return statement
    table_token = tokens[into_index + 1]
    if table_token.kind not in {"word", "identifier"}:
        return statement
    database = None
    table_name = table_token.value
    end = table_token.end
    next_index = into_index + 2
    if (next_index + 1 < len(tokens) and tokens[next_index].value == "."
            and tokens[next_index + 1].kind in {"word", "identifier"}):
        database = table_name
        table_name = tokens[next_index + 1].value
        end = tokens[next_index + 1].end
        next_index += 2
    database = _selected_database(session, database)
    record = session.table_record(database, table_name)
    if record is None:
        return statement
    column_names = [column["name"] for column in record["columns"]]
    position = _skip_space(statement, end)
    if position < len(statement) and statement[position] == "(":
        columns_text, position = _parenthesized(statement, position)
        column_names = [_read_identifier(item, 0)[0]
                        for item in _split_top_level(columns_text)]
    decimal_positions = {
        index for index, name in enumerate(column_names)
        if (column := next((item for item in record["columns"]
                            if item["name"].casefold() == name.casefold()), None))
        and _type_root(column["type"]) in _DECIMAL_TYPES
    }
    largeint_positions = {
        index for index, name in enumerate(column_names)
        if (column := next((item for item in record["columns"]
                            if item["name"].casefold() == name.casefold()), None))
        and _type_root(column["type"]) == "LARGEINT"
    }
    if not decimal_positions and not largeint_positions:
        return statement
    remaining_tokens = _tokens(statement[position:])
    values_token = next((token for token in remaining_tokens
                         if token.kind == "word" and token.value.upper() == "VALUES"), None)
    if values_token is None:
        select_token = next((token for token in _tokens(statement[position:])
                             if token.kind == "word"
                             and token.value.upper() == "SELECT"), None)
        if select_token is None or not largeint_positions:
            return statement
        projection_start = position + select_token.end
        if re.match(r"(?is)\s*DISTINCT\b", statement[projection_start:]):
            distinct = re.match(r"(?is)\s*DISTINCT\b", statement[projection_start:])
            assert distinct is not None
            projection_start += distinct.end()
        tokens = _tokens(statement)
        depth = 0
        projection_end = len(statement)
        for token in tokens:
            if token.start < projection_start:
                continue
            if token.value == "(":
                depth += 1
            elif token.value == ")":
                depth = max(0, depth - 1)
            elif (depth == 0 and token.kind == "word"
                  and token.value.upper() == "FROM"):
                projection_end = token.start
                break
        replacements = []
        projection = statement[projection_start:projection_end]
        for column_index, (start, stop) in enumerate(_split_top_level_spans(projection)):
            if column_index not in largeint_positions:
                continue
            raw = projection[start:stop]
            replacement = _largeint_literal_replacement(raw)
            if replacement is not None:
                left = len(raw) - len(raw.lstrip())
                right = len(raw.rstrip())
                replacements.append((projection_start + start + left,
                                     projection_start + start + right, replacement))
        return _apply_replacements(statement, replacements)
    index = position + values_token.end
    replacements: list[tuple[int, int, str]] = []
    while True:
        index = _skip_space(statement, index)
        if index >= len(statement) or statement[index] != "(":
            break
        contents, end = _parenthesized(statement, index)
        for column_index, (start, stop) in enumerate(_split_top_level_spans(contents)):
            value = contents[start:stop].strip()
            if column_index in largeint_positions:
                replacement = _largeint_literal_replacement(value)
                if replacement is not None:
                    left = start + len(contents[start:stop]) - len(contents[start:stop].lstrip())
                    right = stop - (len(contents[start:stop]) - len(contents[start:stop].rstrip()))
                    replacements.append((index + 1 + left, index + 1 + right,
                                         replacement))
            elif (column_index in decimal_positions
                  and re.fullmatch(
                      r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", value)):
                left = start + len(contents[start:stop]) - len(contents[start:stop].lstrip())
                right = stop - (len(contents[start:stop]) - len(contents[start:stop].rstrip()))
                replacements.append((index + 1 + left, index + 1 + right,
                                     _sql_string(value)))
        index = _skip_space(statement, end)
        if index >= len(statement) or statement[index] != ",":
            break
        index += 1
    return _apply_replacements(statement, replacements)


def _rewrite_decimal_aggregates(session: DorisSession, statement: str) -> str:
    tokens = _tokens(statement)
    tables, aliases = _referenced_tables(session, statement)
    replacements: list[tuple[int, int, str]] = []
    for index, token in enumerate(tokens[:-1]):
        if (token.kind != "word" or token.value.upper() not in {"SUM", "AVG"}
                or tokens[index + 1].value != "("):
            continue
        depth = 0
        closing = None
        for candidate in range(index + 1, len(tokens)):
            if tokens[candidate].value == "(":
                depth += 1
            elif tokens[candidate].value == ")":
                depth -= 1
                if depth == 0:
                    closing = candidate
                    break
        if closing is None:
            continue
        inner = statement[tokens[index + 1].end:tokens[closing].start].strip()
        inner_tokens = _tokens(inner)
        if inner_tokens and inner_tokens[0].kind == "word" \
                and inner_tokens[0].value.upper() == "DISTINCT":
            inner = inner[inner_tokens[0].end:].strip()
            inner_tokens = _tokens(inner)
        type_name = _expression_column_type(inner_tokens, tables, aliases)
        if type_name and _type_root(type_name) in _DECIMAL_TYPES:
            function = "DORIS_DECIMAL_SUM" if token.value.upper() == "SUM" else "DORIS_DECIMAL_AVG"
            original_inner = statement[tokens[index + 1].end:tokens[closing].start]
            replacements.append((token.start, tokens[closing].end,
                                 f"{function}({original_inner}) COLLATE DORIS_DECIMAL"))
    return _apply_replacements(statement, replacements)


def _decimal_aggregate_projection_aliases(statement: str) -> set[str]:
    tokens = _tokens(statement)
    if not tokens or tokens[0].value.upper() != "SELECT":
        return set()
    depth = 0
    end = len(statement)
    for token in tokens[1:]:
        if token.kind == "symbol" and token.value == "(":
            depth += 1
        elif token.kind == "symbol" and token.value == ")":
            depth -= 1
        elif (depth == 0 and token.kind == "word"
              and token.value.upper() == "FROM"):
            end = token.start
            break
    projection = statement[tokens[0].end:end].strip()
    projection = re.sub(r"(?is)^DISTINCT\b", "", projection, count=1).strip()
    aliases = set()
    for expression in _split_top_level(projection):
        parts = _tokens(expression)
        depth = 0
        alias_index = None
        for index, part in enumerate(parts):
            if part.kind == "symbol" and part.value == "(":
                depth += 1
            elif part.kind == "symbol" and part.value == ")":
                depth -= 1
            elif (depth == 0 and part.kind == "word"
                  and part.value.upper() == "AS"):
                alias_index = index
                break
        if alias_index is not None and alias_index + 1 < len(parts):
            alias = parts[alias_index + 1]
            expression_parts = parts[:alias_index]
        elif (len(parts) > 1 and parts[-1].kind in {"word", "identifier"}
              and parts[-2].value == ")"):
            alias = parts[-1]
            expression_parts = parts[:-1]
        else:
            continue
        if (alias.kind in {"word", "identifier"}
                and any(part.kind == "word"
                        and part.value.upper() in {
                            "DORIS_DECIMAL_SUM", "DORIS_DECIMAL_AVG"}
                        for part in expression_parts)):
            aliases.add(alias.value.casefold())
    return aliases


def _rewrite_decimal_aggregate_aliases(session: DorisSession,
                                       statement: str) -> str:
    tokens = _tokens(statement)
    aliases: dict[str, str] = {}
    for index, token in enumerate(tokens):
        if (token.kind != "word"
                or token.value.upper() not in {"DORIS_DECIMAL_SUM", "DORIS_DECIMAL_AVG"}
                or index + 1 >= len(tokens) or tokens[index + 1].value != "("):
            continue
        depth = 0
        closing = None
        for candidate in range(index + 1, len(tokens)):
            if tokens[candidate].value == "(":
                depth += 1
            elif tokens[candidate].value == ")":
                depth -= 1
                if depth == 0:
                    closing = candidate
                    break
        if closing is None:
            continue
        alias_index = closing + 1
        if (alias_index + 1 < len(tokens)
                and tokens[alias_index].kind == "word"
                and tokens[alias_index].value.upper() == "COLLATE"):
            alias_index += 2
        while alias_index < len(tokens) and tokens[alias_index].value == ")":
            alias_index += 1
        if (alias_index + 1 < len(tokens)
                and tokens[alias_index].kind == "word"
                and tokens[alias_index].value.upper() == "AS"
                and tokens[alias_index + 1].kind in {"word", "identifier"}):
            alias_token = tokens[alias_index + 1]
            expression_end = tokens[alias_index - 1].end
        elif (alias_index < len(tokens)
              and tokens[alias_index].kind in {"word", "identifier"}
              and tokens[alias_index].value.upper() not in {
                  "FROM", "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT"}
              and (alias_index + 1 == len(tokens)
                   or tokens[alias_index + 1].value in {
                       ",", "FROM", "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT"})):
            alias_token = tokens[alias_index]
            expression_end = tokens[alias_index - 1].end
        else:
            continue
        alias = alias_token.value
        aliases[alias.casefold()] = statement[token.start:expression_end]
    projection_aliases = _decimal_aggregate_projection_aliases(statement)
    if not aliases and not projection_aliases:
        return statement
    tables, _ = _referenced_tables(session, statement)
    source_columns = {
        column["name"].casefold()
        for table in tables for column in table["columns"]
    }
    aliases = {name: expression for name, expression in aliases.items()
               if name not in source_columns}
    wrapped_aliases = projection_aliases - aliases.keys() - source_columns
    if not aliases and not wrapped_aliases:
        return statement

    depth = 0
    having_start = None
    having_end = len(statement)
    for token in tokens:
        if token.kind == "symbol" and token.value == "(":
            depth += 1
        elif token.kind == "symbol" and token.value == ")":
            depth -= 1
        elif depth == 0 and token.kind == "word":
            keyword = token.value.upper()
            if keyword == "HAVING":
                having_start = token.end
            elif having_start is not None and keyword in {"ORDER", "LIMIT"}:
                having_end = token.start
                break
    if wrapped_aliases:
        depth = 0
        order_start = None
        order_end = len(statement)
        for token in tokens:
            if token.kind == "symbol" and token.value == "(":
                depth += 1
            elif token.kind == "symbol" and token.value == ")":
                depth -= 1
            elif depth == 0 and token.kind == "word":
                keyword = token.value.upper()
                if keyword == "ORDER":
                    order_start = token.end
                elif order_start is not None and keyword == "LIMIT":
                    order_end = token.start
                    break
        if order_start is not None:
            for index, token in enumerate(tokens):
                if (token.start < order_start or token.end > order_end
                        or token.kind not in {"word", "identifier"}
                        or token.value.casefold() not in wrapped_aliases):
                    continue
                if ((index > 0 and tokens[index - 1].value == ".")
                        or (index + 1 < len(tokens)
                            and tokens[index + 1].value in {".", "("})):
                    continue
                raise DorisError(
                    "ORDER BY 暂不支持使用被标量函数包裹的 DECIMAL 聚合别名",
                    code=1235, sqlstate="42000")
    if having_start is None:
        return statement
    replacements = []
    for index, token in enumerate(tokens):
        if (token.start < having_start or token.end > having_end
                or token.kind not in {"word", "identifier"}):
            continue
        alias = token.value.casefold()
        if ((index > 0 and tokens[index - 1].value == ".")
                or (index + 1 < len(tokens)
                    and tokens[index + 1].value in {".", "("})):
            continue
        if alias in wrapped_aliases:
            raise DorisError(
                "HAVING 暂不支持比较被标量函数包裹的 DECIMAL 聚合别名",
                code=1235, sqlstate="42000")
        if alias not in aliases:
            continue
        replacements.append((token.start, token.end, aliases[alias]))
    return _apply_replacements(statement, replacements)


def _skip_sql_trivia(statement: str, position: int) -> int:
    while position < len(statement):
        if statement[position].isspace():
            position += 1
            continue
        if _is_dash_comment(statement, position) or statement[position] == "#":
            newline = _line_comment_end(statement, position)
            position = len(statement) if newline >= len(statement) else newline + 1
            continue
        if statement.startswith("/*", position):
            if _is_mysql_version_comment(statement, position):
                raise DorisError("DorisCompat v1 不支持 MySQL 版本注释", code=1235,
                                 sqlstate="42000")
            end = statement.find("*/", position + 2)
            if end < 0:
                raise DorisError("块注释未闭合", code=1064, sqlstate="42000")
            position = end + 2
            continue
        break
    return position


def _right_numeric_literal(statement: str, position: int) -> tuple[int, int, str] | None:
    position = _skip_sql_trivia(statement, position)
    while position < len(statement) and statement[position] == "(":
        position = _skip_sql_trivia(statement, position + 1)
    literal_start = position
    sign = ""
    if position < len(statement) and statement[position] in "+-":
        sign = statement[position]
        position = _skip_sql_trivia(statement, position + 1)
        if position < len(statement) and statement[position] in "+-":
            return None
    number_start = position
    match = _DECIMAL_LITERAL_PATTERN.match(statement, position)
    if match is None:
        return None
    end = match.end()
    value = sign + statement[number_start:end]
    start = literal_start if sign else match.start()
    position = _skip_sql_trivia(statement, end)
    while position < len(statement) and statement[position] == ")":
        position = _skip_sql_trivia(statement, position + 1)
    if position >= len(statement) or statement[position] in ",);":
        return start, end, value
    if statement[position].isalnum() or statement[position] in "_$":
        word_end = position + 1
        while (word_end < len(statement)
               and (statement[word_end].isalnum() or statement[word_end] in "_$")):
            word_end += 1
        if statement[position:word_end].upper() in {
                "FROM", "AND", "OR", "GROUP", "ORDER", "LIMIT", "HAVING",
                "WHEN", "THEN", "ELSE", "AS", "ASC", "DESC"}:
            return start, end, value
    return None


def _right_numeric_string_literal(tokens, index: int) -> bool:
    while index < len(tokens) and tokens[index].kind == "symbol" \
            and tokens[index].value == "(":
        index += 1
    if (index >= len(tokens) or tokens[index].kind != "string"
            or _DECIMAL_LITERAL_PATTERN.fullmatch(tokens[index].value) is None):
        return False
    index += 1
    while (index < len(tokens) and tokens[index].kind == "symbol"
           and tokens[index].value == ")"):
        index += 1
    if index >= len(tokens):
        return True
    token = tokens[index]
    if token.kind == "word" and token.value.upper() in {
            "FROM", "AND", "OR", "GROUP", "ORDER", "LIMIT", "HAVING",
            "WHEN", "THEN", "ELSE", "AS", "ASC", "DESC", "COLLATE", "ESCAPE"}:
        return True
    return token.kind == "symbol" and token.value in {",", ";", ")", "=", "<", ">", "!"}


def _left_numeric_literal(statement: str, tokens, aggregate_index: int,
                          top_level_commas: set[int]) -> tuple[int, int, str] | None:
    cursor = aggregate_index - 1
    while (cursor >= 0 and tokens[cursor].kind == "symbol"
           and tokens[cursor].value == "("):
        cursor -= 1
    if cursor < 0 or tokens[cursor].kind != "symbol":
        return None
    operator_start = cursor
    if (cursor > 0 and tokens[cursor - 1].kind == "symbol"
            and (tokens[cursor - 1].value, tokens[cursor].value) in {
                ("<", "="), (">", "="), ("<", ">"), ("!", "=")}):
        operator_start -= 1
    elif tokens[cursor].value not in {"=", "<", ">"}:
        return None

    number_index = operator_start - 1
    while (number_index >= 0 and tokens[number_index].kind == "symbol"
           and tokens[number_index].value == ")"):
        number_index -= 1
    if number_index < 0:
        return None
    end = tokens[number_index].end
    start = end
    while start > 0 and statement[start - 1] in _DECIMAL_LITERAL_CHARS:
        start -= 1
    if (start == end
            or _DECIMAL_LITERAL_PATTERN.fullmatch(statement, start, end) is None):
        return None

    first_number_token = number_index
    while (first_number_token > 0
           and tokens[first_number_token - 1].end > start):
        first_number_token -= 1
    literal_start = start
    literal_value = statement[start:end]
    anchor = first_number_token - 1
    if (anchor >= 0 and tokens[anchor].kind == "symbol"
            and tokens[anchor].value in {"+", "-"}):
        literal_start = tokens[anchor].start
        literal_value = tokens[anchor].value + literal_value
        anchor -= 1
    while (anchor >= 0 and tokens[anchor].kind == "symbol"
           and tokens[anchor].value == "("):
        anchor -= 1
    if anchor < 0 or anchor in top_level_commas:
        return literal_start, end, literal_value
    token = tokens[anchor]
    if (token.kind == "word" and token.value.upper() in {
            "SELECT", "DISTINCT", "WHERE", "HAVING", "AND", "OR", "ON",
            "WHEN", "THEN", "ELSE", "NOT"}):
        return literal_start, end, literal_value
    return None


def _left_numeric_string_literal(tokens, aggregate_index: int,
                                top_level_commas: set[int]) -> bool:
    cursor = aggregate_index - 1
    while (cursor >= 0 and tokens[cursor].kind == "symbol"
           and tokens[cursor].value == "("):
        cursor -= 1
    if cursor < 0 or tokens[cursor].kind != "symbol":
        return False
    operator_start = cursor
    if (cursor > 0 and tokens[cursor - 1].kind == "symbol"
            and (tokens[cursor - 1].value, tokens[cursor].value) in {
                ("<", "="), (">", "="), ("<", ">"), ("!", "=")}):
        operator_start -= 1
    elif tokens[cursor].value not in {"=", "<", ">"}:
        return False

    literal_index = operator_start - 1
    while (literal_index >= 0 and tokens[literal_index].kind == "symbol"
           and tokens[literal_index].value == ")"):
        literal_index -= 1
    if (literal_index < 0 or tokens[literal_index].kind != "string"
            or _DECIMAL_LITERAL_PATTERN.fullmatch(tokens[literal_index].value) is None):
        return False
    anchor = literal_index - 1
    while (anchor >= 0 and tokens[anchor].kind == "symbol"
           and tokens[anchor].value == "("):
        anchor -= 1
    if anchor < 0 or anchor in top_level_commas:
        return True
    token = tokens[anchor]
    return (token.kind == "word" and token.value.upper() in {
        "SELECT", "DISTINCT", "WHERE", "HAVING", "AND", "OR", "ON",
        "WHEN", "THEN", "ELSE", "NOT"})


def _has_left_comparison_operator(tokens, aggregate_index: int) -> bool:
    cursor = aggregate_index - 1
    while (cursor >= 0 and tokens[cursor].kind == "symbol"
           and tokens[cursor].value == "("):
        cursor -= 1
    return (cursor >= 0 and tokens[cursor].kind == "symbol"
            and tokens[cursor].value in {"=", "<", ">"})


def _is_decimal_arithmetic_operator(tokens, index: int) -> bool:
    if index < 0 or index >= len(tokens) or tokens[index].kind != "symbol":
        return False
    value = tokens[index].value
    if value in _DECIMAL_ARITHMETIC_OPERATORS:
        return True
    return (value in {"<", ">"}
            and ((index > 0 and tokens[index - 1].value == value)
                 or (index + 1 < len(tokens)
                     and tokens[index + 1].value == value)))


def _rewrite_decimal_comparison_literals(statement: str) -> str:
    tokens = _tokens(statement)
    replacements: list[tuple[int, int, str]] = []
    scan_work = 0
    depth = 0
    top_level_commas = set()
    for index, token in enumerate(tokens):
        if token.kind != "symbol":
            continue
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth = max(0, depth - 1)
        elif token.value == "," and depth == 0:
            top_level_commas.add(index)

    non_function_words = {
        "SELECT", "DISTINCT", "WHERE", "HAVING", "AND", "OR", "ON",
        "WHEN", "THEN", "ELSE", "NOT", "AS", "FROM", "JOIN"}
    for index, token in enumerate(tokens):
        if (token.kind != "word"
                or token.value.upper() not in {"DORIS_DECIMAL_SUM", "DORIS_DECIMAL_AVG"}
                or index + 1 >= len(tokens) or tokens[index + 1].value != "("):
            continue
        depth = 0
        closing = None
        for candidate in range(index + 1, len(tokens)):
            if tokens[candidate].value == "(":
                depth += 1
            elif tokens[candidate].value == ")":
                depth -= 1
                if depth == 0:
                    closing = candidate
                    break
        if closing is None:
            continue
        next_index = closing + 1
        if (next_index + 1 < len(tokens)
                and tokens[next_index].kind == "word"
                and tokens[next_index].value.upper() == "COLLATE"):
            next_index += 2
        group_openings = 0
        left_operator = index - 1
        while (left_operator >= 0 and tokens[left_operator].kind == "symbol"
               and tokens[left_operator].value == "("):
            group_openings += 1
            left_operator -= 1
        if (left_operator >= 0
                and tokens[left_operator].kind in {"word", "identifier"}
                and left_operator + 1 < index
                and tokens[left_operator + 1].value == "("
                and tokens[left_operator].value.upper() not in non_function_words):
            raise DorisError(
                "DorisCompat v1 暂不支持 DECIMAL 聚合被函数包裹",
                code=1235, sqlstate="42000")
        closing_parentheses = 0
        while next_index < len(tokens) and tokens[next_index].value == ")":
            closing_parentheses += 1
            next_index += 1
        if closing_parentheses != group_openings:
            raise DorisError(
                "DorisCompat v1 暂不支持 DECIMAL 聚合被函数包裹",
                code=1235, sqlstate="42000")
        if (_is_decimal_arithmetic_operator(tokens, left_operator)
                or _is_decimal_arithmetic_operator(tokens, next_index)):
            raise DorisError(
                "DorisCompat v1 暂不支持 DECIMAL 聚合参与算术表达式",
                code=1235, sqlstate="42000")
        if (next_index < len(tokens) and tokens[next_index].kind == "word"
                and tokens[next_index].value.upper() in {"BETWEEN", "IN"}):
            raise DorisError("DECIMAL 聚合只支持与数字或字符串字面量比较",
                             code=1235, sqlstate="42000")
        if (next_index >= len(tokens)
                or tokens[next_index].value not in {"=", ">", "<", "!"}):
            literal = _left_numeric_literal(
                statement, tokens, index, top_level_commas)
            if literal is not None:
                start, end, value = literal
                replacements.append((start, end, "'" + value + "'"))
            elif _left_numeric_string_literal(tokens, index, top_level_commas):
                pass
            elif _has_left_comparison_operator(tokens, index):
                raise DorisError(
                    "DECIMAL 聚合只支持与数字或字符串字面量比较",
                    code=1235, sqlstate="42000")
            continue
        operator_end = next_index + 1
        if (operator_end < len(tokens)
                and (tokens[next_index].value, tokens[operator_end].value) in {
                    ("<", "="), (">", "="), ("<", ">"), ("!", "=")}):
            operator_end += 1
        elif tokens[next_index].value == "!":
            continue
        if operator_end >= len(tokens):
            raise DorisError(
                "DECIMAL 聚合只支持与数字或字符串字面量比较",
                code=1235, sqlstate="42000")
        start = tokens[operator_end].start
        scan_work += len(statement) - start
        if scan_work > MAX_DECIMAL_REWRITE_WORK_CHARS:
            raise DorisError(
                "DECIMAL 聚合比较重写超过 DorisCompat v1 的扫描上限",
                code=1235, sqlstate="42000")
        literal = _right_numeric_literal(statement, start)
        if literal is None:
            if _right_numeric_string_literal(tokens, operator_end):
                continue
            raise DorisError(
                "DECIMAL 聚合只支持与数字或字符串字面量比较",
                code=1235, sqlstate="42000")
        left, right, value = literal
        replacements.append((left, right, "'" + value + "'"))
    return _apply_replacements(statement, replacements)

def _expression_column_type(tokens, tables, aliases) -> str | None:
    if len(tokens) == 1 and tokens[0].kind in {"word", "identifier"}:
        return _column_type_unqualified(tables, tokens[0].value)
    if (len(tokens) == 3 and tokens[0].kind in {"word", "identifier"}
            and tokens[1].value == "."
            and tokens[2].kind in {"word", "identifier"}):
        record = aliases.get(tokens[0].value.casefold())
        if record:
            return _column_type(record, tokens[2].value)
    return None


_CONSERVATIVE_CTE_TYPE = "VARCHAR"  # Unknown computed CTE expressions stay wire-stable.


def _cte_projection_column_type(expression: str, aliases) -> tuple[bool, str | None]:
    tokens = _tokens(expression.strip())
    if len(tokens) == 1 and tokens[0].kind in {"word", "identifier"}:
        name = tokens[0].value.casefold()
        matches = [column for record in aliases.values()
                   if record.get("_cte")
                   for column in record["columns"]
                   if column["name"].casefold() == name]
        if len(matches) == 1:
            return True, matches[0]["type"] or _CONSERVATIVE_CTE_TYPE
    if (len(tokens) == 3 and tokens[0].kind in {"word", "identifier"}
            and tokens[1].value == "."
            and tokens[2].kind in {"word", "identifier"}):
        record = aliases.get(tokens[0].value.casefold())
        if record and record.get("_cte"):
            column = next((item for item in record["columns"]
                           if item["name"].casefold() == tokens[2].value.casefold()), None)
            if column is not None:
                return True, column["type"] or _CONSERVATIVE_CTE_TYPE
    return False, None


def _infer_projection_types(session: DorisSession, statement: str,
                            column_names: list[str], *,
                            cte_outputs: dict[str, list[tuple[str, str | None]]] | None = None,
                            cte_source_statement: str | None = None,
                            cte_scope: tuple[str, ...] = ()
                            ) -> list[str | None]:
    tokens = _tokens(statement)
    if not tokens:
        return [None] * len(column_names)
    if tokens[0].kind == "word" and tokens[0].value.upper() == "WITH":
        position = 1
        with_keyword = "WITH"
        if (position < len(tokens) and tokens[position].kind == "word"
                and tokens[position].value.upper() == "RECURSIVE"):
            with_keyword = "WITH RECURSIVE"
            position += 1
        definitions = []
        while position < len(tokens):
            definition_start = position
            name = tokens[position].value.casefold()
            name_sql = statement[tokens[position].start:tokens[position].end]
            position += 1
            output_names = None
            if tokens[position].value == "(":
                names_open = position
                while position < len(tokens) and tokens[position].value != ")":
                    position += 1
                output_names = [token.value for token in tokens[names_open + 1:position]
                                if token.kind in {"word", "identifier"}]
                position += 1
            position += 1  # AS
            opening = position
            depth = 0
            while position < len(tokens):
                if tokens[position].value == "(":
                    depth += 1
                elif tokens[position].value == ")":
                    depth -= 1
                    if depth == 0:
                        break
                position += 1
            closing = position
            body = statement[tokens[opening].end:tokens[closing].start]
            definition_sql = statement[
                tokens[definition_start].start:tokens[closing].end]
            definitions.append((name, name_sql, output_names, body,
                                definition_sql))
            position = closing + 1
            if position < len(tokens) and tokens[position].value == ",":
                position += 1
                continue
            break

        all_definitions = ", ".join(item[4] for item in definitions)
        with_clause = f"{with_keyword} {all_definitions}"
        outputs = dict(cte_outputs or {})
        columns_by_name = {}
        for name, name_sql, output_names, _, _ in definitions:
            schema_statement = (
                f"{with_clause} SELECT * FROM {name_sql} LIMIT 0")
            for outer_with in reversed(cte_scope):
                schema_statement = (
                    f"{outer_with} SELECT * FROM ({schema_statement}) LIMIT 0")
            schema_bindings = sum(
                token.kind == "symbol" and token.value == "?"
                for token in _tokens(schema_statement))
            rewritten = _rewrite_sqlite_statement(
                session, schema_statement, bound_parameters=True)
            try:
                cursor = session.conn.execute(
                    rewritten, (0,) * schema_bindings)
                body_columns = [str(column[0]) for column in cursor.description or ()]
                cursor.close()
            except sqlite3.Error as exc:
                raise DorisError(str(exc), code=1064, sqlstate="42000") from None
            columns = output_names or body_columns
            columns_by_name[name] = body_columns
            outputs[name] = [(column, None) for column in columns]

        inner_scope = (*cte_scope, with_clause)
        for _ in definitions:
            changed = False
            for name, _, output_names, body, _ in definitions:
                body_types = _infer_projection_types(
                    session, body, columns_by_name[name], cte_outputs=outputs,
                    cte_scope=inner_scope)
                output = list(zip(output_names or columns_by_name[name], body_types))
                if outputs[name] != output:
                    outputs[name] = output
                    changed = True
            if not changed:
                break

        outer = statement[tokens[position].start:]
        return _infer_projection_types(
            session, outer, column_names, cte_outputs=outputs,
            cte_source_statement=cte_source_statement or statement,
            cte_scope=inner_scope)
    if tokens[0].kind != "word" or tokens[0].value.upper() != "SELECT":
        return [None] * len(column_names)
    depth = 0
    branch_end_index = None
    for index, token in enumerate(tokens[1:], 1):
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth -= 1
        elif (depth == 0 and token.kind == "word"
              and token.value.upper() in {"UNION", "INTERSECT", "EXCEPT"}):
            branch_end_index = index
            break
    if branch_end_index is not None:
        statement = statement[:tokens[branch_end_index].start].rstrip()
        tokens = tokens[:branch_end_index]
    depth = 0
    from_token = None
    for token in tokens[1:]:
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth -= 1
        elif depth == 0 and token.kind == "word" and token.value.upper() == "FROM":
            from_token = token
            break
    projection_end = from_token.start if from_token else len(statement)
    projection = statement[tokens[0].end:projection_end].strip()
    projection = re.sub(r"(?is)^DISTINCT\s+", "", projection)
    expressions = _split_top_level(projection)
    if cte_outputs and cte_source_statement is None:
        tables, aliases = _referenced_tables(
            session, statement, cte_outputs=cte_outputs)
    else:
        tables, aliases = _referenced_tables(
            session, cte_source_statement or statement,
            cte_outputs=cte_outputs)
    if cte_outputs:
        outer_cte_records = []
        outer_relation_count = 0
        for _keyword, relation_index in _relation_positions(
                tokens, {"FROM", "JOIN"}, top_level_only=True):
            relation = tokens[relation_index]
            if relation.kind not in {"word", "identifier"}:
                continue
            outer_relation_count += 1
            output = cte_outputs.get(relation.value.casefold())
            if output is None:
                continue
            record = {"columns": [
                {"name": name, "type": type_name}
                for name, type_name in output],
                "_cte": True}
            tables.append(record)
            outer_cte_records.append(record)
            alias_index = relation_index + 1
            if (alias_index < len(tokens) and tokens[alias_index].kind == "word"
                    and tokens[alias_index].value.upper() == "AS"):
                alias_index += 1
            alias = relation.value
            if (alias_index < len(tokens)
                    and tokens[alias_index].kind in {"word", "identifier"}
                    and tokens[alias_index].value.upper() not in {
                        "ON", "WHERE", "JOIN", "LEFT", "RIGHT", "FULL",
                        "INNER", "CROSS", "GROUP", "ORDER", "HAVING", "QUALIFY",
                        "LIMIT"}):
                alias = tokens[alias_index].value
            aliases[alias.casefold()] = record
    inferred = []
    for expression in expressions:
        is_cte_column, cte_type = _cte_projection_column_type(expression, aliases)
        if is_cte_column:
            inferred.append(cte_type)
            continue
        if (expression.strip() == "*" and cte_outputs
                and outer_relation_count == 1 and len(outer_cte_records) == 1):
            wildcard_types = [column["type"]
                              for column in outer_cte_records[0]["columns"]]
        else:
            wildcard_types = _wildcard_types(expression.strip(), tables, aliases)
        if wildcard_types is not None:
            inferred.extend(wildcard_types)
        else:
            inferred.append(_infer_expression_type(expression.strip(), tables, aliases))
    return (inferred + [None] * len(column_names))[:len(column_names)]


def _wildcard_types(expression: str, tables, aliases) -> list[str | None] | None:
    tokens = _tokens(expression)
    if len(tokens) == 1 and tokens[0].value == "*":
        return [column["type"] for table in tables for column in table["columns"]]
    if (len(tokens) == 3 and tokens[0].kind in {"word", "identifier"}
            and tokens[1].value == "." and tokens[2].value == "*"):
        table = aliases.get(tokens[0].value.casefold())
        if table:
            return [column["type"] for column in table["columns"]]
    return None


def _infer_expression_type(expression: str, tables, aliases) -> str | None:
    tokens = _tokens(expression)
    depth = 0
    for index, token in enumerate(tokens):
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth -= 1
        elif (depth == 0 and token.kind == "word"
              and token.value.upper() == "AS" and index > 0):
            expression = expression[:token.start].strip()
            tokens = _tokens(expression)
            break
    if not tokens:
        return None
    if tokens[0].value == "@":
        mysql_async_variable, end = _mysql_async_server_variable_tokens(tokens, 0)
        if (end == len(tokens) or end + 1 == len(tokens)
                and tokens[end].kind in {"word", "identifier"}):
            return _MYSQL_ASYNC_SERVER_VARIABLES[mysql_async_variable][0]
        raise DorisError("DorisCompat v1 不支持此 MySQL 服务器变量语法",
                         code=1193, sqlstate="HY000")
    mysql_async_variable = _mysql_async_server_variable(tokens)
    if mysql_async_variable is not None:
        return _MYSQL_ASYNC_SERVER_VARIABLES[mysql_async_variable][0]
    head = tokens[0].value.upper() if tokens[0].kind == "word" else ""
    if head == "CAST":
        depth = 0
        for index, token in enumerate(tokens):
            if token.value == "(":
                depth += 1
            elif token.value == ")":
                depth -= 1
            elif (depth == 1 and token.kind == "word"
                  and token.value.upper() == "AS" and index + 1 < len(tokens)):
                type_start = tokens[index + 1].start
                type_depth = 0
                for candidate in tokens[index + 2:]:
                    if candidate.value == "(":
                        type_depth += 1
                    elif candidate.value == ")":
                        if type_depth == 0:
                            return expression[type_start:candidate.start].strip()
                        type_depth -= 1
                return None
    if head in {"ZEROBLOB", "RANDOMBLOB"}:
        return "BLOB"
    if head == "X" and len(tokens) == 2 and tokens[1].kind == "string":
        return "BLOB"
    if head in {"ROW_NUMBER", "DENSE_RANK"}:
        return "BIGINT"
    if head == "FIRST_VALUE":
        if len(tokens) > 1 and tokens[1].value == "(":
            arguments, _ = _parenthesized(expression, tokens[1].start)
            if arguments:
                parts = _split_top_level(arguments)
                if len(parts) == 1 and parts[0].strip():
                    return _infer_expression_type(parts[0].strip(), tables, aliases)
        return None
    if head == "GREATEST":
        if len(tokens) > 1 and tokens[1].value == "(":
            arguments, _ = _parenthesized(expression, tokens[1].start)
            if arguments:
                arg_types = [
                    _infer_expression_type(part.strip(), tables, aliases)
                    for part in _split_top_level(arguments)
                    if part.strip()]
                if arg_types and all(arg_types):
                    roots = [_type_root(item) for item in arg_types]
                    int_roots = {"TINYINT", "SMALLINT", "INT", "INTEGER",
                                 "BIGINT", "INT1", "INT2", "INT4", "INT8"}
                    float_roots = {"FLOAT", "DOUBLE", "REAL"}
                    str_roots = {"CHAR", "VARCHAR", "STRING", "TEXT"}
                    if all(root in _DECIMAL_TYPES for root in roots):
                        shapes = []
                        for item in arg_types:
                            match = re.fullmatch(
                                r"(?is)[A-Z0-9_]+\s*\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)",
                                item.strip())
                            if match is None:
                                shapes = []
                                break
                            precision = int(match.group(1))
                            scale = int(match.group(2) or "0")
                            shapes.append((precision, scale))
                        if shapes:
                            max_int = max(p - s for p, s in shapes)
                            max_scale = max(s for _p, s in shapes)
                            merged_p = max_int + max_scale
                            if merged_p <= 38:
                                return f"DECIMAL({merged_p}, {max_scale})"
                            return None
                        if len({item.strip().upper() for item in arg_types}) == 1:
                            return arg_types[0]
                        return None
                    if all(root in int_roots for root in roots):
                        if len(set(roots)) == 1:
                            return arg_types[0]
                        return "BIGINT" if {"BIGINT", "INT8"} & set(roots) else "INT"
                    if all(root in int_roots | float_roots for root in roots):
                        return "DOUBLE"
                    if all(root in str_roots for root in roots):
                        return "VARCHAR"
                    if len(set(roots)) == 1:
                        return arg_types[0]
        return None
    if head == "UNIX_TIMESTAMP":
        return "BIGINT"
    if head == "YEAR":
        return "INT"
    if head == "COUNT":
        return "BIGINT"
    if head in {"SUM", "MIN", "MAX", "AVG"} and len(tokens) > 2:
        opening = next((index for index, token in enumerate(tokens) if token.value == "("), None)
        if opening is not None:
            inner = expression[tokens[opening].end:tokens[-1].start]
            source_type = _expression_column_type(_tokens(inner), tables, aliases)
            if head == "AVG" and source_type and _type_root(source_type) in _DECIMAL_TYPES:
                return source_type
            return "DOUBLE" if head == "AVG" else source_type
    source_type = _expression_column_type(tokens, tables, aliases)
    if source_type:
        return source_type
    if len(tokens) == 1 and tokens[0].kind == "string":
        return "VARCHAR"
    integer_literal = re.fullmatch(r"[+-]?\d+", expression)
    if integer_literal:
        value = int(expression)
        if -(1 << 31) <= value < (1 << 31):
            return "INT"
        if -(1 << 63) <= value < (1 << 63):
            return "BIGINT"
        return "DOUBLE"
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", expression):
        return "DOUBLE"
    if head in {"NOW", "CURRENT_TIMESTAMP", "DORIS_CURRENT_TIMESTAMP",
                "DORIS_CAST_DATETIME", "DATE_TRUNC", "TIMESTAMPADD"}:
        return "DATETIME"
    if head == "DORIS_CAST_DATE":
        return "DATE"
    if head in {"LEFT", "RIGHT"}:
        if len(tokens) > 1 and tokens[1].value == "(":
            arguments, _ = _parenthesized(expression, tokens[1].start)
            if arguments:
                input_type = _infer_expression_type(
                    _split_top_level(arguments)[0].strip(), tables, aliases)
                if input_type and _type_root(input_type) in {
                        "BINARY", "VARBINARY", "BLOB", "TINYBLOB",
                        "MEDIUMBLOB", "LONGBLOB"}:
                    return "BLOB"
        return "VARCHAR"
    if head == "MURMUR_HASH3_64":
        return "BIGINT"
    if head == "BITMAP_AGG":
        return "BITMAP"
    if head == "BITMAP_CONTAINS":
        return "TINYINT"
    if head == "FROM_UNIXTIME":
        opening = next((index for index, token in enumerate(tokens)
                        if token.value == "("), None)
        if opening is not None:
            depth = 0
            for token in tokens[opening + 1:]:
                if token.value == "(":
                    depth += 1
                elif token.value == ")":
                    if depth == 0:
                        break
                    depth -= 1
                elif token.value == "," and depth == 0:
                    return "VARCHAR"
        return "DATETIME"
    if head == "TIMESTAMPDIFF":
        return "BIGINT"
    if head in {"DATABASE", "VERSION", "JSON_EXTRACT", "GET_JSON_STRING"}:
        return "VARCHAR"
    if head == "GET_JSON_INT":
        return "BIGINT"
    return None


def _rewrite_complex_access(session: DorisSession, statement: str) -> str:
    tables, aliases = _referenced_tables(session, statement)
    tokens = _tokens(statement)
    replacements: list[tuple[int, int, str]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.kind not in {"word", "identifier"}:
            index += 1
            continue
        reference = _complex_reference(tokens, index, tables, aliases)
        if reference is None:
            index += 1
            continue
        type_name, end_index, expression, field = reference
        type_root = _type_root(type_name)
        if field is not None:
            path = _json_key_path(field)
            replacements.append((token.start, tokens[end_index].end,
                                 f"json_extract({expression}, {_sql_string(path)})"))
            index = end_index + 1
            continue
        bracket = end_index + 1
        if bracket >= len(tokens) or tokens[bracket].value != "[":
            index = end_index + 1
            continue
        if bracket + 2 >= len(tokens) or tokens[bracket + 2].value != "]":
            raise DorisError("复杂类型下标语法错误", code=1064, sqlstate="42000")
        subscript = tokens[bracket + 1]
        if (type_root in {"ARRAY", "JSON"} and subscript.kind == "word"
                and subscript.value.isdigit()):
            if not re.fullmatch(r"[0-9]{1,9}", subscript.value):
                raise DorisError("复杂类型下标必须是 1 到 9 位 ASCII 数字",
                                 code=1235, sqlstate="42000")
            if type_root == "ARRAY":
                position = int(subscript.value)
                path = f"$[{position - 1}]" if position > 0 else "$[-1]"
            else:
                path = f"$[{subscript.value}]"
        elif type_root in {"MAP", "JSON"} and subscript.kind == "string":
            path = _json_key_path(subscript.value)
        elif type_root in {"ARRAY", "JSON"} and subscript.kind == "word":
            raise DorisError("复杂类型下标必须是数值或字符串映射键",
                             code=1235, sqlstate="42000")
        else:
            index = bracket + 3
            continue
        replacements.append((token.start, tokens[bracket + 2].end,
                             f"json_extract({expression}, {_sql_string(path)})"))
        index = bracket + 3
    return _apply_replacements(statement, replacements)


def _referenced_tables(session: DorisSession, statement: str, *,
                       cte_outputs: dict[str, list[tuple[str, str | None]]] | None = None):
    tokens = _tokens(statement)
    cte_references = _cte_relation_indexes(statement, tokens)
    relation_list = _relation_positions(tokens, {"FROM", "JOIN", "INTO"})
    if cte_outputs:
        cte_names = {name.casefold() for name in cte_outputs}
        cte_references.update(
            first_index for keyword, first_index in relation_list
            if (keyword in {"FROM", "JOIN"}
                and tokens[first_index].kind in {"word", "identifier"}
                and tokens[first_index].value.casefold() in cte_names
                and (first_index + 1 >= len(tokens) or tokens[first_index + 1].value != ".")))
    tables = []
    aliases = {}
    reserved = {"AS", "ON", "WHERE", "JOIN", "LEFT", "RIGHT", "FULL", "INNER",
                "CROSS", "GROUP", "ORDER", "HAVING", "QUALIFY", "LIMIT", "UNION", "SET",
                "VALUES", "DUPLICATE", "DISTRIBUTED", "PARTITION", "PROPERTIES"}
    for _keyword, first_index in relation_list:
        if first_index >= len(tokens) or tokens[first_index].value == "(":
            continue
        if first_index in cte_references:
            continue
        first = tokens[first_index]
        if first.value.casefold() == "_doris_memory_block":
            continue
        if first.kind not in {"word", "identifier"}:
            continue
        database = None
        table_name = first.value
        end_index = first_index
        record = None
        if (first_index + 4 < len(tokens) and tokens[first_index + 1].value == "."
                and tokens[first_index + 2].kind in {"word", "identifier"}
                and tokens[first_index + 3].value == "."
                and tokens[first_index + 4].kind in {"word", "identifier"}):
            record = session.external_table_record(first.value, tokens[first_index + 2].value,
                                                   tokens[first_index + 4].value)
            table_name = tokens[first_index + 4].value
            end_index = first_index + 4
            if record is None:
                raise DorisError(f"外部目录/schema/表不存在：{first.value}.{tokens[first_index + 2].value}.{table_name}", code=1146, sqlstate="42S02")
        else:
            if (first_index + 2 < len(tokens) and tokens[first_index + 1].value == "."
                    and tokens[first_index + 2].kind in {"word", "identifier"}):
                database = first.value
                table_name = tokens[first_index + 2].value
                end_index = first_index + 2
            database = _selected_database(session, database)
            record = session.table_record(database, table_name)
            if record is None:
                raise DorisError(f"表不存在：{database}.{table_name}", code=1146,
                                 sqlstate="42S02")
        tables.append(record)
        aliases[table_name.casefold()] = record
        alias_index = end_index + 1
        if alias_index < len(tokens) and tokens[alias_index].kind == "word":
            if tokens[alias_index].value.upper() == "AS":
                alias_index += 1
            if (alias_index < len(tokens) and tokens[alias_index].kind in {"word", "identifier"}
                    and tokens[alias_index].value.upper() not in reserved):
                aliases[tokens[alias_index].value.casefold()] = record
    return tables, aliases


def _complex_reference(tokens, index: int, tables, aliases):
    token = tokens[index]
    if (index + 4 < len(tokens) and tokens[index + 1].value == "."
            and tokens[index + 2].kind in {"word", "identifier"}
            and tokens[index + 3].value == "."
            and tokens[index + 4].kind in {"word", "identifier"}):
        record = aliases.get(token.value.casefold())
        type_name = _column_type(record, tokens[index + 2].value) if record else None
        if type_name and _type_root(type_name) == "STRUCT":
            expression = _quote(tokens[index].value) + "." + _quote(tokens[index + 2].value)
            return type_name, index + 4, expression, tokens[index + 4].value
    if (index + 2 < len(tokens) and tokens[index + 1].value == "."
            and tokens[index + 2].kind in {"word", "identifier"}):
        if token.value.casefold() in aliases:
            record = aliases[token.value.casefold()]
            type_name = _column_type(record, tokens[index + 2].value)
            if type_name and _type_root(type_name) in {"ARRAY", "MAP", "JSON"}:
                expression = _quote(token.value) + "." + _quote(tokens[index + 2].value)
                return type_name, index + 2, expression, None
        type_name = _column_type_unqualified(tables, token.value)
        if type_name and _type_root(type_name) == "STRUCT":
            return type_name, index + 2, _quote(token.value), tokens[index + 2].value
    type_name = _column_type_unqualified(tables, token.value)
    if type_name and _type_root(type_name) in {"ARRAY", "MAP", "JSON"}:
        return type_name, index, _quote(token.value), None
    return None


def _column_type(record, name: str) -> str | None:
    if record is None:
        return None
    column = next((column for column in record["columns"]
                   if column["name"].casefold() == name.casefold()), None)
    return column["type"] if column else None


def _column_type_unqualified(tables, name: str) -> str | None:
    types = {_column_type(record, name) for record in tables}
    types.discard(None)
    return next(iter(types)) if len(types) == 1 else None


def _type_root(type_name: str) -> str:
    match = re.match(r"[A-Za-z_][A-Za-z0-9_]*", type_name)
    return match.group(0).upper() if match else ""


def _sql_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _json_key_path(key: str) -> str:
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        return f"$.{key}"
    if "'" in key or "\\" in key:
        raise DorisError("Map/Struct 字段名暂不支持引号和反斜杠", code=1235,
                         sqlstate="42000")
    return f"$['{key}']"


def _rewrite_unique_key_insert(session: DorisSession, statement: str) -> str:
    tokens = _tokens(statement)
    if (len(tokens) < 2 or tokens[0].kind != "word"
            or tokens[0].value.upper() != "INSERT"
            or tokens[1].kind != "word" or tokens[1].value.upper() != "INTO"):
        return statement
    database, table_name, _ = _read_qualified_identifier(statement, tokens[1].end)
    database = _selected_database(session, database)
    if database.casefold() == INFORMATION_SCHEMA:
        raise DorisError("information_schema 是只读系统数据库", code=1044,
                         sqlstate="42000")
    record = session.table_record(database, table_name)
    if record is None:
        raise DorisError(f"表不存在：{database}.{table_name}", code=1146,
                         sqlstate="42S02")
    if record["key_model"] != "UNIQUE":
        return statement
    keys = ", ".join(_quote(name) for name in record["key_columns"])
    updates = ", ".join(
        f"{_quote(column['name'])} = excluded.{_quote(column['name'])}"
        for column in record["columns"])
    clause = f" ON CONFLICT ({keys}) DO UPDATE SET {updates}"
    with_index = None
    depth = 0
    for index, token in enumerate(tokens):
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth = max(0, depth - 1)
        elif (depth == 0 and token.kind == "word"
              and token.value.upper() == "WITH"):
            with_index = index
            break
    if with_index is not None:
        _cte_relation_indexes(statement, tokens)
        select_index = _main_select_after_with(tokens, with_index)
    else:
        select_index = next((index for index, token in enumerate(tokens[2:], 2)
                             if token.kind == "word" and token.value.upper() == "SELECT"),
                            None)
    if select_index is not None:
        depth = 0
        for token in tokens[:select_index]:
            if token.value == "(":
                depth += 1
            elif token.value == ")":
                depth = max(0, depth - 1)
        select_depth = depth
        final_select_index = select_index
        for index, token in enumerate(tokens[select_index + 1:], select_index + 1):
            if token.value == "(":
                depth += 1
            elif token.value == ")":
                depth = max(0, depth - 1)
            elif (depth == select_depth and token.kind == "word"
                  and token.value.upper() == "SELECT"):
                final_select_index = index

        depth = select_depth
        has_where = False
        where_position = None
        for token in tokens[final_select_index + 1:]:
            if token.value == "(":
                depth += 1
            elif token.value == ")":
                depth = max(0, depth - 1)
            elif depth == select_depth and token.kind == "word":
                keyword = token.value.upper()
                if keyword == "WHERE":
                    has_where = True
                    break
                if keyword in {"GROUP", "ORDER", "LIMIT"}:
                    where_position = token.start
                    break
        if not has_where:
            where_position = (tokens[-1].end if where_position is None
                              else where_position)
            where_clause = " WHERE 1 "
            statement = (statement[:where_position] + where_clause
                         + statement[where_position:])
            insertion = tokens[-1].end + len(where_clause)
            return statement[:insertion] + clause + statement[insertion:]
    insertion = tokens[-1].end
    return statement[:insertion] + clause + statement[insertion:]


def _rewrite_table_references(session: DorisSession, statement: str,
                              keywords: set[str]) -> str:
    tokens = _tokens(statement)
    cte_references = _cte_relation_indexes(statement, tokens)
    replacements: list[tuple[int, int, str]] = []
    for keyword, first_index in _relation_positions(tokens, keywords):
        if first_index >= len(tokens) or tokens[first_index].value == "(":
            continue
        if first_index in cte_references:
            continue
        first = tokens[first_index]
        if first.value.casefold() == "_doris_memory_block":
            continue
        if first.kind not in {"word", "identifier"}:
            continue
        database = None
        table_name = first.value
        table_index = first_index
        end = first.end
        external = False
        record = None
        if (first_index + 4 < len(tokens) and tokens[first_index + 1].value == "."
                and tokens[first_index + 2].kind in {"word", "identifier"}
                and tokens[first_index + 3].value == "."
                and tokens[first_index + 4].kind in {"word", "identifier"}):
            catalog_name, schema_name = first.value, tokens[first_index + 2].value
            table_name = tokens[first_index + 4].value
            table_index = first_index + 4
            end = tokens[table_index].end
            record = session.external_table_record(catalog_name, schema_name, table_name)
            external = True
            if record is None:
                raise DorisError(f"外部目录/schema/表不存在：{catalog_name}.{schema_name}.{table_name}", code=1146, sqlstate="42S02")
        else:
            if (first_index + 2 < len(tokens) and tokens[first_index + 1].value == "."
                    and tokens[first_index + 2].kind in {"word", "identifier"}):
                database = first.value
                table_name = tokens[first_index + 2].value
                table_index = first_index + 2
                end = tokens[table_index].end
            database = _selected_database(session, database)
            if database.casefold() == INFORMATION_SCHEMA and keyword == "INTO":
                raise DorisError("information_schema 是只读系统数据库", code=1044, sqlstate="42000")
            record = session.table_record(database, table_name)
            if record is None:
                raise DorisError(f"表不存在：{database}.{table_name}", code=1146, sqlstate="42S02")
        if external and keyword not in {"FROM", "JOIN"}:
            raise DorisError("只读快照外部表不支持写入或 DDL", code=1044, sqlstate="HY000")
        physical = _quote(record["physical"])
        if keyword in {"FROM", "JOIN"}:
            alias_index = table_index + 1
            alias_present = False
            if alias_index < len(tokens):
                alias = tokens[alias_index]
                alias_present = (
                    alias.kind == "word" and alias.value.upper() == "AS"
                    or alias.kind in {"word", "identifier"}
                    and alias.value.upper() not in _FROM_CLAUSE_STOPS)
            if not alias_present:
                physical += " AS " + _quote(table_name)
            elif (first_keyword(statement) == "DELETE"
                  and first_index == 2
                  and not (alias.kind == "word" and alias.value.upper() == "AS")):
                replacements.append((alias.start, alias.start, "AS "))
        replacements.append((first.start, end, physical))
    return _apply_replacements(statement, replacements)


def _rewrite_database_qualified_columns(session: DorisSession,
                                        statement: str) -> str:
    tokens = _tokens(statement)
    relation_list = _relation_positions(tokens, {"FROM", "JOIN"})
    relation_indexes = {first_index for _, first_index in relation_list}
    qualified = [index for index, token in enumerate(tokens)
                 if token.kind in {"word", "identifier"}
                 and index + 4 < len(tokens)
                 and index not in relation_indexes
                 and tokens[index + 1].value == "."
                 and tokens[index + 2].kind in {"word", "identifier"}
                 and tokens[index + 3].value == "."
                 and tokens[index + 4].kind in {"word", "identifier"}]
    if not qualified:
        return statement
    tables, aliases = _referenced_tables(session, statement)
    reserved = {"AS", "ON", "WHERE", "JOIN", "LEFT", "RIGHT", "FULL",
                "INNER", "CROSS", "GROUP", "ORDER", "HAVING", "QUALIFY", "LIMIT",
                "UNION", "INTERSECT", "EXCEPT", "SET", "VALUES", "DUPLICATE",
                "DISTRIBUTED", "PARTITION", "PROPERTIES", "USING"}
    cte_references = _cte_relation_indexes(statement, tokens)
    relations: dict[tuple[str, str], str | None] = {}
    external_relations: dict[tuple[str, str, str], str | None] = {}
    for _keyword, first_index in relation_list:
        if first_index >= len(tokens) or tokens[first_index].value == "(":
            continue
        if first_index in cte_references:
            continue
        first = tokens[first_index]
        if first.value.casefold() == "_doris_memory_block":
            continue
        if first.kind not in {"word", "identifier"}:
            continue
        if (first_index + 4 < len(tokens) and tokens[first_index + 1].value == "."
                and tokens[first_index + 2].kind in {"word", "identifier"}
                and tokens[first_index + 3].value == "."
                and tokens[first_index + 4].kind in {"word", "identifier"}):
            catalog_name = first.value
            schema_name = tokens[first_index + 2].value
            table_name = tokens[first_index + 4].value
            table_index = first_index + 4
            alias_index = table_index + 1
            if (alias_index < len(tokens) and tokens[alias_index].kind == "word"
                    and tokens[alias_index].value.upper() == "AS"):
                alias_index += 1
            alias = table_name
            if (alias_index < len(tokens)
                    and tokens[alias_index].kind in {"word", "identifier"}
                    and tokens[alias_index].value.upper() not in reserved):
                alias = tokens[alias_index].value
            ext_key = (catalog_name.casefold(), schema_name.casefold(),
                       table_name.casefold())
            if ext_key in external_relations and external_relations[ext_key] != alias:
                external_relations[ext_key] = None
            else:
                external_relations[ext_key] = alias
            continue
        database = session.database
        table_name = first.value
        table_index = first_index
        if (first_index + 2 < len(tokens) and tokens[first_index + 1].value == "."
                and tokens[first_index + 2].kind in {"word", "identifier"}):
            database = first.value
            table_name = tokens[first_index + 2].value
            table_index = first_index + 2
        if not database:
            raise DorisError("未选择数据库", code=1046, sqlstate="3D000")
        alias_index = table_index + 1
        if (alias_index < len(tokens) and tokens[alias_index].kind == "word"
                and tokens[alias_index].value.upper() == "AS"):
            alias_index += 1
        alias = table_name
        if (alias_index < len(tokens)
                and tokens[alias_index].kind in {"word", "identifier"}
                and tokens[alias_index].value.upper() not in reserved):
            alias = tokens[alias_index].value
        key = (database.casefold(), table_name.casefold())
        if key in relations and relations[key] != alias:
            relations[key] = None
        else:
            relations[key] = alias

    replacements: list[tuple[int, int, str]] = []
    consumed: set[int] = set()
    for index in qualified:
        if index in consumed:
            continue
        if (index + 6 < len(tokens) and tokens[index + 5].value == "."
                and tokens[index + 6].kind in {"word", "identifier"}):
            if (index + 8 < len(tokens) and tokens[index + 7].value == "."
                    and tokens[index + 8].kind in {"word", "identifier"}):
                raise DorisError(
                    "仅支持 FROM 数据库表的三段列限定名或外部表的四段列限定名",
                    code=1235, sqlstate="42000")
            ext_key = (tokens[index].value.casefold(),
                       tokens[index + 2].value.casefold(),
                       tokens[index + 4].value.casefold())
            if ext_key in external_relations:
                alias = external_relations[ext_key]
                if alias is None:
                    raise DorisError("catalog.schema.table 列限定名存在歧义",
                                     code=1052, sqlstate="23000")
                replacements.append((tokens[index].start, tokens[index + 4].end,
                                     _quote(alias)))
                consumed.add(index + 2)
                continue
            local_key = (tokens[index].value.casefold(),
                         tokens[index + 2].value.casefold())
            local_alias = relations.get(local_key)
            local_record = aliases.get(local_alias.casefold()) if local_alias else None
            local_type = (_column_type(local_record, tokens[index + 4].value)
                          if local_record is not None else None)
            if not (local_type and _type_root(local_type) == "STRUCT"):
                raise DorisError("仅支持 FROM 外部表的四段列限定名",
                                 code=1235, sqlstate="42000")
        complex_ref = _complex_reference(tokens, index, tables, aliases)
        if (complex_ref and _type_root(complex_ref[0]) == "STRUCT"
                and complex_ref[1] == index + 4):
            continue
        key = (tokens[index].value.casefold(), tokens[index + 2].value.casefold())
        if key not in relations:
            raise DorisError("仅支持 FROM 数据库表的三段列限定名",
                             code=1235, sqlstate="42000")
        alias = relations[key]
        if alias is None:
            raise DorisError("database.table 列限定名存在歧义", code=1052,
                             sqlstate="23000")
        replacements.append((tokens[index].start, tokens[index + 2].end,
                             _quote(alias)))
    return _apply_replacements(statement, replacements)


def _selected_database(session: DorisSession, database: str | None) -> str:
    selected = database or session.database
    if not selected:
        raise DorisError("未选择数据库", code=1046, sqlstate="3D000")
    return selected


def _read_qualified_identifier(text: str, position: int) -> tuple[str | None, str, int]:
    first, position = _read_identifier(text, position)
    position = _skip_space(text, position)
    if position < len(text) and text[position] == ".":
        second, position = _read_identifier(text, position + 1)
        position = _skip_space(text, position)
        if position < len(text) and text[position] == ".":
            raise DorisError("仅支持 database.table 限定名", code=1235,
                             sqlstate="42000")
        return first, second, position
    return None, first, position


def _read_identifier(text: str, position: int) -> tuple[str, int]:
    position = _skip_space(text, position)
    if position >= len(text):
        raise DorisError("缺少标识符", code=1064, sqlstate="42000")
    quote = text[position]
    if quote in "`\"":
        value, end = _quoted(text, position, string_literal=False)
    else:
        match = re.match(r"[\w$]+", text[position:], re.UNICODE)
        if not match:
            raise DorisError("标识符语法错误", code=1064, sqlstate="42000")
        value, end = match.group(0), position + match.end()
    if len(value.encode("utf-8")) > MAX_IDENTIFIER_BYTES:
        raise DorisError("标识符超过 DorisCompat v1 的 256 字节限制",
                         code=1059, sqlstate="42000")
    return value, end


def _parenthesized(text: str, opening: int) -> tuple[str, int]:
    if opening >= len(text) or text[opening] != "(":
        raise DorisError("缺少左括号", code=1064, sqlstate="42000")
    depth = 0
    quote = ""
    index = opening
    while index < len(text):
        char = text[index]
        if quote:
            if quote == "'" and char == "\\":
                index += 2
                continue
            if char == quote:
                if index + 1 < len(text) and text[index + 1] == quote:
                    index += 2
                    continue
                quote = ""
        elif char in "'\"`":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return text[opening + 1:index], index + 1
        index += 1
    raise DorisError("括号不匹配", code=1064, sqlstate="42000")


def _sqlite_string_literal(value: str) -> str:
    if "\x00" in value or "\\" in value:
        return f"(CAST(X'{value.encode('utf-8').hex()}' AS TEXT))"
    return "'" + value.replace("'", "''") + "'"


_MYSQL_STRING_ESCAPES = {
    "0": "\0",
    "b": "\b",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "Z": "\x1a",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "%": "%",
    "_": "_",
}


def _quoted(text: str, opening: int, *, string_literal: bool) -> tuple[str, int]:
    quote = text[opening]
    start = index = opening + 1
    decoded = None
    while index < len(text):
        char = text[index]
        if char == quote:
            if index + 1 < len(text) and text[index + 1] == quote:
                if decoded is None:
                    decoded = io.StringIO()
                decoded.write(text[start:index])
                decoded.write(quote)
                index += 2
                start = index
                continue
            if decoded is None:
                return text[start:index], index + 1
            decoded.write(text[start:index])
            return decoded.getvalue(), index + 1
        if string_literal and char == "\\" and index + 1 < len(text):
            if decoded is None:
                decoded = io.StringIO()
            decoded.write(text[start:index])
            escaped = text[index + 1]
            decoded.write(_MYSQL_STRING_ESCAPES.get(escaped, escaped))
            index += 2
            start = index
            continue
        index += 1
    raise DorisError("引号不匹配", code=1064, sqlstate="42000")

def _split_top_level_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    start = 0
    parens = 0
    angles = 0
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if quote == "'" and char == chr(92):
                index += 2
                continue
            if char == quote:
                if index + 1 < len(text) and text[index + 1] == quote:
                    index += 2
                    continue
                quote = ""
        elif char in "'\"`":
            quote = char
        elif char == "(":
            parens += 1
        elif char == ")":
            parens -= 1
        elif char == "<":
            angles += 1
        elif char == ">" and angles:
            angles -= 1
        elif char == "," and parens == 0 and angles == 0:
            spans.append((start, index))
            start = index + 1
        index += 1
    spans.append((start, len(text)))
    return spans


def _split_top_level(text: str) -> list[str]:
    pieces: list[str] = []
    start = 0
    parens = 0
    angles = 0
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if quote == "'" and char == "\\":
                index += 2
                continue
            if char == quote:
                if index + 1 < len(text) and text[index + 1] == quote:
                    index += 2
                    continue
                quote = ""
        elif char in "'\"`":
            quote = char
        elif char == "(":
            parens += 1
        elif char == ")":
            parens -= 1
        elif char == "<":
            angles += 1
        elif char == ">" and angles:
            angles -= 1
        elif char == "," and parens == 0 and angles == 0:
            pieces.append(text[start:index])
            start = index + 1
        index += 1
    pieces.append(text[start:])
    return pieces


def _skip_space(text: str, position: int) -> int:
    while position < len(text) and text[position].isspace():
        position += 1
    return position


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _tokens(text: str) -> list[_Token]:
    max_tokens, max_nesting = _ACTIVE_SQL_LIMITS.get()
    tokens: list[_Token] = []
    index = 0
    depth = 0
    while index < len(text):
        char = text[index]
        if char.isspace():
            index += 1
            continue
        if _is_dash_comment(text, index) or char == "#":
            end = _line_comment_end(text, index)
            index = len(text) if end >= len(text) else end + 1
            continue
        if text.startswith("/*", index):
            if _is_mysql_version_comment(text, index):
                raise DorisError("DorisCompat v1 不支持 MySQL 版本注释", code=1235,
                                 sqlstate="42000")
            end = text.find("*/", index + 2)
            if end < 0:
                raise DorisError("块注释未闭合", code=1064, sqlstate="42000")
            index = end + 2
            continue
        if len(tokens) >= max_tokens:
            raise DorisError(
                f"SQL 词法单元数不能超过 {max_tokens}",
                code=1235, sqlstate="42000")
        if char in "'\"`":
            start = index
            value, index = _quoted(text, index, string_literal=char == "'")
            kind = "string" if char == "'" else "identifier"
            tokens.append(_Token(kind, value, start, index))
            continue
        uuid_match = re.match(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}(?![A-Za-z0-9_$])", text[index:])
        if uuid_match:
            start = index
            index += len(uuid_match.group(0))
            tokens.append(_Token("word", text[start:index], start, index))
            continue
        if char.isalnum() or char in "_$":
            start = index
            index += 1
            while index < len(text) and (text[index].isalnum() or text[index] in "_$"):
                index += 1
            tokens.append(_Token("word", text[start:index], start, index))
            continue
        if char == "(":
            depth += 1
            if depth > max_nesting:
                raise DorisError(
                    f"SQL 嵌套层数不能超过 {max_nesting}",
                    code=1235, sqlstate="42000")
        elif char == ")":
            depth = max(0, depth - 1)
        tokens.append(_Token("symbol", char, index, index + 1))
        index += 1
    return tokens
