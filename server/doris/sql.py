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
from decimal import (Decimal, InvalidOperation, ROUND_HALF_UP,
                     localcontext)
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
# D-b5 P1-A：用户语句的上限（词法单元 4096 / 嵌套 32）只在入口对用户
# 原文强制一次；改写器对自己产物的内部分词（DORIS_INT_ADD((x), (y)) 等
# 包裹会加深深度、增加单元数）不套用用户上限——否则改写产物被自己的
# 上限拒绝（g14 回归：300 运算符 WHERE 链报“词法单元数不能超过 4096”）。
_LEX_ENFORCE_USER_LIMITS: ContextVar[bool] = ContextVar(
    "_LEX_ENFORCE_USER_LIMITS", default=True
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


_RESERVED_PHYSICAL_PREFIX = "_doris_t_"


def _reject_reserved_physical_identifiers(session: DorisSession, tokens) -> None:
    """D-b5 A（终验补漏，经理实测 SELECT 物理名仍可访问）：`_doris_t_`
    前缀是改写链内部的物理表名保留前缀——用户语句（COM_QUERY、PREPARE
    元数据/校验）里出现的这类标识符（表/列/库名，带库限定与否）一律按
    表不存在拒绝，防止 Catalog 的 physical 反查成为用户可见的访问/销毁
    通道（真实 Doris：Table [_doris_t_…] does not exist）。改写器自己
    生成的物理名（改写产物/EXECUTE 期重改写/类型推断重入）不经这些
    用户入口，内部反查（session.table_record → Catalog.physical_table）
    不受影响。"""
    for index, token in enumerate(tokens):
        if token.kind not in {"word", "identifier"} \
                or not token.value.startswith(_RESERVED_PHYSICAL_PREFIX):
            continue
        if index >= 2 and tokens[index - 1].value == "." \
                and tokens[index - 2].kind in {"word", "identifier"} \
                and tokens[index - 2].value.upper() != "INFORMATION_SCHEMA":
            qualified = f"{tokens[index - 2].value}.{token.value}"
        else:
            database = _selected_database(session, None)
            qualified = f"{database}.{token.value}"
        raise DorisError(f"表不存在：{qualified}", code=1146, sqlstate="42S02")


def execute(session: DorisSession, statement: str, *,
            max_rows: int | None = None,
            max_bytes: int | None = None,
            parameters: Sequence | None = None) -> Result:
    text = normalize_statement(statement)
    if not text:
        raise DorisError("空 SQL 语句", code=1064, sqlstate="42000")
    tokens = _tokens(text)
    _reject_reserved_physical_identifiers(session, tokens)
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
    _reject_reserved_physical_identifiers(session, _tokens(statement))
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


def _cast_column_kind(root: str) -> str | None:
    base = _type_root(root)
    if base in {"DATE", "DATEV2"}:
        return "date"
    if base in {"DATETIME", "DATETIMEV2", "TIMESTAMP", "TIMESTAMPV2"}:
        return "datetime"
    return _comparison_type_category(root)


def _cast_target_kind(type_name: str, type_args):
    """解析 CAST 目标类型，返回 (类别, 附加参数) 或 None（未知不改写）。"""
    base = type_name.upper()
    if base in {"TINYINT", "INT1"}:
        return ("int", -(2 ** 7), 2 ** 7 - 1)
    if base in {"SMALLINT", "INT2"}:
        return ("int", -(2 ** 15), 2 ** 15 - 1)
    if base in {"INT", "INTEGER", "INT4"}:
        return ("int", -(2 ** 31), 2 ** 31 - 1)
    if base in {"BIGINT", "INT8"}:
        return ("int", -(2 ** 63), 2 ** 63 - 1)
    if base == "LARGEINT":
        return ("largeint",)
    if base in {"FLOAT", "REAL"}:
        return ("float",)
    if base == "DOUBLE":
        return ("double",)
    if base in {"DECIMAL", "DECIMALV2", "DECIMALV3", "NUMERIC"} \
            and isinstance(type_args, tuple):
        return ("decimal", type_args)
    if base in {"BOOL", "BOOLEAN"}:
        return ("bool",)
    if base in {"DATE", "DATEV2"}:
        return ("date",)
    if base in {"DATETIME", "DATETIMEV2", "TIMESTAMP", "TIMESTAMPV2"}:
        return ("datetime", type_args if isinstance(type_args, int) else 0)
    if base in {"CHAR", "VARCHAR", "STRING", "TEXT"}:
        return ("char", type_args if isinstance(type_args, int) else None)
    return None


def _cast_column_family(root: str) -> str | None:
    base = _type_root(root)
    if base in {"DATE", "DATEV2"}:
        return "date"
    if base in {"DATETIME", "DATETIMEV2", "TIMESTAMP", "TIMESTAMPV2"}:
        return "datetime"
    return None


def _cast_column_scale(root: str) -> int:
    match = re.search(r"\(\s*(\d+)\s*\)", root)
    return int(match.group(1)) if match else 0


def _inner_datetime_shape(inner_rewritten: str, inner: str):
    """识别内层表达式是否为日期时间值（D-a2 R4）。

    返回 (kind, scale)：嵌套 CAST 的改写产物 DORIS_TO_DATETIME(x, p) /
    DORIS_TO_DATE(x) / DORIS_INT_TO_*，以及零参会话时间函数 NOW() 与
    DORIS_CURRENT_TIMESTAMP()（NOW/CURRENT_TIMESTAMP/LOCALTIMESTAMP 等
    改写产物，实测 AS STRING 输出 'YYYY-MM-DD HH:MM:SS'）。
    其余（未改写或非日期表达式）返回 None。"""
    if inner_rewritten != inner:
        match = re.match(r"^DORIS_TO_DATETIME\(.*,\s*(\d+)\)$", inner_rewritten)
        if match:
            return ("datetime", int(match.group(1)))
        for prefix, kind in (("DORIS_TO_DATE(", "date"),
                             ("DORIS_INT_TO_DATE(", "date"),
                             ("DORIS_DATE_OF_TEXT(", "date"),
                             ("DORIS_INT_TO_DATETIME(", "datetime")):
            if inner_rewritten.startswith(prefix) \
                    and inner_rewritten.endswith(")"):
                return (kind, 0)
        return None
    stripped = inner_rewritten.strip()
    if re.match(r"(?i)^NOW\(\)$", stripped) \
            or stripped.upper() == "DORIS_CURRENT_TIMESTAMP()":
        return ("datetime", 0)
    if stripped.upper() == "DORIS_CURRENT_DATE()":
        return ("date", 0)
    return None


_DEC_LITERAL_EXPR_TOKEN = re.compile(
    r"\s*(?:(\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|([()+\-*/]))")


def _a2_decimal_literal_scale(text: str) -> int | None:
    """DECIMAL 字面量的 scale（小数位位数；D-b5 C）：'1e0' -> 0、
    '1e-7' -> 7、'1e30' -> 0、'2.0' -> 1、'100.00' -> 2。非字面量
    返回 None。"""
    try:
        exponent = Decimal(text).as_tuple().exponent
    except Exception:
        return None
    if isinstance(exponent, int) and exponent < 0:
        return -exponent
    return 0


def _decimal_literal_expression_text(text: str) -> str | None:
    """DECIMAL 字面量算术表达式的精确求值文本（P1-4 / HEAD 行为）。

    仅接受数字字面量 + ( ) + - * 与一元正负号；按 Doris DECIMAL 规则
    求值：+ - 结果 scale = max(s1, s2)、* 为 s1+s2（HALF_UP）。
    `/` 不折叠（D-b4 回归 d_a3 x3_div_ctrl 实测：整数 7 / 2 真实按
    DOUBLE 3.5、文本 '3.5'，非 DECIMAL scale 文本）；整数超出 38 位
    精度或含非字面量成分返回 None（保持既有路径）。'-0.0' 规范化为
    '0.0'（DECIMAL 无负零，实测）。"""
    tokens = []
    cursor = 0
    while cursor < len(text):
        matched = _DEC_LITERAL_EXPR_TOKEN.match(text, cursor)
        if matched is None:
            if text[cursor:].strip() == "":
                break
            return None
        cursor = matched.end()
        if matched.group(1) is not None:
            tokens.append(("num", matched.group(0).strip()))
        else:
            if matched.group(2) == "/":
                return None
            tokens.append(("sym", matched.group(2)))
    if not tokens:
        return None

    def parse_atom(pos):
        # 一元 +/- 与括号/字面量；返回 (Decimal, scale, next_pos)
        sign = Decimal(1)
        while pos < len(tokens) and tokens[pos] == ("sym", "+"):
            pos += 1
        negative = False
        while pos < len(tokens) and tokens[pos] == ("sym", "-"):
            negative = not negative
            pos += 1
        if pos >= len(tokens):
            return None
        kind, value = tokens[pos]
        if kind == "num":
            number = Decimal(value)
            if negative:
                number = -number
            exponent = number.as_tuple().exponent
            scale = -exponent if isinstance(exponent, int) and exponent < 0 \
                else 0
            return number, scale, pos + 1
        if value == "(":
            parsed = parse_sum(pos + 1)
            if parsed is None:
                return None
            close_pos = parsed[2]
            if close_pos >= len(tokens) or tokens[close_pos] != ("sym", ")"):
                return None
            return parsed[0], parsed[1], close_pos + 1
        return None

    def parse_product(pos):
        left = parse_atom(pos)
        if left is None:
            return None
        value, scale, pos = left
        while pos < len(tokens) and tokens[pos][0] == "sym" \
                and tokens[pos][1] in {"*", "/"}:
            op = tokens[pos][1]
            right = parse_atom(pos + 1)
            if right is None:
                return None
            rvalue, rscale, pos = right
            if op == "*":
                with localcontext() as ctx:
                    ctx.prec = 80
                    value = value * rvalue
                scale += rscale
            else:
                if rvalue == 0:
                    return None
                result_scale = scale + rscale + 4
                with localcontext() as ctx:
                    ctx.prec = 80
                    value = value / rvalue
                    try:
                        value = value.quantize(
                            Decimal(1).scaleb(-result_scale),
                            rounding=ROUND_HALF_UP)
                    except InvalidOperation:
                        return None
                scale = result_scale
        return value, scale, pos

    def parse_sum(pos):
        left = parse_product(pos)
        if left is None:
            return None
        value, scale, pos = left
        while pos < len(tokens) and tokens[pos][0] == "sym" \
                and tokens[pos][1] in {"+", "-"}:
            op = tokens[pos][1]
            right = parse_product(pos + 1)
            if right is None:
                return None
            rvalue, rscale, pos = right
            result_scale = max(scale, rscale)
            with localcontext() as ctx:
                ctx.prec = 80
                value = value + rvalue if op == "+" else value - rvalue
                try:
                    value = value.quantize(
                        Decimal(1).scaleb(-result_scale),
                        rounding=ROUND_HALF_UP)
                except InvalidOperation:
                    return None
            scale = result_scale
        return value, scale, pos

    parsed = parse_sum(0)
    if parsed is None or parsed[2] != len(tokens):
        return None
    value, scale, _pos = parsed
    if not value.is_finite() or value.copy_abs().adjusted() >= 38:
        return None
    if value == 0:
        value = abs(value)
    with localcontext() as ctx:
        ctx.prec = 80
        try:
            value = value.quantize(Decimal(1).scaleb(-scale),
                                   rounding=ROUND_HALF_UP)
        except InvalidOperation:
            return None
    return str(value)


def _rewrite_cast_coercions(session: DorisSession, statement: str, *,
                            parameters: Sequence | None = None,
                            context=None,
                            tables_aliases: tuple[list, dict] | None = None,
                            param_offset: int = 0) -> str:
    """把 `CAST(操作数 AS 目标类型)` 按实测 Doris 4.1.5 转换语义改写为
    确定性函数调用。操作数须为裸列/字面量/`?`（表达式不改写，嵌套
    CAST 递归处理）；操作数类型未知时不改写。嵌套递归时透传外层已解析
    的 tables/aliases（P1-1：内层裸列需要 FROM 的列类型上下文）与内层
    首个 `?` 在全语句中的参数偏移（P2：参数按全语句序号绑定）。"""
    tokens = _tokens(statement)
    if not any(token.kind == "word" and token.value.upper() == "CAST"
               for token in tokens):
        return statement
    if tables_aliases is not None:
        tables, aliases = tables_aliases
    else:
        tables, aliases = _referenced_tables(session, statement)
    if context is not None:
        _context_kind, alias, record = context
        tables.append(record)
        if alias:
            aliases[alias.casefold()] = record
    parameter_values = tuple(parameters) if parameters is not None else None
    param_prefix = [param_offset] * (len(tokens) + 1)
    for index, token in enumerate(tokens):
        param_prefix[index + 1] = param_prefix[index] + (
            1 if token.kind == "symbol" and token.value == "?" else 0)
    depths = _comparison_paren_depths(tokens)
    projection_items = _projection_item_spans(tokens, depths)
    replacements: list[tuple[int, int, str]] = []
    rewrite_token_spans: list[tuple[int, int]] = []
    index = 0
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
        type_name = (type_token.value.upper()
                     if type_token.kind == "word" else "")
        type_end = as_index + 2
        type_args = None
        if type_end < len(tokens) and tokens[type_end].value == "(":
            if (type_end + 4 < len(tokens)
                    and tokens[type_end + 1].kind == "word"
                    and tokens[type_end + 1].value.isascii()
                    and tokens[type_end + 1].value.isdigit()
                    and tokens[type_end + 2].value == ","
                    and tokens[type_end + 3].kind == "word"
                    and tokens[type_end + 3].value.isascii()
                    and tokens[type_end + 3].value.isdigit()
                    and tokens[type_end + 4].value == ")"):
                type_args = (int(tokens[type_end + 1].value),
                             int(tokens[type_end + 3].value))
                type_end += 5
            elif (type_end + 2 < len(tokens)
                  and tokens[type_end + 1].kind == "word"
                  and tokens[type_end + 1].value.isascii()
                  and tokens[type_end + 1].value.isdigit()
                  and tokens[type_end + 2].value == ")"):
                type_args = int(tokens[type_end + 1].value)
                type_end += 3
        if type_end != closing or not type_name:
            index += 1
            continue
        target = _cast_target_kind(type_name, type_args)
        inner = statement[tokens[index + 1].end:tokens[as_index].start].strip()
        replacement = None
        located = _comparison_right_operand(
            tokens, index + 2, statement, tables, aliases, session,
            parameter_values, param_prefix)
        operand = None
        if located is not None:
            operand, operand_next = located
            if operand_next != as_index:
                operand = None  # 操作数后还有其它 token：视为表达式
        if target is not None and operand is not None:
            replacement = _cast_pair_rewrite(
                session, statement, operand, target, inner)
        if replacement is None:
            inner_rewritten = _rewrite_cast_coercions(
                session, inner, parameters=parameter_values, context=None,
                tables_aliases=(tables, aliases),
                param_offset=param_prefix[index + 2])
            type_text = statement[type_token.start:type_token.end]
            # D-a2 R4：内层是日期时间值（嵌套 CAST 改写产物或
            # DORIS_CURRENT_TIMESTAMP() 等零参函数）时，外层按目标类型
            # 包装——STRING/TEXT 按内层标度格式化，CHAR(n)/VARCHAR(n)
            # 再按 n 个字符截断；DATE/DATETIME 目标照旧换算。
            # （外层保留 SQLite 原生 CAST 会按数值截断：
            # '2026-06-17 ...' -> '2026'。）
            shape = _inner_datetime_shape(inner_rewritten, inner)
            if target is not None:
                inner_kind = target[0]
                if inner_kind == "date":
                    # D-a3 X1：任意表达式内层按运行时分派（文本取字面量
                    # 日期、8 位紧凑整数、其余 NULL），不再要求内层是
                    # 已改写的日期形态。
                    replacement = f"DORIS_TO_DATE_V({inner_rewritten})"
                elif inner_kind == "datetime":
                    replacement = (f"DORIS_TO_DATETIME({inner_rewritten}, "
                                   f"{target[1]})")
                elif inner_kind == "char":
                    # D-a3 X2/X3：任意表达式值先按 Doris 规则转文本，
                    # 带长度再按 n 个字符截断（CHAR(0) -> 空串，D-b J）。
                    # P1-4：DECIMAL 字面量表达式（1.0、-0.0、0.1+0.2、
                    # 1e0 等）按精确十进制文本渲染（HEAD 行为，实测
                    # CAST(1.0 AS VARCHAR(20)) -> '1.0'、
                    # CAST(0.1+0.2 AS CHAR) -> '0.3'、
                    # CAST(-0.0 AS VARCHAR(20)) -> '0.0'）。
                    exact = _decimal_literal_expression_text(inner)
                    if exact is not None:
                        text = _sql_string(exact)
                        if target[1] is not None:
                            text = f"substr({text}, 1, {target[1]})"
                        replacement = text
                    else:
                        text = f"DORIS_TO_CHAR_ANY({inner_rewritten})"
                        if target[1] is not None:
                            text = f"substr({text}, 1, {target[1]})"
                        replacement = text
                elif inner_kind == "int" and shape is None \
                        and target[1] <= -(2 ** 31):
                    # D-b4 g12：表达式操作数走 Doris 转换语义（inf/nan
                    # NULL，不按 SQLite CAST 饱和：CAST(1e308 * 10 AS
                    # INT/BIGINT) -> NULL）；仅 INT/BIGINT 目标（DATE 的
                    # TINYINT/SMALLINT/DECIMAL/BOOLEAN 拒绝语义由下方
                    # shape 合成路径保持）。
                    try:
                        inferred = _infer_expression_type(inner_rewritten,
                                                          tables, aliases,
                                                          _shape_context=True)
                    except DorisError:
                        inferred = None
                    if inferred is not None:
                        root = _type_root(str(inferred)).upper()
                        if root in {"DATE", "DATEV2"}:
                            synthetic = {"kind": "column", "root": "DATE"}
                            replacement = _cast_pair_rewrite(
                                session, statement, synthetic, target,
                                inner_rewritten)
                        elif root in {"DATETIME", "DATETIMEV2", "TIMESTAMP"}:
                            synthetic = {"kind": "column",
                                         "root": "DATETIME"}
                            replacement = _cast_pair_rewrite(
                                session, statement, synthetic, target,
                                inner_rewritten)
                    if replacement is None:
                        replacement = (f"DORIS_CAST_INT({inner_rewritten}, "
                                       f"{target[1]}, {target[2]})")
                elif inner_kind == "largeint" and shape is None:
                    # g6/日期表达式（COALESCE(d, d)、DATE_ADD…）到 LARGEINT
                    # 走紧凑数（D-a2 R6：DATE → LARGEINT = yyyymmdd 文本）；
                    # 其余表达式保持 SQLite CAST。
                    try:
                        inferred_li = _infer_expression_type(
                            inner_rewritten, tables, aliases,
                            _shape_context=True)
                    except DorisError:
                        inferred_li = None
                    if inferred_li is not None and _type_root(
                            str(inferred_li)).upper() in {"DATE", "DATEV2"}:
                        synthetic = {"kind": "column", "root": "DATE"}
                        replacement = _cast_pair_rewrite(
                            session, statement, synthetic, target,
                            inner_rewritten)
                    if replacement is None:
                        replacement = (f"DORIS_CAST_LARGEINT("
                                       f"{inner_rewritten})")
                elif shape is not None:
                    # R6/R7：数值目标 + 日期形态内层（以合成日期/时间列
                    # 操作数复用同一语义表，含 1105 报错）。
                    shape_kind, shape_scale = shape
                    synthetic_root = ("DATE" if shape_kind == "date" else
                                      ("DATETIME" if shape_scale == 0 else
                                       f"DATETIMEV2({shape_scale})"))
                    synthetic = {"kind": "column", "root": synthetic_root}
                    replacement = _cast_pair_rewrite(
                        session, statement, synthetic, target,
                        inner_rewritten)
                elif inner_kind == "bool":
                    # g12 实测：CAST(<表达式> AS BOOLEAN) 按 Doris 布尔转换
                    #（非零 -> 1；CAST(1e308 * 10 AS BOOLEAN) -> '1'）。
                    # 放在 shape 分支之后：DATE/DATETIME 形态到 BOOLEAN 的
                    # 拒绝语义（1105）仍由 shape 合成路径保持。
                    replacement = f"DORIS_CAST_BOOL({inner_rewritten})"
                elif inner_kind == "decimal":
                    # D-b4 g12/x2：表达式内层 CAST 到 DECIMAL(p, s) 走
                    # Doris 转换语义（HALF_UP 到 s 位、整数位溢出与
                    # inf/nan -> NULL、固定 s 位小数文本：CAST(1e308 * 10
                    # AS DECIMAL(10,2)) -> NULL、CAST(ABS(7) / ABS(3) AS
                    # DECIMAL(10,2)) -> '2.33'）。纯 DECIMAL 字面量表达式
                    # 保持 SQLite 精确语义（范围外）。
                    if _decimal_literal_expression_text(inner) is None:
                        precision, scale = target[1]
                        replacement = (f"DORIS_CAST_DECIMAL({inner_rewritten},"
                                       f" {precision}, {scale})")
            if replacement is None:
                replacement = f"CAST({inner_rewritten} AS {type_text})"
        replacements.append((token.start, tokens[closing].end, replacement))
        rewrite_token_spans.append((index, closing))
        index = closing + 1
    if projection_items and rewrite_token_spans:
        replacements.extend(_projection_alias_replacements(
            statement, tokens, projection_items, rewrite_token_spans))
    return _apply_replacements(statement, replacements)


def _cast_pair_rewrite(session: DorisSession, statement: str, operand: dict,
                       target: tuple, inner: str) -> str | None:
    """按实测 Doris 4.1.5 语义为单次 CAST 选择改写文本；不改写返回 None，
    Doris 报错的组合抛 DorisError（1105，D-a2 R6/R7 实测）。"""
    kind = operand["kind"]
    if kind in {"null", "param-null"}:
        return None
    column_kind = (_cast_column_kind(operand["root"])
                   if kind == "column" else None)
    is_number_value = kind in {"number", "boolword", "param-int", "param-float"}
    is_text_value = kind in {"string", "param-str", "param-bytes"}
    operand_text = inner

    def date_source_name() -> str:
        # 实测错误消息里的源类型名：DATE 列报 DATEV2；DATETIME/TIMESTAMP
        # 列报 DATETIMEV2(标度)。
        if column_kind == "date":
            return "DATEV2"
        return f"DATETIMEV2({_cast_column_scale(operand['root'])})"

    def reject(target_name: str) -> None:
        raise DorisError(
            f"cannot cast {date_source_name()} to {target_name}",
            code=1105, sqlstate="HY000")

    def int_target_name(lo: int) -> str:
        if lo == -(2 ** 7):
            return "TINYINT"
        if lo == -(2 ** 15):
            return "SMALLINT"
        return "INT"

    target_kind = target[0]
    if target_kind == "int":
        lo, hi = target[1], target[2]
        if column_kind == "date":
            # 实测：DATE -> INT/BIGINT = yyyymmdd；-> TINYINT/SMALLINT
            # 报错（不静默截断/置 NULL）。
            if lo <= -(2 ** 31):
                return (f"DORIS_CAST_INT(DORIS_DATE_TO_NUMBER({operand_text}), "
                        f"{lo}, {hi})")
            reject(int_target_name(lo))
        if column_kind == "datetime":
            # 实测：DATETIME(p) -> BIGINT = yyyymmddhhmmss；-> TINYINT/
            # SMALLINT/INT 报错（列与嵌套表达式一致）。
            if lo <= -(2 ** 63):
                return (f"DORIS_CAST_INT(DORIS_DATETIME_TO_NUMBER("
                        f"{operand_text}), {lo}, {hi})")
            reject(int_target_name(lo))
        if column_kind in {"int", "float", "text"} or is_number_value \
                or is_text_value or kind in {"param-int", "param-float"}:
            return f"DORIS_CAST_INT({operand_text}, {lo}, {hi})"
        return None
    if target_kind == "largeint":
        if column_kind == "date":
            return f"DORIS_CAST_LARGEINT(DORIS_DATE_TO_NUMBER({operand_text}))"
        if column_kind == "datetime":
            return (f"DORIS_CAST_LARGEINT(DORIS_DATETIME_TO_NUMBER("
                    f"{operand_text}))")
        if (column_kind in {"int", "float", "text"} or is_number_value
                or is_text_value or kind in {"param-int", "param-float"}):
            return f"DORIS_CAST_LARGEINT({operand_text})"
        return None
    if target_kind in {"float", "double"}:
        function = "DORIS_TO_FLOAT" if target_kind == "float" \
            else "DORIS_TO_DOUBLE"
        if column_kind == "date":
            # 实测：DATE -> FLOAT 按 32 位值（20260617 -> 20260616）。
            return f"{function}(DORIS_DATE_TO_NUMBER({operand_text}))"
        if column_kind == "datetime":
            return f"{function}(DORIS_DATETIME_TO_NUMBER({operand_text}))"
        if is_text_value or column_kind == "text":
            # 文本 → FLOAT/DOUBLE：NaN 以文本 'NaN' 载体返回（SQLite 会把
            # 函数返回的 float NaN 静默替换为 NULL；D-a3 X4 实测线上文本
            # 为 NaN，Infinity/-Infinity 仍以浮点载体传输）。
            cast_function = ("DORIS_TO_FLOAT_CAST" if target_kind == "float"
                             else "DORIS_TO_DOUBLE_CAST")
            return f"{cast_function}({operand_text})"
        return None
    if target_kind == "decimal":
        precision, scale = target[1]
        if column_kind in {"date", "datetime"}:
            reject(f"DECIMALV3({precision}, {scale})")
        if column_kind in {"dec", "json", "ip", "bool"}:
            return None
        if is_number_value or is_text_value or kind in {"param-int",
                                                        "param-float"} \
                or column_kind in {"int", "float", "text", "li"}:
            return f"DORIS_CAST_DECIMAL({operand_text}, {precision}, {scale})"
        return None
    if target_kind == "bool":
        if column_kind in {"date", "datetime"}:
            reject("BOOLEAN")
        if is_text_value or column_kind == "text":
            # 文本列与文本值同走布尔词表（r3 csn_col_boolean：'01' -> NULL、
            # ' 1' -> 1、'1.0' -> NULL）。
            return f"DORIS_TO_BOOL({operand_text})"
        if is_number_value or kind in {"param-int", "param-float"} \
                or column_kind in {"int", "float"}:
            return f"DORIS_CAST_BOOL({operand_text})"
        return None
    if target_kind == "date":
        if column_kind in {"date", "datetime"}:
            return f"DORIS_TO_DATE({operand_text})"
        if is_text_value or column_kind == "text":
            # D-a2 R3：文本 AS DATE 取字面量自身日期部分（忽略时区后缀与
            # 时间，不换算会话时区、不进位）。
            return f"DORIS_DATE_OF_TEXT({operand_text})"
        if is_number_value or kind in {"param-int", "param-float"} \
                or column_kind == "int":
            # D-a3 X1：数字按运行时分派（8 位紧凑日期、14 位取日期部分，
            # 实测 20240102030405 AS DATE -> '2024-01-02'；浮点 NULL）。
            return f"DORIS_TO_DATE_V({operand_text})"
        return None
    if target_kind == "datetime":
        scale = target[1]
        if column_kind in {"date", "datetime"} or is_text_value \
                or is_number_value or kind in {"param-int", "param-float"} \
                or column_kind == "int":
            return f"DORIS_TO_DATETIME({operand_text}, {scale})"
        return None
    if target_kind == "char":
        truncate = target[1]

        def with_truncation(text: str) -> str:
            # CHAR(0)/VARCHAR(0) -> 空串（D-b J 实测）。
            return (f"substr({text}, 1, {truncate})"
                    if truncate is not None else text)

        if column_kind == "date":
            return with_truncation(f"DORIS_FORMAT_DATE({operand_text})")
        if column_kind == "datetime":
            scale = _cast_column_scale(operand["root"])
            return with_truncation(
                f"DORIS_FORMAT_DATETIME({operand_text}, {scale})")
        if column_kind == "float" and _type_root(operand["root"]) == "DOUBLE":
            return with_truncation(f"DORIS_TO_CHAR_DOUBLE({operand_text})")
        if column_kind == "float" and _type_root(operand["root"]) == "FLOAT":
            return with_truncation(f"DORIS_TO_CHAR_FLOAT({operand_text})")
        if is_text_value or column_kind == "text":
            if is_text_value and truncate is None:
                # P1-4/P0-5：文本字面量/文本参数 AS STRING 保持运行时文本
                # 载体（DORIS_TO_TEXT），后续算术按运行时规则解析
                # （CAST('abc' AS STRING) + 1 -> NULL、CAST('3' AS STRING)
                # + 2 -> 5），不再退化为裸字面量触发 FE 折叠 1105。
                return f"DORIS_TO_TEXT({operand_text})"
            return with_truncation(operand_text)
        # D-a2 R5/D-b：数值字面量/数值列/数值参数先按 Doris 文本规则转
        # 文本，再按 n 个字符截断（实测 12345 AS CHAR(2) -> '12'、
        # 1.5 AS CHAR(2) -> '1.'、9007199254740992.0 AS CHAR(5) ->
        # '90071'——DECIMAL 字面量按 SQLite 文本（'1.0' 尾零保持））。
        if column_kind in {"int", "li"}:
            # 整数/LARGEINT 列的文本就是十进制数字。
            return with_truncation(f"CAST({operand_text} AS TEXT)")
        if is_number_value or kind in {"param-int", "param-float"}:
            if kind == "number" and ("." in operand_text
                                     or "e" in operand_text.lower()):
                # P1-4：DECIMAL 字面量（1.0、-0.0、0.1+0.2、1e0 等）按
                # 精确十进制文本（HEAD 行为，实测 '1.0'/'0.0'/'0.3'）。
                exact = _decimal_literal_expression_text(operand_text)
                if exact is not None:
                    if truncate is not None:
                        return f"substr({_sql_string(exact)}, 1, {truncate})"
                    return _sql_string(exact)
            if truncate is not None:
                # 带长度：DORIS_TO_CHAR_DOUBLE 文本后截断（实测
                # 9007199254740992.0 AS CHAR(5) -> '90071'、12345 AS
                # CHAR(2) -> '12'、1.5 AS CHAR(2) -> '1.'）。
                return with_truncation(
                    f"DORIS_TO_CHAR_DOUBLE({operand_text})")
            # 无长度：CAST AS TEXT 的 SQLite 文本与 Doris 一致（整数
            # '12345'；DECIMAL 字面量 '1.0'——大数值的科学计数差异属
            # DECIMAL 字面量已知范围外）。
            return f"CAST({operand_text} AS TEXT)"
    return None


def _rewrite_datetime_units(statement: str) -> str:
    tokens = _tokens(statement)
    replacements = []
    rewrite_token_spans: list[tuple[int, int]] = []
    unit_arguments = {"TIMESTAMPDIFF": 0, "TIMESTAMPADD": 0, "DATE_TRUNC": 0}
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
        # DATE_TRUNC 两种实参序并存：两参中任一为裸单词即可能是单位——
        # 只对匹配单位词表的那个加引号（value-first 时不动单位实参）。
        if token.value.upper() == "DATE_TRUNC" and len(spans) >= 2:
            import re as _re
            for position, (span_start, span_end) in enumerate(spans):
                raw = statement[opening.end + span_start:
                                opening.end + span_end].strip()
                if _re.fullmatch(r"[A-Za-z]+", raw) and raw.upper() in {
                        "YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "HOUR",
                        "MINUTE", "SECOND"}:
                    argument = position
                    break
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
            rewrite_token_spans.append((index, closing))
    if replacements and rewrite_token_spans:
        # 投影列标签保持原文（g15 实测：TIMESTAMPADD(DAY, 3, d) 的标签
        # 不带引号单位）。
        depths = _comparison_paren_depths(tokens)
        projection_items = _projection_item_spans(tokens, depths)
        if projection_items:
            replacements.extend(_projection_alias_replacements(
                statement, tokens, projection_items, rewrite_token_spans))
    return _apply_replacements(statement, replacements)


def _reject_exact_numeric_arithmetic(session: DorisSession, statement: str) -> None:
    tokens = _tokens(statement)
    tables, aliases = _referenced_tables(session, statement)
    # D-b2 实测：LARGEINT 列与数值的 + - * / % DIV 按 DOUBLE 语义支持
    # （li / 2 -> 4503599627370496），不再拒绝；DECIMAL 算术仍为范围外。
    exact_types = set(_DECIMAL_TYPES)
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
    if token.kind == "symbol" and token.value == ".":
        # 前导点小数（'.5'）：CAST/WHEN 值场景的数值字面量形态
        if (index + 1 < len(tokens) and tokens[index + 1].kind == "word"
                and tokens[index + 1].value[:1].isdigit()):
            last = index + 1
            if not _comparison_boundary_after(tokens, last + 1):
                return None
            raw = statement[tokens[index].start:tokens[last].end]
            if not _NUMBER_LITERAL_GRAMMAR.fullmatch(raw):
                return None
            return ({"kind": "number", "start": tokens[index].start,
                     "end": tokens[last].end, "start_index": index,
                     "end_index": last}, last + 1)
        return None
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


_BOOL_STRUCT_BOUNDARY_WORDS = {
    "WHERE", "ON", "THEN", "ELSE", "WHEN", "GROUP", "ORDER", "LIMIT",
    "HAVING", "BY", "SELECT", "FROM", "AS", "ASC", "DESC", "JOIN", "SET",
    "VALUES", "USING", "QUALIFY", "COLLATE", "INTERVAL", "END"}


def _bool_operand_back_start(tokens: list[_Token], index: int) -> int:
    """D-b3 W1：`||`（逻辑或，实测与 OR 同级、低于 AND，19030：比较 >
    NOT > AND > ||）左操作数起点——吸收比较链与 AND/OR/NOT，扫到语句
    结构边界（WHERE/THEN/逗号/包裹括号等）为止。"""
    depth = 0
    k = index
    while k > 0:
        prev = tokens[k - 1]
        if prev.kind == "symbol":
            if prev.value == ")":
                depth += 1
                k -= 1
                continue
            if prev.value == "(":
                if depth == 0:
                    break
                depth -= 1
                k -= 1
                continue
            if depth == 0 and prev.value in {",", ";"}:
                break
            # 赋值 `=`（SET 列 = 值 / UPDATE 尾列）是边界：`SET v = 1 || 0`
            # 的 || 左操作数是 `1` 而非 `v = 1`；WHERE 比较的 `=` 照旧吸收。
            if depth == 0 and prev.value == "=" \
                    and k >= 2 and tokens[k - 2].kind in {"word", "identifier"} \
                    and not tokens[k - 2].value[:1].isdigit() \
                    and (k < 3 or tokens[k - 3].kind == "word"
                         and tokens[k - 3].value.upper() in {"SET", ","}):
                break
            k -= 1
            continue
        if depth == 0 and prev.kind == "word":
            if prev.value.upper() in _BOOL_STRUCT_BOUNDARY_WORDS:
                break
        k -= 1
    return k if k > 0 else 0


def _bool_operand_forward_end(tokens: list[_Token], start: int) -> int:
    """D-b3 W1：`||` 右操作数结束下标（exclusive）——同左吸收语义；
    `|`（|| 词法拆分的前半）在深度 0 处为链分隔，停止。"""
    depth = 0
    k = start
    n = len(tokens)
    while k < n:
        token = tokens[k]
        if token.kind == "symbol":
            if token.value == "(":
                depth += 1
                k += 1
                continue
            if token.value == ")":
                if depth == 0:
                    break
                depth -= 1
                k += 1
                continue
            if depth == 0 and token.value in {",", ";", "|"}:
                break
            k += 1
            continue
        if depth == 0 and token.kind == "word":
            if token.value.upper() in _BOOL_STRUCT_BOUNDARY_WORDS:
                break
        k += 1
    return k


def _comparison_expr_left_start(tokens: list[_Token], op_index: int) -> int:
    """D-b3 Y2：比较运算符左侧完整算术表达式的起点（括号深度感知，
    扫到语句结构边界——WHERE/AND/OR/比较符/逗号等；与 _arith_back_start
    的单操作数语义不同，这里吸收完整算术表达式 `vc + 0`、`ABS(vc)`）。"""
    depth = 0
    k = op_index
    while k > 0:
        prev = tokens[k - 1]
        if prev.kind == "symbol":
            if prev.value == ")":
                depth += 1
                k -= 1
                continue
            if prev.value == "(":
                if depth == 0:
                    break
                depth -= 1
                k -= 1
                continue
            if depth == 0 and prev.value in {",", ";", "=", "<", ">", "<=",
                                             ">=", "<>", "!=", "<=>"}:
                break
        else:
            if depth == 0 and prev.kind == "word":
                upper = prev.value.upper()
                if upper in {"WHERE", "AND", "OR", "NOT", "THEN", "ELSE",
                             "WHEN", "ON", "SELECT", "FROM", "HAVING",
                             "GROUP", "ORDER", "BY", "LIMIT", "CASE",
                             "JOIN", "AS", "QUALIFY", "IN", "LIKE", "IS",
                             "BETWEEN", "ASC", "DESC", "DISTINCT", "XOR",
                             "REGEXP", "RLIKE", "INTERVAL", "COLLATE"}:
                    break
        k -= 1
    return k if k > 0 else 0


_DORIS_NUMERIC_FUNCTION_PREFIXES = (
    "DORIS_ABS", "DORIS_NUM", "DORIS_DIV", "DORIS_MOD", "DORIS_ROUND",
    "DORIS_FLOOR", "DORIS_CEIL", "DORIS_TRUNCATE", "DORIS_SIGN",
    "DORIS_SQRT", "DORIS_POW", "DORIS_INT_ADD", "DORIS_INT_SUB",
    "DORIS_INT_MUL", "DORIS_INT_RPN", "DORIS_LI_", "DORIS_FOLD_PARAM",
    "DORIS_DBL_", "DORIS_INT_SUM",
)


def _comparison_expr_span_is_numeric(tokens: list[_Token], start: int,
                                     end: int) -> bool:
    """D-b3 Y2：表达式片段是否为数值语义（顶层含算术运算符，或整体是
    DORIS_ 数值函数包裹）；裸列/文本与日期函数（DORIS_TO_CHAR_ANY、
    DORIS_DATE_OF_TEXT 等 CAST 产物）不适用（保持原语义）。"""
    if end - start < 2:
        return False
    depth = 0
    for k in range(start, end):
        token = tokens[k]
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            if token.kind == "symbol" and token.value in {
                    "+", "-", "*", "/", "%"}:
                return True
            if k == start and token.kind == "word" \
                    and token.value.upper().startswith(
                        _DORIS_NUMERIC_FUNCTION_PREFIXES):
                return True
    return False


def _comparison_expr_nan_guards(statement: str, tokens: list[_Token],
                                start: int, end: int, tables, aliases) \
        -> list[str]:
    """D-b3 Y2：表达式内的文本列引用生成 DORIS_TEXT_IS_NAN 守卫（排序
    比较中 Doris 将 NaN 视为最大；SQLite 把 float NaN 载体替换为 NULL，
    需对原始文本列判 NaN 补回这些行）。"""
    guards: list[str] = []
    seen: set[str] = set()
    for k in range(start, end):
        token = tokens[k]
        if token.kind not in {"word", "identifier"} \
                or token.value[:1].isdigit():
            continue
        root = _arith_column_type(token.value, tables, aliases)
        if root is None or _type_root(str(root)) not in {
                "CHAR", "VARCHAR", "STRING", "TEXT"}:
            continue
        key = token.value.casefold()
        if key in seen:
            continue
        seen.add(key)
        guards.append(f"DORIS_TEXT_IS_NAN(({token.value}))")
    return guards


def _comparison_date_expr_pair_rewrite(session: DorisSession, statement: str,
                                       tokens: list[_Token], index: int,
                                       operator_text: str, operator_end: int,
                                       tables, aliases):
    """D-b4 g6：左操作数是日期/时间类型表达式（分类器返回 None）且右
    操作数为数值时的紧凑键比较（实测 CAST(d AS DATE) = 20240131 -> 1、
    COALESCE(d, d) = 20240131 -> 1）。返回 (span, next, token_span)。"""
    expr_start = _comparison_expr_left_start(tokens, index)
    if expr_start >= index:
        return None
    # CASE ... END 跨边界词（WHEN/THEN/ELSE 是表达式起点分隔符）：若左
    # 片段以 END 结尾，回溯到匹配的 CASE（g6 实测 CASE…END = 20240131）。
    probe = index - 1
    if probe >= 0 and tokens[probe].kind == "word" \
            and tokens[probe].value.upper() == "END":
        case_depth = 0
        walk = probe
        while walk >= 0:
            token_w = tokens[walk]
            if token_w.kind == "word":
                upper_w = token_w.value.upper()
                if upper_w == "END":
                    case_depth += 1
                elif upper_w == "CASE":
                    case_depth -= 1
                    if case_depth == 0:
                        break
            walk -= 1
        if walk >= 0:
            expr_start = walk
    left_text = statement[tokens[expr_start].start:tokens[index].start].strip()
    try:
        inferred = _infer_expression_type(left_text, tables, aliases,
                                          _shape_context=True)
    except DorisError:
        inferred = None
    if inferred is None:
        return None
    root = _type_root(str(inferred)).upper()
    if root not in {"DATE", "DATEV2", "DATETIME", "DATETIMEV2", "TIMESTAMP",
                    "TIMESTAMPV2"}:
        return None
    located = _comparison_right_operand(
        tokens, operator_end, statement, tables, aliases, session, None,
        param_prefix=[0] * (len(tokens) + 1))
    if located is None:
        return None
    right, right_next = located
    if right["kind"] not in {"number", "param-int"}:
        return None
    right_text = statement[right["start"]:right["end"]]
    body = (f"DORIS_DT_KEY(({left_text})) {operator_text} "
            f"DORIS_DT_KEY(({right_text}))")
    return ((tokens[expr_start].start, right["end"], body), right_next,
            (expr_start, right_next - 1))


def _comparison_expr_pair_rewrite(session: DorisSession, statement: str,
                                  tokens: list[_Token], index: int,
                                  operator_text: str, operator_end: int,
                                  tables, aliases, parameter_values,
                                  param_prefix):
    """D-b3 Y2：数值表达式 × 字符串参数的比较（19030 服务端 prepared
    实测：`vc + 0 = ?` 绑 '1' -> [1, 6]、`ABS(vc) = ?` 绑 '1' -> [1, 6]、
    `vc + 0 > ?` 绑 '0.5' -> [1, 2, 4, 5, 6]）——参数包 DORIS_NUM 按
    DOUBLE 比较；> 与 >= 附 NaN 守卫（Doris 中 NaN 视为最大）。参数 ×
    文本列保持文本比较（本分支不适用）。返回 (span, next, token_span)
    或 None。"""
    if parameter_values is None:
        return None
    located = _comparison_right_operand(
        tokens, operator_end, statement, tables, aliases, session,
        parameter_values, param_prefix)
    if located is None:
        return None
    right, right_next = located
    if right["kind"] != "param-str":
        return None
    expr_start = _comparison_expr_left_start(tokens, index)
    if expr_start >= index:
        return None
    if not _comparison_expr_span_is_numeric(tokens, expr_start, index):
        return None
    expr_text = statement[tokens[expr_start].start:tokens[index].start].strip()
    right_raw = statement[right["start"]:right["end"]]
    body = (f"({expr_text}) {operator_text} DORIS_NUM({right_raw})")
    if operator_text in {">", ">="}:
        guards = _comparison_expr_nan_guards(statement, tokens, expr_start,
                                             index, tables, aliases)
        if guards:
            body = f"({body} OR {' OR '.join(guards)})"
    return (tokens[expr_start].start, right["end"], body), right_next, (
        expr_start, right_next - 1)


def _comparison_expr_pair_rewrite_mirrored(
        session: DorisSession, statement: str, tokens: list[_Token],
        left: dict, index: int, operator_text: str, operator_end: int,
        tables, aliases, parameter_values, param_prefix):
    """D-b3 Y2（镜像）：字符串参数 × 数值表达式（`? = ABS(vc)` 形态——
    右操作数分类器不识别表达式）。参数包 DORIS_NUM；运算符换向（参数
    < 表达式 ≡ 表达式 > 参数）；NaN 守卫按换向后语义附在表达式侧。
    返回 (span, next, token_span) 或 None。"""
    if parameter_values is None or left["kind"] != "param-str":
        return None
    expr_start = operator_end
    expr_end = _arith_forward_end(tokens, expr_start, logical=True)
    if expr_end <= expr_start:
        return None
    if not _comparison_expr_span_is_numeric(tokens, expr_start, expr_end):
        return None
    expr_text = statement[tokens[expr_start].start:
                          tokens[expr_end - 1].end].strip()
    left_raw = statement[left["start"]:left["end"]]
    mirrored = {">": "<", ">=": "<=", "<": ">", "<=": ">="}.get(
        operator_text, operator_text)
    body = f"({expr_text}) {mirrored} DORIS_NUM({left_raw})"
    if mirrored in {">", ">="}:
        guards = _comparison_expr_nan_guards(statement, tokens, expr_start,
                                             expr_end, tables, aliases)
        if guards:
            body = f"({body} OR {' OR '.join(guards)})"
    return (left["start"], tokens[expr_end - 1].end, body), expr_end, (
        left["start_index"], expr_end - 1)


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

    # --- D-b G：字符串字面量/字符串参数 × 数值字面量/数值参数 —— 与
    # 文本列 × 数值同一套转换（decimalv3(38,6)/double，EXPLAIN 同型）；
    # 两侧都是字符串保持文本比较（'9' < '10' -> 0，实测）。
    left_is_text_value = left["kind"] in {"string", "param-str"}
    right_is_text_value = right["kind"] in {"string", "param-str"}
    left_is_num_value = left["kind"] in {"number", "param-int", "param-float"}
    right_is_num_value = right["kind"] in {"number", "param-int", "param-float"}
    if left_is_text_value and right_is_num_value:
        if _comparison_operand_is_huge_double(right, statement):
            return (f"DORIS_TO_DOUBLE({left_text}) {operator} "
                    f"DORIS_TO_DOUBLE({right_text})")
        return (f"DORIS_NUM_CMP({_comparison_exact_arg(left, statement)}, "
                f"{_comparison_exact_arg(right, statement)}) {operator} 0")
    if right_is_text_value and left_is_num_value:
        if _comparison_operand_is_huge_double(left, statement):
            return (f"DORIS_TO_DOUBLE({left_text}) {operator} "
                    f"DORIS_TO_DOUBLE({right_text})")
        return (f"DORIS_NUM_CMP({_comparison_exact_arg(left, statement)}, "
                f"{_comparison_exact_arg(right, statement)}) {operator} 0")

    # --- DATE/DATETIME 列：双方都包规范化键（NULL 字面量与 NULL 参数不动）。
    # 带数字时区偏移/时区词的字符串按字面偏移换算到会话时区后比较
    # （实测默认 UTC 会话与 Asia/Shanghai 会话两组探针）。
    # 实测 DATE/DATETIME 列与 FLOAT/DOUBLE/LARGEINT 列比较时对方 cast 为
    # datetimev2（紧凑数字解释），同一键函数即可表达。
    # D-a2 R9(a)：DATE 列（非 DATETIME）× 字符串/字符串参数时，时间恰为
    # 零点且带时区后缀的字面量当作纯 DATE（字面量自身日期零点，忽略后缀，
    # 实测 `d = '2026-06-30T00:00:00+01:00'` 命中 2026-06-30），
    # 用 DORIS_DATE_KEY；DATETIME 列无此特例（保持 DORIS_DT_KEY）。
    date_pair = locate("date")
    if date_pair is not None:
        _column, other, other_category = date_pair
        if other["kind"] in {"null", "param-null"}:
            return None
        if other_category in {"dec", "bool", "json", "ip"}:
            return None
        column_is_date = _type_root(_column["root"]) in {"DATE", "DATEV2"}
        other_is_text = other["kind"] in {"string", "param-str", "param-bytes"}
        if column_is_date and other_is_text:
            other_text = statement[other["start"]:other["end"]]
            if _column is left:
                return (f"DORIS_DT_KEY({left_text}) {operator} "
                        f"DORIS_DATE_KEY({other_text})")
            return (f"DORIS_DATE_KEY({other_text}) {operator} "
                    f"DORIS_DT_KEY({right_text})")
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
    if left is None:
        # D-b3 Y2：数值表达式 IN (字符串参数列表)（实测
        # vc * 2 IN (?, ?) 绑 ['2', '3'] -> [1, 2, 6]）——参数包
        # DORIS_NUM 按 DOUBLE 比较，`?` 不复制（数量与次序不变）。
        op_index = word_index - (1 if negated else 0)
        expr_start = _comparison_expr_left_start(tokens, op_index)
        if expr_start < op_index \
                and _comparison_expr_span_is_numeric(tokens, expr_start,
                                                     op_index):
            open_index = word_index + 1
            close_index = (_matching_paren(tokens, open_index)
                           if open_index < len(tokens)
                           and tokens[open_index].value == "(" else None)
            if close_index is not None:
                spans = _comparison_element_spans(tokens, open_index,
                                                  close_index)
                parts = []
                for element_start, element_end in spans:
                    token_e = tokens[element_start]
                    ok = False
                    if element_end - element_start == 1 \
                            and token_e.kind == "symbol" \
                            and token_e.value == "?" \
                            and parameter_values is not None:
                        value = parameter_values[param_prefix[element_start]]
                        if isinstance(value, str) \
                                and _strict_string_number(value) is not None:
                            parts.append(
                                "DORIS_NUM("
                                f"{statement[token_e.start:token_e.end]})")
                            ok = True
                        elif isinstance(value, (int, float)) \
                                and not isinstance(value, bool):
                            parts.append(
                                statement[token_e.start:token_e.end])
                            ok = True
                    elif element_end - element_start == 1 \
                            and token_e.kind == "word" \
                            and token_e.value[:1].isdigit():
                        parts.append(statement[token_e.start:token_e.end])
                        ok = True
                    if not ok:
                        return None
                expr_text = statement[tokens[expr_start].start:
                                      tokens[op_index].start].strip()
                body = f"{expr_text} IN ({', '.join(parts)})"
                if negated:
                    body = f"NOT {body}"
                return (tokens[expr_start].start, tokens[close_index].end,
                        body), close_index + 1, (expr_start, close_index)
        return None
    if left["kind"] != "column":
        # D-b G：字面量左操作数 × 数值/文本元素列表（实测
        # 1 IN ('1') -> 1、1.0 IN ('1') -> 1）——展开为逐元素的等值比较
        # OR 链。字符串参数左操作数不改写（展开会复制 ?，违反参数数量
        # 约束；SQLite 数值亲和比较结果与真实一致：'1' IN (1, 2) -> 1）。
        if left is None or left["kind"] not in {"number", "string", "param-str"}:
            return None
        open_index = word_index + 1
        if open_index >= len(tokens) or tokens[open_index].value != "(":
            return None
        close_index = _matching_paren(tokens, open_index)
        if close_index is None:
            return None
        spans = _comparison_element_spans(tokens, open_index, close_index)
        parts = []
        for element_start, element_end in spans:
            element = _comparison_element_operand(
                tokens, element_start, element_end, statement, tables,
                aliases, session, parameter_values, param_prefix)
            if element is None:
                return None
            if element["kind"] in {"null", "param-null"}:
                return None
            if left["kind"] == "param-str":
                # 字符串参数左操作数：数值元素保持原样（? 仅出现一次，
                # 外层包 DORIS_TO_DOUBLE 按 DOUBLE 亲和比较；实测
                # ? IN (1, 2) 绑 '1' -> 1）。文本元素走 SQLite 文本比较
                # （与真实词表行为一致）。
                continue
            pair = _comparison_pair_rewrite(session, statement, left,
                                            element, "=")
            if pair is None:
                return None
            parts.append(pair)
        if not parts:
            if left["kind"] == "param-str":
                # 全数值元素：保持原始列表，参数仅出现一次。
                elements_text = ", ".join(
                    statement[tokens[s].start:tokens[e - 1].end]
                    for s, e in spans)
                left_raw = statement[left["start"]:left["end"]]
                body = f"DORIS_TO_DOUBLE({left_raw}) IN ({elements_text})"
                if negated:
                    body = f"NOT {body}"
                return (left["start"], tokens[close_index].end, body), \
                    close_index + 1, (left["start_index"], close_index)
            return None
        body = "(" + " OR ".join(parts) + ")"
        if negated:
            body = f"NOT {body}"
        if left["kind"] == "param-str":
            body = f"DORIS_TO_DOUBLE({body})"
        return (left["start"], tokens[close_index].end, body), \
            close_index + 1, (left["start_index"], close_index)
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
    param_elements = [
        {"start": s, "end": e} for s, e in spans]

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
        # D-a2 R9(a)：DATE 列（非 DATETIME）的字符串元素用 DORIS_DATE_KEY
        # （零点+后缀字面量当作纯 DATE）；其余元素仍用 DORIS_DT_KEY。
        column_is_date = _type_root(left["root"]) in {"DATE", "DATEV2"}
        wrapped = ", ".join(
            element_text(element) if element["kind"] in {"null", "param-null"}
            else (f"DORIS_DATE_KEY({element_text(element)})"
                  if (column_is_date and element["kind"] in
                      {"string", "param-str", "param-bytes"})
                  else f"DORIS_DT_KEY({element_text(element)})")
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
    if left is None:
        # D-b3 Y2：数值表达式 BETWEEN 参数边界（实测
        # vc * 2 BETWEEN ? AND ? 绑 ['1', '3'] -> [1, 2, 6]）——参数包
        # DORIS_NUM，`?` 不复制。
        op_index = word_index - (1 if negated else 0)
        expr_start = _comparison_expr_left_start(tokens, op_index)
        if expr_start < op_index \
                and _comparison_expr_span_is_numeric(tokens, expr_start,
                                                     op_index):
            located_lower = _comparison_right_operand(
                tokens, word_index + 1, statement, tables, aliases, session,
                parameter_values, param_prefix)
            if located_lower is not None:
                lower, lower_next = located_lower
                if (lower_next < len(tokens) and tokens[lower_next].kind == "word"
                        and tokens[lower_next].value.upper() == "AND"):
                    located_upper = _comparison_right_operand(
                        tokens, lower_next + 1, statement, tables, aliases,
                        session, parameter_values, param_prefix)
                    if located_upper is not None:
                        upper, upper_next = located_upper
                        bounds_ok = True
                        for bound in (lower, upper):
                            if bound["kind"] == "param-str":
                                if parameter_values is None:
                                    bounds_ok = False
                                else:
                                    value = parameter_values[
                                        param_prefix[bound["start_index"]]]
                                    if not (isinstance(value, str)
                                            and _strict_string_number(value)
                                            is not None):
                                        bounds_ok = False
                            elif bound["kind"] not in {"number", "param-int",
                                                       "param-float"}:
                                bounds_ok = False
                        if bounds_ok:
                            expr_text = statement[tokens[expr_start].start:
                                                  tokens[op_index].start].strip()

                            def bound_text(bound):
                                raw = statement[bound["start"]:bound["end"]]
                                if bound["kind"] == "param-str":
                                    return f"DORIS_NUM({raw})"
                                return raw

                            body = (f"({expr_text} >= "
                                    f"{bound_text(lower)} AND {expr_text} <= "
                                    f"{bound_text(upper)})")
                            if negated:
                                body = f"NOT {body}"
                            return (tokens[expr_start].start, upper["end"],
                                    body), upper_next, (expr_start,
                                                        upper_next - 1)
        return None
    if left["kind"] != "column":
        # D-b G：字面量/参数左操作数（实测 2 BETWEEN '1' AND '3' -> 1）——
        # 展开为 >= / <= 的逐对比较（字面量×数值规则；无法转换的一侧
        # 保留原文，与列路径一致）。
        if left is None or left["kind"] not in {"number", "string"}:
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
        upper_located = _comparison_right_operand(tokens, lower_next + 1,
                                                  statement, tables, aliases,
                                                  session, parameter_values,
                                                  param_prefix)
        if upper_located is None:
            return None
        upper, upper_next = upper_located
        lower_raw = (f"{statement[left['start']:left['end']]} >= "
                     f"{statement[lower['start']:lower['end']]}")
        upper_raw = (f"{statement[left['start']:left['end']]} <= "
                     f"{statement[upper['start']:upper['end']]}")
        lower_text = _comparison_pair_rewrite(session, statement, left,
                                              lower, ">=")
        if lower_text is None:
            lower_text = lower_raw
        upper_text = _comparison_pair_rewrite(session, statement, left,
                                              upper, "<=")
        if upper_text is None:
            upper_text = upper_raw
        body = f"({lower_text} AND {upper_text})"
        if negated:
            body = f"NOT {body}"
        return (left["start"], upper["end"], body), upper_next, (
            left["start_index"], upper_next - 1)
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
                # 投影体内嵌套括号的 `)` 深度 >= depth+1，不会误伤。
                continue
            if tokens[probe].value == ")":
                # SELECT 自身包裹括号的收尾 `)` 深度与 SELECT 相同
                # （D-a3 P1-2 修复：旧条件 depths < depth 永不命中，
                # 无 FROM/逗号终止的派生表投影体一直延伸到语句末尾）。
                terminated = True
                item_end = probe
                break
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
        statement: str, tokens: list[_Token],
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


def _parse_simple_case_structure(tokens: list[_Token], index: int):
    """解析 index 处的 CASE 结构（用 CASE 深度计数，正确处理嵌套 CASE）。

    返回 keyword token 索引序列 `[CASE, WHEN, THEN, (WHEN, THEN)*, ELSE?,
    END]` 及判定：keywords[0] 与 keywords[1] 之间存在操作数 token 即为
    简单 CASE，否则（紧邻 WHEN）为搜索式。
    """
    case_depth = 0
    keywords: list[tuple[int, str]] = []
    probe = index
    while probe < len(tokens):
        token = tokens[probe]
        upper = token.value.upper() if token.kind == "word" else None
        if upper == "CASE":
            case_depth += 1
            if case_depth == 1:
                keywords.append((probe, "CASE"))
        elif upper == "END":
            case_depth -= 1
            if case_depth == 0:
                keywords.append((probe, "END"))
                break
            # 嵌套 CASE 的 END 不记录：其内容属于外层 THEN/ELSE 的原文。
        elif case_depth == 1 and upper in {"WHEN", "THEN", "ELSE"}:
            keywords.append((probe, upper))
        probe += 1
    if not keywords or keywords[-1][1] != "END" or len(keywords) < 2:
        return None
    is_searched = keywords[1][1] == "WHEN" and \
        keywords[0][0] + 1 == keywords[1][0]
    return {"keywords": keywords, "searched": is_searched}


def _keep_line_comment_visible(fragment: str) -> str:
    """改写产物片段规范化：片段内的 `--` 行注释若不在串内且其后没有
    换行，补一个换行，避免拼装后吞掉后续关键词（实测：WHEN/THEN 结果
    保留 span 末尾的行注释被 strip 掉换行后，ELSE/END 落在同一行 ->
    SQLite「incomplete input」）。块注释与串内 `--` 不处理；
    无注释片段原样返回（逐字节一致）。"""
    if "--" not in fragment:
        return fragment
    output: list[str] = []
    index = 0
    length = len(fragment)
    in_string = False
    while index < length:
        char = fragment[index]
        if in_string:
            output.append(char)
            if char == "'":
                if index + 1 < length and fragment[index + 1] == "'":
                    output.append("'")
                    index += 2
                    continue
                in_string = False
            index += 1
            continue
        if char == "'":
            in_string = True
            output.append(char)
            index += 1
            continue
        if char == "-" and fragment[index:index + 2] == "--":
            newline = fragment.find("\n", index)
            if newline == -1:
                output.append(fragment[index:] + "\n")
                return "".join(output)
            output.append(fragment[index:newline + 1])
            index = newline + 1
            continue
        output.append(char)
        index += 1
    return "".join(output)


def _rewrite_simple_case(session: DorisSession, statement: str, *,
                         parameters: Sequence | None = None,
                         context=None) -> str:
    """把需要跨类型转换的简单 CASE 改写为搜索式 CASE。

    Doris 4.1.5 把简单 CASE 编译为逐 WHEN 的搜索式比较（EXPLAIN：
    `CASE vc WHEN 1 THEN ...` -> `if(CAST(vc AS decimalv3(38,6)) = 1.000000,
    ...)`），与 `=` 共用转换规则。逐 WHEN 用比较 pass 的同一判定
    （`_comparison_pair_rewrite(..., "=")`）判断是否需要转换；任一对需要
    则整 CASE 改写为 `CASE WHEN <op> = <v> THEN ... END`，全部不需要则
    原样不动（THEN/ELSE 结果文本原样保留，嵌套 CASE 由下一轮处理）。
    操作数为 `?` 时不改写（搜索式会重复参数）；WHEN 值为 `?` 可改写
    （不重复）；`?` 数量与次序不变。
    """
    # 嵌套深度 d 需要约 d 轮（每轮重新 tokenize）；64 轮上限可覆盖
    # MAX_SQL_NESTING(32) 层简单 CASE 嵌套，超过时最内层保持 SQLite 语义。
    for _round in range(64):
        tokens = _tokens(statement)
        if not any(token.kind == "word" and token.value.upper() == "CASE"
                   for token in tokens):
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
        replacements: list[tuple[int, int, str]] = []
        rewrite_token_spans: list[tuple[int, int]] = []
        depths = _comparison_paren_depths(tokens)
        projection_items = _projection_item_spans(tokens, depths)
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token.kind != "word" or token.value.upper() != "CASE":
                index += 1
                continue
            structure = _parse_simple_case_structure(tokens, index)
            if structure is None or structure["searched"]:
                index += 1
                continue
            keywords = structure["keywords"]
            located = _comparison_right_operand(
                tokens, index + 1, statement, tables, aliases, session,
                parameter_values, param_prefix)
            if located is None:
                index += 1
                continue
            operand, op_next = located
            if op_next != keywords[1][0] or operand["kind"].startswith("param"):
                index = keywords[-1][0] + 1
                continue
            # 逐 WHEN 判定是否需要跨类型转换（复用比较 pass 的同一判定）。
            needs = False
            when_items = []
            position = 1
            malformed = False
            while position < len(keywords) - 1 \
                    and keywords[position][1] == "WHEN":
                when_kw_idx, when_kind = keywords[position]
                then_kw_idx, _then_kind = keywords[position + 1]
                located = _comparison_right_operand(
                    tokens, when_kw_idx + 1, statement, tables, aliases,
                    session, parameter_values, param_prefix)
                if located is None or located[1] != then_kw_idx:
                    # WHEN 值是表达式（如 WHEN 1+1）或缺 THEN：结构不可
                    # 解析，跳过整个 CASE（其 THEN/ELSE 里的内层 CASE 照常
                    # 由后续扫描处理）。
                    malformed = True
                    break
                when_items.append((when_kw_idx, located[0], then_kw_idx))
                position += 2
            if malformed or keywords[-1][1] != "END":
                index = keywords[-1][0] + 1
                continue
            else_kw_idx = None
            if keywords[-2][1] == "ELSE":
                else_kw_idx = keywords[-2][0]
            for _when_kw_idx, value_operand, _then_kw_idx in when_items:
                if value_operand["kind"] == "null":
                    continue
                if _comparison_pair_rewrite(session, statement, operand,
                                            value_operand, "=") is not None:
                    needs = True
                    break
            if not needs:
                index = keywords[-1][0] + 1
                continue

            def keyword_text(start_token_idx: int, end_token_idx: int) -> str:
                return statement[tokens[start_token_idx].end:
                                 tokens[end_token_idx].start]

            operand_text = _keep_line_comment_visible(
                keyword_text(index, keywords[1][0]).strip())
            pieces = ["CASE"]
            position = 1
            while position < len(keywords) - 1 \
                    and keywords[position][1] == "WHEN":
                when_kw_idx, _kind = keywords[position]
                then_kw_idx = keywords[position + 1][0]
                next_kw_idx = (keywords[position + 2][0]
                               if position + 2 < len(keywords)
                               else keywords[-1][0])
                value_operand = when_items[position // 2][1]
                value_text = _keep_line_comment_visible(
                    keyword_text(when_kw_idx, then_kw_idx).strip())
                then_text = _keep_line_comment_visible(
                    keyword_text(then_kw_idx, next_kw_idx).strip())
                if value_operand["kind"] == "null":
                    pieces.append(f" WHEN {operand_text} = NULL THEN {then_text}")
                else:
                    pieces.append(f" WHEN {operand_text} = {value_text} "
                                  f"THEN {then_text}")
                position += 2
            if else_kw_idx is not None:
                else_text = _keep_line_comment_visible(
                    keyword_text(else_kw_idx, keywords[-1][0]).strip())
                pieces.append(f" ELSE {else_text}")
            pieces.append(" END")
            end_idx = keywords[-1][0]
            replacements.append((tokens[index].start, tokens[end_idx].end,
                                 "".join(pieces)))
            rewrite_token_spans.append((index, end_idx))
            index = end_idx + 1
        if not replacements:
            return statement
        if projection_items and rewrite_token_spans:
            # 投影列标签 = 改写前的简单 CASE 原文（显式/隐式别名保持）。
            replacements.extend(_projection_alias_replacements(
                statement, tokens, projection_items, rewrite_token_spans))
        statement = _apply_replacements(statement, replacements)
    return statement


_CASE_PRED_SKIP_TOP_WORDS = {
    "=", "<", ">", "<=", ">=", "!=", "<>", "<=>", "LIKE", "ILIKE", "IN",
    "IS", "BETWEEN", "AND", "OR", "NOT", "XOR", "REGEXP", "RLIKE", "DIV",
}
_CASE_PRED_NUMERIC_ROOTS = {
    "TINYINT", "SMALLINT", "INT", "INTEGER", "INT1", "INT2", "INT4",
    "INT8", "BIGINT", "LARGEINT", "BOOLEAN", "BOOL", "DOUBLE", "FLOAT",
    "REAL", "DECIMAL", "DECIMALV2", "DECIMALV3", "NUMERIC", "DATE",
    "DATEV2", "DATETIME", "DATETIMEV2", "TIMESTAMP", "TIMESTAMPV2",
    "YEAR",
}


def _rewrite_searched_case_predicates(session: DorisSession, statement: str,
                                      parameters: Sequence | None = None,
                                      context=None) -> str:
    """D-b5 四：搜索式 CASE 的非比较 WHEN 条件按 IF 同一真值表包裹
    DORIS_CASE_PRED（g9 实测——SQLite 原生真值把可解析数值字符串判真、
    'TRUE' 词判假，与真实 Doris 相反）。含比较/布尔组合词的条件保持
    原路径（比较 pass 已按同一语义改写操作数，SQLite 布尔结果 1/0 与
    谓词一致）；数值/日期类型条件（真值语义一致）不包裹。嵌套 CASE 逐
    轮处理。`?` 数量与次序不变。"""
    for _round in range(64):
        tokens = _tokens(statement)
        if not any(token.kind == "word" and token.value.upper() == "CASE"
                   for token in tokens):
            return statement
        tables, aliases = _referenced_tables(session, statement)
        if context is not None:
            _context_kind, alias, record = context
            tables.append(record)
            aliases[alias.casefold()] = record
        replacements: list[tuple[int, int, str]] = []
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token.kind != "word" or token.value.upper() != "CASE":
                index += 1
                continue
            structure = _parse_simple_case_structure(tokens, index)
            if structure is None or not structure["searched"]:
                index += 1
                continue
            keywords = structure["keywords"]
            position = 1
            while position < len(keywords) - 1 \
                    and keywords[position][1] == "WHEN":
                when_kw_idx, _when_kind = keywords[position]
                then_kw_idx, _then_kind = keywords[position + 1]
                cond_start = when_kw_idx + 1
                cond_end = then_kw_idx
                if cond_end > cond_start:
                    cond_tokens = tokens[cond_start:cond_end]
                    cond_text = statement[cond_tokens[0].start:
                                          cond_tokens[-1].end].strip()
                    upper_head = cond_tokens[0].value.upper() \
                        if cond_tokens[0].kind == "word" else ""
                    depth = 0
                    skip = upper_head == "DORIS_CASE_PRED"
                    for cond_token in cond_tokens:
                        if cond_token.value == "(":
                            depth += 1
                        elif cond_token.value == ")":
                            depth -= 1
                        elif depth == 0 and (
                                (cond_token.kind == "word"
                                 and cond_token.value.upper()
                                 in _CASE_PRED_SKIP_TOP_WORDS)
                                or (cond_token.kind == "symbol"
                                    and cond_token.value
                                    in _CASE_PRED_SKIP_TOP_WORDS)):
                            skip = True
                    if not skip:
                        try:
                            inferred = _infer_expression_type(
                                cond_text, tables, aliases)
                        except DorisError:
                            inferred = None
                        root = _type_root(str(inferred)).upper() \
                            if inferred else ""
                        if root not in _CASE_PRED_NUMERIC_ROOTS:
                            replacements.append((
                                cond_tokens[0].start, cond_tokens[-1].end,
                                f"DORIS_CASE_PRED(({cond_text}))"))
                position += 2
            index = keywords[-1][0] + 1
        if not replacements:
            return statement
        statement = _apply_replacements(statement, replacements)
    return statement


# D-b：算术改写（A/C/D/E/F/I/J/K）。
_ARITH_BOUNDARY_WORDS = {
    "AND", "OR", "NOT", "LIKE", "IN", "IS", "BETWEEN", "THEN", "ELSE",
    "WHEN", "END", "WHERE", "ON", "SET", "SELECT", "FROM", "GROUP", "BY",
    "ORDER", "LIMIT", "HAVING", "JOIN", "INNER", "LEFT", "RIGHT", "OUTER",
    "CROSS", "AS", "ASC", "DESC", "INTERVAL", "CASE", "DIV", "XOR",
    "REGEXP", "RLIKE", "VALUES", "USING", "UNION", "EXCEPT", "INTERSECT",
    "DISTINCT", "ALL", "COLLATE", "ESCAPE", "TO"}
_ARITH_BOUNDARY_SYMBOLS = {",", "(", ")", "=", "<", ">", "<=", ">=", "<>",
                           "!=", "<=>", ";", "||", "&", "|"}
# DIV/% 的操作数边界（+ - * / % || 亦为边界：优先级高于 DIV/%）。
_ARITH_DIV_BOUNDARY_SYMBOLS = _ARITH_BOUNDARY_SYMBOLS | {
    "+", "-", "*", "/", "%"}
# D-b 审查发现 1：FLOOR/CEIL/CEILING/ROUND/TRUNCATE/ABS 对 BIGINT/
# LARGEINT/整型文本输入保留精确整数（SQLite 内建在 > 2^53 时丢精度），
# 一律重命名到 DORIS_* 精确实现；SQRT/POW 仅文本实参时改写（其余走
# SQLite 内建，NULL 语义一致）。
_ARITH_ALWAYS_RENAME_FUNCTIONS = {"ABS", "ROUND", "FLOOR", "CEIL", "CEILING",
                                  "TRUNCATE", "MOD", "SIGN"}
_ARITH_TEXT_ARG_FUNCTIONS = {"SQRT", "POW"}
_ARITH_STRICT_INT = re.compile(r"[+-]?[0-9]+")
_ARITH_STRICT_FLOAT = re.compile(
    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _strict_string_number(text: str):
    """D-b D：字符串字面量的常量折叠解析（不允许前后空白；不接受
    inf/nan/十六进制/逗号/下划线/Unicode 数字/内部多段）。返回
    (form, sql_text)：form 为 'int'（整数字面量形式）或 'float'（其它
    可解析形式），无法解析为 None。"""
    if _ARITH_STRICT_INT.fullmatch(text):
        return "int", text
    if _ARITH_STRICT_FLOAT.fullmatch(text):
        return "float", text
    return None


def _arith_operand_end(tokens: list[_Token], start: int, *,
                       logical: bool) -> int:
    """右操作数结束下标（exclusive）：括号表达式/函数调用整体、普通词、
    小数（0.5）与前导符号。"""
    if start < len(tokens) and tokens[start].value == "(":
        depth = 0
        j = start
        while j < len(tokens):
            if tokens[j].value == "(":
                depth += 1
            elif tokens[j].value == ")":
                depth -= 1
                if depth == 0:
                    return j + 1
            j += 1
        return start
    if (start + 1 < len(tokens) and tokens[start].kind == "word"
            and tokens[start + 1].value == "("):
        depth = 0
        j = start + 1
        while j < len(tokens):
            if tokens[j].value == "(":
                depth += 1
            elif tokens[j].value == ")":
                depth -= 1
                if depth == 0:
                    return j + 1
            j += 1
        return start
    j = start
    if j < len(tokens) and tokens[j].kind == "symbol" \
            and tokens[j].value in {"+", "-"}:
        j += 1
    while j < len(tokens):
        token = tokens[j]
        if token.kind == "word" and token.value.upper() in _ARITH_BOUNDARY_WORDS:
            break
        if token.kind == "symbol" and token.value in _ARITH_BOUNDARY_SYMBOLS:
            break
        j += 1
    while j > start + 1 and tokens[j - 1].value == ".":
        j -= 2
    return j


def _arith_back_start(tokens: list[_Token], index: int, *,
                      logical: bool) -> int:
    """二元运算符（tokens[index]）左操作数的起始 token 下标。"""
    boundary_symbols = (_ARITH_BOUNDARY_SYMBOLS if logical
                        else _ARITH_DIV_BOUNDARY_SYMBOLS)
    j = index
    while j > 0:
        prev = tokens[j - 1]
        if prev.kind == "word" and prev.value.upper() in _ARITH_BOUNDARY_WORDS:
            break
        if prev.kind == "symbol" and prev.value in boundary_symbols:
            break
        j -= 1
    # 一元 +/- 并入操作数（仅当前一 token 为边界/起始：'-9223372036854775808
    # - 1' 的左操作数是含符号的字面量整体）。
    if (not logical and j > 0 and tokens[j - 1].kind == "symbol"
            and tokens[j - 1].value in {"+", "-"}
            and (j - 1 == 0
                 or tokens[j - 2].kind == "word"
                 and tokens[j - 2].value.upper() in _ARITH_BOUNDARY_WORDS
                 or tokens[j - 2].kind == "symbol"
                 and tokens[j - 2].value in {",", "(", "=", "<", ">",
                                             "<=", ">=", "<>", "!="})):
        j -= 1
    # 限定名前缀（db.t.col）并入操作数。
    while j > 1 and tokens[j - 1].value == ".":
        j -= 2
    return j


def _arith_forward_end(tokens: list[_Token], index: int, *,
                       logical: bool) -> int:
    """二元运算符右操作数的结束下标（exclusive）；index 为右操作数首
    token（紧随的 + - 视为一元符号并入）。"""
    boundary_symbols = (_ARITH_BOUNDARY_SYMBOLS if logical
                        else _ARITH_DIV_BOUNDARY_SYMBOLS)
    j = index
    if j < len(tokens) and tokens[j].kind == "symbol" \
            and tokens[j].value in {"+", "-"}:
        j += 1
    while j < len(tokens):
        token = tokens[j]
        if token.kind == "word" and token.value.upper() in _ARITH_BOUNDARY_WORDS:
            break
        if token.kind == "symbol" and token.value in boundary_symbols:
            break
        j += 1
    while j > index + 1 and tokens[j - 1].value == ".":
        j -= 2
    return j


def _arith_column_type(name: str, tables, aliases):
    """word token 对应列的声明类型（含限定名/别名）；未知为 None。"""
    parts = name.split(".")
    column = parts[-1].strip('`"')
    qualifier = parts[-2].strip('`"') if len(parts) > 1 else None
    record = aliases.get(qualifier.casefold()) if qualifier else None
    if record is not None:
        for entry in record.get("columns") or []:
            if entry.get("name") == column:
                return entry.get("type")
    for candidate in tables:
        if not isinstance(candidate, dict):
            continue
        for entry in candidate.get("columns") or []:
            if entry.get("name") == column:
                return entry.get("type")
    return None


def _arith_word_is_largeint_column(name: str, tables, aliases) -> bool:
    """word token 是否为 LARGEINT 列（含限定名/别名）。"""
    root = _arith_column_type(name, tables, aliases)
    return root is not None and _type_root(str(root)) == "LARGEINT"


def _arith_span_has_largeint_cast(tokens: list[_Token], start: int,
                                  end: int) -> bool:
    """D-b2 Z2：token 区间内是否含 CAST(… AS LARGEINT)（cast pass 先行，
    改写产物为 DORIS_CAST_LARGEINT(…)；产物是 LARGEINT 文本载体，F 函数
    须走 *_LI 精确变体）。"""
    for j in range(start, end):
        token = tokens[j]
        if token.kind != "word":
            continue
        upper = token.value.upper()
        if upper == "AS" and j + 1 < end and tokens[j + 1].kind == "word" \
                and _type_root(tokens[j + 1].value.upper()) == "LARGEINT":
            return True
        if upper.startswith("DORIS_CAST_LARGEINT"):
            return True
    return False


def _arith_decimal_literal_span(statement: str, tokens: list[_Token],
                                start: int, end: int) -> tuple[int, int] | None:
    """D-b2 Z2：从 start 起贪心取最长小数字面量 token run（词法会把
    9007199254740993.7 拆成 word '.' word、1.5E+3 拆成 word '.' word
    '+' word）；仅含 '.' 的十进制字面量才引号——指数型（1e0/1e30）是
    scale 0 的 DECIMAL 字面量族，浮点路径已输出精确展开（实测
    TRUNCATE(1e0, 1) -> '1'、FLOOR(1e30) -> 10^30 原样），引号会改变
    scale 语义。"""
    best = None
    for k in range(start, min(start + 6, end)):
        text = statement[tokens[start].start:tokens[k].end]
        if not _ARITH_STRICT_FLOAT.fullmatch(text):
            break
        if "." in text:
            best = (start, k)
    return best


def _arith_args_have_text(tokens: list[_Token], start: int, end: int,
                          tables, aliases, session, parameter_values,
                          param_prefix: list[int]) -> bool:
    """函数实参中是否含文本操作数（字符串字面量/字符串参数/文本列/?）。"""
    for index in range(start, end):
        token = tokens[index]
        if token.kind == "string":
            return True
        if token.kind == "symbol" and token.value == "?":
            if parameter_values is None:
                return True
            position = param_prefix[index]
            if position < len(parameter_values) and isinstance(
                    parameter_values[position], str):
                return True
        if token.kind == "word":
            located = _comparison_right_operand(
                tokens, index, "?", tables, aliases, session,
                parameter_values, param_prefix) if False else None
        # 文本列：单 token 列名按表/别名解析。
        if token.kind in {"word", "identifier"}:
            root = _arith_column_type(token.value, tables, aliases)
            if root is not None and _type_root(str(root)) in {
                    "CHAR", "VARCHAR", "STRING", "TEXT"}:
                return True
    return False


def _arith_operand_info(session, statement: str, tokens: list[_Token],
                        start: int, end: int, tables, aliases,
                        parameter_values, param_prefix: list[int]):
    """算术操作数分类：返回 (category, kind)。category ∈ {date, datetime,
    int, float, dec, text, num, li, bool, null, expr}。"""
    if start >= end:
        return ("expr", "expr")
    if end - start == 1:
        token = tokens[start]
        if token.kind == "string":
            return ("text", "string")
        if token.kind == "symbol" and token.value == "?":
            if parameter_values is not None \
                    and param_prefix[start] < len(parameter_values):
                value = parameter_values[param_prefix[start]]
                if isinstance(value, str):
                    return ("text", "param-str")
                if isinstance(value, (int, float)) \
                        and not isinstance(value, bool):
                    return ("num", "param-int")
                if value is None:
                    return ("null", "param-null")
            return ("num", "param-int")
        if token.kind == "word":
            upper = token.value.upper()
            if upper in {"TRUE", "FALSE"}:
                return ("num", "boolword")
            if upper in _ARITH_BOUNDARY_WORDS:
                return ("expr", "boundary")
            if upper == "INTERVAL":
                return ("expr", "boundary")
    # 用片段 + 哨兵右括号调用比较分类器（片段尾是算术运算符时不满足
    # 比较边界规则，因此隔离成子列表）。
    sub = list(tokens[start:end]) + [_Token("symbol", ")", 0, 0)]
    located = _comparison_right_operand(
        sub, 0, statement, tables, aliases, session,
        parameter_values, param_prefix[start:end + 1])
    if located is None or located[1] != end - start:
        return ("expr", "expr")
    operand = located[0]
    kind = operand["kind"]
    if kind == "column":
        root_upper = _type_root(operand["root"])
        # D-b E：DATE 与 DATETIME 的紧凑数不同（yyyymmdd vs
        # yyyymmddhhmmss），算术包裹需区分。
        if root_upper in {"DATE", "DATEV2"}:
            return ("date", "column")
        if root_upper in {"DATETIME", "DATETIMEV2", "TIMESTAMP",
                          "TIMESTAMPV2"}:
            return ("datetime", "column")
        if root_upper == "LARGEINT":
            # D-b2 实测：LARGEINT 列的 + - * % DIV 是精确 int128 语义
            # （li + 1 -> 9007199254740994、30 位 DIV 2 原样）；仅 `/` 走
            # DOUBLE（4503599627370496）。
            return ("li_col", "column")
        category = _comparison_type_category(operand["root"])
        return (category, "column")
    if kind == "number":
        text = statement[operand["start"]:operand["end"]]
        return ("dec" if any(ch in text for ch in ".eE") else "int",
                "number")
    if kind in {"param-int", "param-float"}:
        return ("num", kind)
    if kind == "param-str":
        return ("text", kind)
    if kind in {"null", "param-null"}:
        return ("null", kind)
    if kind == "boolword":
        return ("num", kind)
    return ("expr", kind)


def _rewrite_arithmetic(session: DorisSession, statement: str, *,
                        parameters: Sequence | None = None,
                        context=None) -> str:
    """D-b4：算术运算的结构化改写（按 Doris 优先级解析表达式树后定点改写）。

    解析器把算术/布尔表达式按真实 Doris 优先级（一元 - + > * / % DIV >
    + - > 比较 > NOT > AND > ||/OR/XOR，左结合）解析成带类型的表达式树，
    每个节点推断结果类型（整数族/LARGEINT/DECIMAL 字面量/浮点/文本/日期/
    DATETIME/NULL/参数实际类型/函数与聚合结果类型/CASE、IF、子查询结果
    类型），再自底向上只拼接需要改动的子树：

    - `/` -> DORIS_DIVIDE（整数相除得 DOUBLE、除零/文本不可解析 NULL；
      DECIMAL 字面量族两侧均为字面量时保持 SQLite 现状——范围外）；两侧
      含 DECIMAL 类型函数结果时走 DORIS_DEC_DIVIDE 精确小数文本。
    - `%`/DIV -> DORIS_MOD/DORIS_DIV（LARGEINT 语义走 DORIS_LI_*）。
    - 含整数列/int64 语义操作数的 + - * 按 64 位回绕（DORIS_INT_*）；
      LARGEINT 语义精确（DORIS_LI_*）。
    - DATE/DATETIME 操作数进算术/数值函数/聚合按紧凑整数
      （DORIS_DATE_TO_NUMBER/DORIS_DATETIME_TO_NUMBER 包裹）。
    - 文本列/运行时文本参与 + - * 用 DORIS_DBL_*（NaN/Infinity 文本载体
      按 IEEE 传播）；字符串字面量直接作为操作数按 FE 常量折叠（可解析
      折叠为数值 token、不可解析报 1105）；字符串参数折叠规则不变
      （DORIS_FOLD_PARAM*，`?` 数量与次序不变）。
    - SUM 按实参类型选择 DORIS_WRAP_SUM（BIGINT/INT 回绕）/
      DORIS_INT_SUM（LARGEINT 精确）/DORIS_DBL_*（浮点）；AVG -> DOUBLE。
    - `||` 为三值逻辑或（DORIS_BOOL_OR），两侧任意形状。
    - IF() 注册后参与类型推断；投影列标签、注释、字符串内容保持原文；
      单遍线性扫描（S11），运算符链不重复分词。改写期目录查询超时按
      3024 上抛（与真实 Doris 超时一致）。"""
    parameter_values = tuple(parameters) if parameters is not None else None
    try:
        return _rewrite_arithmetic_impl(session, statement, parameter_values,
                                        context)
    except (sqlite3.OperationalError, DorisError) as exc:
        # 改写期的目录查询受执行超时进度处理器约束：超时中断可能已由
        # 目录层包装为 DorisError(1105)，统一还原为 3024 超时语义。
        if "interrupted" in str(exc).lower():
            raise DorisError("查询超过时间限制", code=3024,
                             sqlstate="HY000") from None
        raise


# ---------------------------------------------------------------------------
# D-b4 结构化算术改写引擎：token 流 -> 表达式树 -> 定点改写。
# ---------------------------------------------------------------------------

# 表达式解析的结构边界词（出现即结束当前表达式；运算符词不在其中）。
_A2_STRUCTURAL_WORDS = frozenset({
    "SELECT", "FROM", "WHERE", "GROUP", "ORDER", "BY", "LIMIT", "OFFSET",
    "HAVING", "AS", "ON", "USING", "JOIN", "INNER", "LEFT", "RIGHT", "FULL",
    "OUTER", "CROSS", "NATURAL", "UNION", "EXCEPT", "INTERSECT", "SET",
    "VALUES", "INTO", "DISTINCT", "ALL", "ASC", "DESC", "WHEN", "THEN",
    "ELSE", "END", "QUALIFY", "WINDOW", "PARTITION", "ROWS", "RANGE",
    "COLLATE", "ESCAPE", "TO", "INTERVAL", "DUPLICATE", "DISTRIBUTED",
    "PROPERTIES", "WITH", "FETCH", "SIBLINGS", "CURRENT", "PRECEDING",
    "FOLLOWING", "UNBOUNDED", "KEYS", "MATCH", "AGAINST", "FOR", "LOCK",
    "NULL", "TRUE", "FALSE", "CASE", "EXISTS", "NOT", "IS", "LIKE", "IN",
    "BETWEEN", "REGEXP", "RLIKE", "DIV", "XOR", "AND", "OR",
})
# 一元正负号能出现的（前驱）token 值：前驱为操作数时 +/- 是二元运算符。
_A2_PREFIX_BEFORE_SYMBOLS = frozenset({
    "(", ",", "=", "<", ">", "<=", ">=", "<>", "!=", "<=>", ";", "*", "/",
    "%", "|", "&", "+", "-",
})
_A2_PREFIX_BEFORE_WORDS = frozenset({
    "WHERE", "AND", "OR", "XOR", "NOT", "WHEN", "THEN", "ELSE", "SELECT",
    "BY", "HAVING", "ON", "SET", "RETURNING", "LIKE", "IS", "IN",
    "BETWEEN",
})
_A2_COMPARISON_SYMBOLS = frozenset({
    "=", "<", ">", "<=", ">=", "<>", "!=", "<=>",
})
_A2_DATE_UNIT_TIME_UNITS = frozenset({
    "HOUR", "MINUTE", "SECOND", "MICROSECOND",
})
_A2_CAST_PRODUCTS = {
    # CAST 改写产物（算术改写先行运行）-> 结果类型。
    "DORIS_CAST_INT": "int",
    "DORIS_CAST_LARGEINT": "li",
    "DORIS_CAST_DECIMAL": "dec",
    "DORIS_CAST_BOOL": "bool",
    "DORIS_DATE_OF_TEXT": "date",
    "DORIS_TO_DATE_V": "date",
    "DORIS_TO_DATE": "date",
    "DORIS_INT_TO_DATE": "date",
    "DORIS_TO_DATETIME": "datetime",
    "DORIS_INT_TO_DATETIME": "datetime",
    "DORIS_CURRENT_DATE": "date",
    "DORIS_CURRENT_TIMESTAMP": "datetime",
    "NOW": "datetime",
    "CURDATE": "date",
    "CURRENT_DATE": "date",
    "CURRENT_TIMESTAMP": "datetime",
    "LOCALTIMESTAMP": "datetime",
    "DORIS_CURRENT_TIME": "text",
    "DORIS_TO_DOUBLE": "float",
    "DORIS_TO_DOUBLE_CAST": "float",
    "DORIS_TO_FLOAT": "float",
    "DORIS_TO_FLOAT_CAST": "float",
    "DORIS_TO_CHAR_ANY": "text",
    "DORIS_TO_TEXT": "text",
    "DORIS_NUM": "float",
    "DORIS_DIVIDE": "float",
    "DORIS_MOD": "num",
    "DORIS_DIV": "num",
    "DORIS_DEC_DIVIDE": "dec",
    "DORIS_DBL_ADD": "float",
    "DORIS_DBL_SUB": "float",
    "DORIS_DBL_MUL": "float",
    "DORIS_FOLD_PARAM": "int",
    "DORIS_FOLD_PARAM_D": "float",
    "DATEDIFF": "int",
    "LENGTH": "int",
    "CHAR_LENGTH": "int",
}
_A2_NUMERIC_RENAME = {
    # 数值函数：一律改名到 DORIS_*（实参为日期/DATETIME 时包 TO_NUMBER）。
    # DORIS_ABS/DORIS_ROUND/DORIS_TRUNCATE/DORIS_SIGN/DORIS_MOD 为改写产物
    # 在 EXECUTE 期重改写时的入口（幂等改名）。
    "ABS", "SIGN", "MOD", "ROUND", "FLOOR", "CEIL", "CEILING", "TRUNCATE",
    "DORIS_ABS", "DORIS_SIGN", "DORIS_ROUND", "DORIS_FLOOR", "DORIS_CEIL",
    "DORIS_CEILING", "DORIS_TRUNCATE",
}
_A2_MATH_TEXT_RENAME = {"SQRT", "POW", "LOG", "LN", "EXP"}
_A2_TEXT_RESULT_FUNCTIONS = frozenset({
    "CONCAT", "CONCAT_WS", "LOWER", "LCASE", "UPPER", "UCASE", "TRIM",
    "LTRIM", "RTRIM", "REPLACE", "SUBSTRING", "SUBSTR", "MID", "LEFT",
    "RIGHT", "REVERSE", "LPAD", "RPAD", "REPEAT",
})


class _A2Type:
    """表达式节点类型：cat ∈ {int, li, dec, float, text, date, datetime,
    bool, null, pstr, pint, pfloat, pnull, num, unknown}；scale 用于
    DECIMAL 文本 scale；const 标记常量字符串字面量；wrap64 标记按 64 位
    回绕语义的整数表达式（整数列/CAST BIGINT 产物/整数聚合/DORIS_INT_*
    产物/|字面量| >= 2^62）。"""

    __slots__ = ("cat", "scale", "const", "wrap64")

    def __init__(self, cat, scale=None, const=False, wrap64=False):
        self.cat = cat
        self.scale = scale
        self.const = const
        self.wrap64 = wrap64


_A2_INT_CATS = frozenset({"int", "bool", "pint", "num"})
_A2_TEXT_CATS = frozenset({"text", "pstr"})
_A2_NULL_CATS = frozenset({"null", "pnull"})
_A2_FLOAT_CATS = frozenset({"float", "pfloat"})


class _A2Node:
    __slots__ = ("kind", "op", "start", "end", "children", "text", "dtype",
                 "args_raw", "name", "unit", "changed", "role")

    def __init__(self, kind, start, end, text, *, op=None, children=None,
                 name=None, args_raw=None, unit=None, role=None):
        self.kind = kind
        self.op = op
        self.start = start
        self.end = end
        self.text = text
        self.children = children or []
        self.name = name
        self.args_raw = args_raw
        self.unit = unit
        self.dtype = None
        self.changed = False
        self.role = role


class _A2Context:
    __slots__ = ("session", "statement", "tokens", "tables", "aliases",
                 "parameter_values", "param_prefix", "pending", "depth")

    def __init__(self, session, statement, tokens, tables, aliases,
                 parameter_values, param_prefix):
        self.session = session
        self.statement = statement
        self.tokens = tokens
        self.tables = tables
        self.aliases = aliases
        self.parameter_values = parameter_values
        self.param_prefix = param_prefix
        self.pending = []
        self.depth = 0


def _a2_token_text(ctx, start, end):
    """token 区间原文（含中间空白/注释原样）。"""
    tokens = ctx.tokens
    if start >= end:
        return ""
    return ctx.statement[tokens[start].start:tokens[end - 1].end]


def _a2_word(ctx, index):
    token = ctx.tokens[index]
    return token.value.upper() if token.kind == "word" else ""


def _a2_is_expression_start(ctx, index, end):
    """token 是否能开启一个表达式（前缀位置判断含一元 +/-）。"""
    tokens = ctx.tokens
    token = tokens[index]
    if token.kind == "string":
        return True
    if token.kind == "symbol":
        if token.value in {"?", "("}:
            return True
        if token.value == "." and index + 1 < end \
                and tokens[index + 1].kind == "word" \
                and tokens[index + 1].value[:1].isdigit():
            return True
        if token.value in {"+", "-"}:
            if index == 0:
                return True
            prev = tokens[index - 1]
            if prev.kind == "symbol":
                return prev.value in _A2_PREFIX_BEFORE_SYMBOLS
            if prev.kind == "word":
                return prev.value.upper() in _A2_PREFIX_BEFORE_WORDS
            return False
        return False
    if token.kind in {"word", "identifier"}:
        value = token.value
        if value[:1].isdigit():
            return True
        upper = value.upper()
        if upper in _A2_STRUCTURAL_WORDS:
            return upper in {"NULL", "TRUE", "FALSE", "CASE", "NOT",
                             "EXISTS"}
        return True
    return False


_A2_BIN_PREC = {
    "| |": 0, "OR": 0, "XOR": 0, "AND": 1, "NOT_": 2,
    "=": 3, "<": 3, ">": 3, "<=": 3, ">=": 3, "<>": 3, "!=": 3, "<=>": 3,
    "IS": 3, "LIKE": 3, "IN": 3, "BETWEEN": 3, "REGEXP": 3, "RLIKE": 3,
    "+": 4, "-": 4, "*": 5, "/": 5, "%": 5, "DIV": 5, "MOD": 5,
}


def _a2_parse_expression(ctx, index, end, min_prec):
    """优先级爬升：返回 (node, next_index)。min_prec 之上的二元运算符
    全部吸收进当前表达式（左结合；右操作数按 prec+1 解析）。"""
    node, cursor = _a2_parse_unary(ctx, index, end)
    if node is None:
        return None, index
    while cursor < end:
        token = ctx.tokens[cursor]
        op = None
        if token.kind == "symbol":
            if token.value == "|" and cursor + 1 < end \
                    and ctx.tokens[cursor + 1].value == "|":
                op = "| |"
            elif token.value in {"+", "-", "*", "/", "%"}:
                op = token.value
            elif token.value in _A2_COMPARISON_SYMBOLS:
                op = token.value
        elif token.kind == "word":
            upper = token.value.upper()
            if upper in {"AND", "OR", "XOR", "DIV", "MOD", "LIKE", "IN",
                         "REGEXP", "RLIKE"}:
                op = upper
            elif upper == "IS":
                op = "IS"
            elif upper == "BETWEEN":
                op = "BETWEEN"
            elif upper == "NOT" and cursor + 1 < end \
                    and _a2_word(ctx, cursor + 1) in {
                        "LIKE", "IN", "BETWEEN", "REGEXP", "RLIKE"}:
                op = "NOT_"
        if op is None or _A2_BIN_PREC[op] < min_prec:
            break
        # 特殊比较形式：整体作为一个节点（操作数子表达式仍被解析改写）。
        if op in {"IS", "LIKE", "IN", "BETWEEN", "NOT_", "REGEXP",
                  "RLIKE"}:
            special = _a2_parse_special_comparison(ctx, node, cursor, end)
            if special is None:
                break
            node, cursor = special
            continue
        right, cursor = _a2_parse_expression(
            ctx, cursor + (2 if op == "| |" else 1), end,
            _A2_BIN_PREC[op] + 1)
        if right is None:
            break
        node = _A2Node("binary", node.start, cursor,
                       _a2_token_text(ctx, node.start, cursor), op=op,
                       children=[node, right])
    return node, cursor


def _a2_parse_unary(ctx, index, end):
    tokens = ctx.tokens
    token = tokens[index]
    if token.kind == "word" and token.value.upper() == "NOT":
        operand, cursor = _a2_parse_expression(ctx, index + 1, end, 2)
        if operand is None:
            return None, index
        node = _A2Node("unary", index, cursor,
                       _a2_token_text(ctx, index, cursor), op="NOT",
                       children=[operand])
        return node, cursor
    if token.kind == "symbol" and token.value in {"+", "-"}:
        operand, cursor = _a2_parse_expression(ctx, index + 1, end, 6)
        if operand is None:
            return None, index
        node = _A2Node("unary", index, cursor,
                       _a2_token_text(ctx, index, cursor), op=token.value,
                       children=[operand])
        return node, cursor
    return _a2_parse_primary(ctx, index, end)


def _a2_parse_special_comparison(ctx, left, index, end):
    """IS [NOT] NULL / [NOT] LIKE / [NOT] IN / [NOT] BETWEEN / REGEXP：
    节点整体不参与算术改写，操作数子表达式已被解析。"""
    tokens = ctx.tokens
    upper = _a2_word(ctx, index)
    cursor = index + 1
    if upper == "IS":
        if cursor < end and _a2_word(ctx, cursor) == "NOT":
            cursor += 1
        if cursor >= end or _a2_word(ctx, cursor) not in {"NULL", "TRUE",
                                                          "FALSE"}:
            return None
        cursor += 1
    elif upper == "NOT_":
        upper = _a2_word(ctx, cursor + 1)
        cursor += 2
        if upper in {"LIKE", "REGEXP", "RLIKE"}:
            operand, cursor = _a2_parse_expression(ctx, cursor, end, 4)
            if operand is None:
                return None
        elif upper == "IN":
            located = _a2_parse_in_tail(ctx, cursor, end)
            if located is None:
                return None
            cursor = located
        elif upper == "BETWEEN":
            low, cursor = _a2_parse_expression(ctx, cursor, end, 4)
            if low is None or cursor >= end \
                    or _a2_word(ctx, cursor) != "AND":
                return None
            high, cursor = _a2_parse_expression(ctx, cursor + 1, end, 4)
            if high is None:
                return None
        else:
            return None
    elif upper == "LIKE" or upper == "REGEXP" or upper == "RLIKE":
        operand, cursor = _a2_parse_expression(ctx, cursor, end, 4)
        if operand is None:
            return None
    elif upper == "IN":
        located = _a2_parse_in_tail(ctx, cursor, end)
        if located is None:
            return None
        cursor = located
    elif upper == "BETWEEN":
        low, cursor = _a2_parse_expression(ctx, cursor, end, 4)
        if low is None or cursor >= end or _a2_word(ctx, cursor) != "AND":
            return None
        high, cursor = _a2_parse_expression(ctx, cursor + 1, end, 4)
        if high is None:
            return None
    else:
        return None
    node = _A2Node("cmp", left.start, cursor,
                   _a2_token_text(ctx, left.start, cursor), op=upper,
                   children=[left])
    return node, cursor


def _a2_parse_in_tail(ctx, index, end):
    """IN (...)：列表/子查询整体保留，内层排队扫描。"""
    tokens = ctx.tokens
    if index >= end or tokens[index].value != "(":
        return None
    close = _a2_matching_paren_at(ctx, index, end)
    if close is None:
        return None
    if _a2_word(ctx, index + 1) in {"SELECT", "WITH"}:
        ctx.pending.append((index + 1, close))
    return close + 1


_A2_INT_ROOTS = frozenset({
    "TINYINT", "SMALLINT", "INT", "INTEGER", "BIGINT", "INT1", "INT2",
    "INT4", "INT8", "YEAR",
})


def _a2_number_type(text):
    """数字字面量类型：整数形式 -> int（|v| >= 2^62 标记回绕语义；|v| >=
    2^63 超出 BIGINT，真实 Doris 按 LARGEINT 精确语义——D-b5 g13 实测
    123456789012345678901234567890 + 1 -> …891）；其它（含 . 或 e）->
    DECIMAL 字面量族（scale = 小数位）。"""
    stripped = text.strip()
    if "_" in stripped:
        return _A2Type("unknown")
    if _ARITH_STRICT_INT.fullmatch(stripped):
        try:
            magnitude = abs(int(stripped))
        except ValueError:
            magnitude = 0
        if magnitude >= 2 ** 63:
            return _A2Type("li")
        return _A2Type("int", wrap64=magnitude >= 2 ** 62)
    if _ARITH_STRICT_FLOAT.fullmatch(stripped):
        try:
            magnitude = Decimal(stripped).copy_abs().adjusted()
        except Exception:
            magnitude = 0
        if magnitude >= 38:
            # 超出 DECIMAL(38) 的字面量按 DOUBLE 语义（Doris 溢出转浮点，
            # g12：1e308 * 10 -> Infinity、* 0 -> NaN——SQLite 原生算术对
            # inf * 0 返回 NULL，须走 DORIS_DBL_* 载体）。
            return _A2Type("float")
        dot = stripped.find(".")
        if dot < 0:
            scale = 0
        else:
            scale = 0
            for ch in stripped[dot + 1:]:
                if ch.isdigit():
                    scale += 1
                else:
                    break
        return _A2Type("dec", scale=scale)
    return _A2Type("unknown")


def _a2_column_type(ctx, name):
    root = _arith_column_type(name, ctx.tables, ctx.aliases)
    if root is None:
        return _A2Type("unknown")
    upper = _type_root(str(root)).upper()
    if upper in _A2_INT_ROOTS:
        return _A2Type("int", wrap64=True)
    if upper == "LARGEINT":
        return _A2Type("li")
    if upper in {"DECIMAL", "DECIMALV2", "DECIMALV3"}:
        scale = None
        located = re.search(r"\(\s*(\d+)\s*,\s*(\d+)\s*\)", str(root))
        if located:
            scale = int(located.group(2))
        return _A2Type("dec", scale=scale)
    if upper in {"FLOAT", "DOUBLE", "REAL"}:
        return _A2Type("float")
    if upper in {"CHAR", "VARCHAR", "STRING", "TEXT"}:
        return _A2Type("text")
    if upper in {"DATE", "DATEV2"}:
        return _A2Type("date")
    if upper in {"DATETIME", "DATETIMEV2", "TIMESTAMP", "TIMESTAMPV2"}:
        return _A2Type("datetime")
    if upper in {"BOOL", "BOOLEAN"}:
        return _A2Type("bool", wrap64=True)
    return _A2Type("unknown")


def _a2_param_type(ctx, index):
    if ctx.parameter_values is None:
        return _A2Type("pint", wrap64=True)
    position = ctx.param_prefix[index]
    if position >= len(ctx.parameter_values):
        return _A2Type("pint", wrap64=True)
    value = ctx.parameter_values[position]
    if isinstance(value, bool):
        return _A2Type("bool", wrap64=True)
    if isinstance(value, str):
        return _A2Type("pstr")
    if isinstance(value, bytes):
        return _A2Type("pstr")
    if isinstance(value, int):
        return _A2Type("pint", wrap64=True)
    if isinstance(value, float):
        return _A2Type("pfloat")
    if value is None:
        return _A2Type("pnull")
    return _A2Type("unknown")


def _re_fullmatch_decimal(text):
    """十进制形式（无指数，无空白）：'1.5'/'7' -> True；'1e2'/' 7 ' ->
    False。供 ROUND(?) 的 DECIMAL(38,0)/DOUBLE 语义分派。"""
    import re as _re
    return bool(_re.fullmatch(r"[+-]?\d+(\.\d*)?", text))


def cat_arg_wrap64(dtype):
    return bool(dtype is not None and getattr(dtype, "wrap64", False))


def _a2_merge_types(dtypes):
    """CASE/IF/COALESCE 的公共类型（实测 Doris 合并规则的矩阵子集）。"""
    present = []
    for dtype in dtypes:
        if dtype is None or dtype.cat in _A2_NULL_CATS:
            continue
        if dtype.cat not in present:
            present.append(dtype.cat)
    if not present:
        return _A2Type("null")
    if len(present) == 1:
        cat = present[0]
        for dtype in dtypes:
            if dtype is not None and dtype.cat == cat:
                return _A2Type(cat, scale=dtype.scale, const=False,
                               wrap64=dtype.wrap64)
    if any(cat in _A2_TEXT_CATS or cat == "unknown" for cat in present):
        return _A2Type("text")
    if "datetime" in present and any(cat in {"date", "datetime"}
                                     for cat in present):
        return _A2Type("datetime")
    if "date" in present:
        return _A2Type("date")
    if any(cat in _A2_FLOAT_CATS for cat in present):
        return _A2Type("float")
    if "dec" in present:
        scale = max((dtype.scale or 0) for dtype in dtypes
                    if dtype is not None and dtype.cat == "dec")
        return _A2Type("dec", scale=scale)
    if "li" in present:
        return _A2Type("li")
    if all(cat in _A2_INT_CATS for cat in present):
        return _A2Type("int", wrap64=any(dtype.wrap64 for dtype in dtypes
                                         if dtype is not None))
    return _A2Type("unknown")


def _a2_fold_const_string(ctx, text):
    """字符串字面量直接作为操作数（FE 常量折叠）：整数字面量形式按整数
    token、其它可解析形式按浮点 token、Unicode 数字折叠 NULL、不可解析
    报 1105（消息与真实一致）。"""
    inner = text
    if inner.startswith("'") and inner.endswith("'") and len(inner) >= 2:
        inner = inner[1:-1]
    if any((not ch.isascii()) and ch.isdigit() for ch in inner):
        return "NULL"
    parsed = _strict_string_number(inner)
    if parsed is None:
        raise DorisError(
            # x1 实测：报错消息里的字面量为去转义形态（'a''b' 消息为
            # `string literal 'a'b' cannot be cast to double`）。
            f"string literal '{inner.replace(chr(39) * 2, chr(39))}'"
            f" cannot be cast to double",
            code=1105, sqlstate="HY000")
    return parsed[1]


def _a2_unwrap(child):
    """穿透分组节点（(expr)）取内层节点。"""
    seen = 0
    while child is not None and child.kind == "group" and child.children:
        child = child.children[0]
        seen += 1
        if seen > 32:
            break
    return child


def _a2_const_operand_source(ctx, child, text):
    """常量文本操作数的折叠输入原文：标量子查询取内层首投影字符串
    字面量原文（P3：FE 折叠成字面量，(SELECT 'abc') + 1 报 1105、
    (SELECT '3') + 1 -> 4）。"""
    if child is not None and child.kind == "sub":
        tokens = ctx.tokens
        for probe in range(child.start + 1, child.end - 1):
            token = tokens[probe]
            if token.kind == "string":
                return ctx.statement[token.start:token.end]
        return None
    return text


def _a2_value_fold_text(value, token_text, force_double=False):
    """字符串值的算术折叠（D-b3 Y1 语义）：返回 (folded_text, mode)。
    不可解析报 1105（EXECUTE 期）。token_text 为占位载体原文（`?` 或
    标量子查询整体——x2 实测 (SELECT ?) 绑定字符串按 FE 常量折叠参与
    算术，占位符在子查询内原样保留，数量与次序不变）。"""
    if isinstance(value, str):
        if any((not ch.isascii()) and ch.isdigit() for ch in value):
            # D-b3 实测：'١' 绑定 → 运行时 NULL；`?` 占位保持，由
            # DORIS_FOLD_PARAM_D 运行时返回 NULL。
            return f"DORIS_FOLD_PARAM_D({token_text}, 0)", "double"
        if not force_double and _ARITH_STRICT_INT.fullmatch(value):
            return f"DORIS_FOLD_PARAM({token_text}, 1)", "int"
        if _strict_string_number(value) is None:
            raise DorisError(
                f"string literal '{value}' cannot be cast to double",
                code=1105, sqlstate="HY000")
        return f"DORIS_FOLD_PARAM_D({token_text}, 0)", "double"
    return token_text, "double"


def _a2_param_fold(ctx, index, *, force_double=False):
    """字符串参数的算术折叠（D-b3 Y1 语义）：返回 (folded_token, mode)，
    mode ∈ {'int','double'}；不可解析报 1105（EXECUTE 期）。
    force_double：对侧不是整数字面量时字符串参数按 DOUBLE 折叠
    （P1-5 实测 MOD(?, ABS(?)) 绑 ['7','3'] -> 1.0）。"""
    position = ctx.param_prefix[index]
    value = ctx.parameter_values[position] \
        if position < len(ctx.parameter_values) else None
    return _a2_value_fold_text(value, ctx.tokens[index].value, force_double)


def _a2_assemble(ctx, node, pieces):
    """按 token 区间拼装：pieces = [(child, child_text)]；无子改动时保持
    原片段原文（S10 最小拼接）。间隙用字符位置切（token 间空白原样）。"""
    if not any(child.changed for child, _text in pieces):
        return node.text
    tokens = ctx.tokens
    statement = ctx.statement
    parts = []
    cursor = node.start
    for child, child_text in pieces:
        if child.start > cursor:
            start_char = tokens[cursor - 1].end if cursor > node.start \
                else tokens[node.start].start
            parts.append(statement[start_char:tokens[child.start].start])
        parts.append(child_text)
        cursor = child.end
    if cursor < node.end:
        start_char = tokens[cursor - 1].end if cursor > node.start \
            else tokens[node.start].start
        parts.append(statement[start_char:tokens[node.end - 1].end])
    return "".join(parts)


def _a2_wrap_date(ctx, text, dtype):
    """DATE/DATETIME 操作数 -> 紧凑整数（yyyymmdd / yyyymmddhhmmss）。"""
    if dtype.cat == "date":
        return f"DORIS_DATE_TO_NUMBER(({text}))"
    if dtype.cat == "datetime":
        return f"DORIS_DATETIME_TO_NUMBER(({text}))"
    return text


def _a2_is_int_like(dtype):
    return dtype is not None and (dtype.cat in _A2_INT_CATS
                                  or dtype.cat == "li")


def _a2_li_literal_text(kind, text, dtype):
    """LARGEINT 精确语义的数字字面量实参文本（D-b5 g13）：SQLite 把
    >2^53 的整数字面量转 REAL 丢精度——li 字面量按字符串传给 DORIS_LI_*。
    列/表达式/已是字符串载体的操作数原样返回。"""
    if kind == "num" and dtype is not None and dtype.cat == "li":
        stripped = text.strip()
        if not stripped.startswith("'"):
            return "'" + stripped + "'"
    return text


def _a2_node_prec(node):
    """节点的结合强度（用于分组括号的最小化，D-b5 P1-A）。"""
    seen = node
    hops = 0
    while seen is not None and seen.kind == "group" and seen.children:
        seen = seen.children[0]
        hops += 1
        if hops > 64:
            return 99
    if seen is None:
        return 99
    if seen.kind == "binary":
        return _A2_BIN_PREC.get(seen.op, 99)
    if seen.kind == "unary" and seen.op == "NOT":
        return 2
    if seen.kind == "unary":
        return 6
    return 99


def _a2_unwrap_groups(node):
    seen = node
    hops = 0
    while seen is not None and seen.kind == "group" and seen.children:
        seen = seen.children[0]
        hops += 1
        if hops > 64:
            break
    return seen


def _a2_rpn_arg(part):
    return f"'{part}'" if part in {"+", "-", "*"} else part


def _a2_rpn_parts(ctx, node):
    """± / * 子树的后序（RPN）参数片段；含参数/日期/LARGEINT/字符串
    常量成分返回 None（走逐对路径：折叠 1105、FOLD 占位、日期紧凑数、
    LARGEINT 精确语义由逐对路径精确承载）。返回 (parts, any_float)。"""
    cur = _a2_unwrap_groups(node)
    if cur is None or not isinstance(cur, _A2Node):
        return None
    if cur.kind == "binary" and cur.op in {"+", "-", "*"}:
        left = _a2_rpn_parts(ctx, cur.children[0])
        if left is None:
            return None
        right = _a2_rpn_parts(ctx, cur.children[1])
        if right is None:
            return None
        return (left[0] + right[0] + [cur.op], left[1] or right[1])
    if cur.kind == "param":
        return None
    text, dtype = _a2_build(ctx, node, min_prec=6)
    cat = dtype.cat if dtype is not None else "unknown"
    if cat in {"date", "datetime", "li", "pstr", "dec"}:
        # D-b5 五：DECIMAL 载体不进 DOUBLE RPN 折叠——SQLite 原生算术
        # 的 REAL 文本保留 scale（IF(1 = 1, 7, 1.5) + 0 -> '7.0'、
        # 7.4 - 0.4 -> '7.0'，与真实 Doris DECIMAL 文本一致）；dec 成分
        # 走逐对路径。
        return None
    if cat == "text" and dtype.const:
        # 字符串字面量/常量标量子查询：直接操作数的 FE 折叠（1105）
        # 由逐对路径抛出（g8 实测）。
        return None
    return ([text], cat in {"float", "text", "num"})


def _a2_flat_carrier(ctx, node):
    """± / * 子树的扁平 RPN 载体（D-b5 P1-A，g14 实测）。

    整棵子树折叠为一个后序载体（每层只占 1 深度）；leaves > 120 时按
    完整后序子树边界线性分段，后段以「前段载体值」为首参接续（栈机
    语义不变）。返回 (text, dtype) 或 None。"""
    parts = _a2_rpn_parts(ctx, node)
    if parts is None:
        return None
    segs, any_float = parts
    fn = "DORIS_DBL_RPN" if any_float else "DORIS_INT_RPN"
    dtype = _A2Type("float" if any_float else "int", wrap64=not any_float)
    if len(segs) <= 120:
        return (f"{fn}({', '.join(_a2_rpn_arg(p) for p in segs)})", dtype)
    # 项级切分：最外层 spine 的每个项独立 RPN 载体（每项 ≤ 100 leaves；
    # 超预算子项递归切分），按 ≤ 40 项分批用 ADDN 组合（嵌套深度=批数；
    # '-' 项以 0 项 '-' 后缀取负，mod 2^64 与减法同构）。
    top = _a2_unwrap_groups(node)
    op = top.op if top is not None else "+"
    terms = []
    cur_node = node
    plus_minus = op in {"+", "-"}
    batch_wrapper = ("DORIS_DBL_ADDN" if any_float else "DORIS_INT_ADDN") \
        if plus_minus else ("DORIS_DBL_MULN" if any_float else "DORIS_INT_MULN")
    while True:
        cur_node = _a2_unwrap_groups(cur_node)
        if not (isinstance(cur_node, _A2Node) and cur_node.kind == "binary"):
            break
        if plus_minus:
            if cur_node.op not in {"+", "-"}:
                break
        elif cur_node.op != "*":
            break
        terms.append((cur_node.children[1], cur_node.op == "-"))
        cur_node = cur_node.children[0]
    terms.append((cur_node, False))
    terms.reverse()
    # 注意：batch_wrapper 在上面已按 spine 的运算符选定（± 项用 ADDN、
    # 纯 * 项用 MULN）——这里不能再覆盖成 ADDN，否则 * spine 的项被
    # 加法合并（g14 实测：(x*2-1) 递归 ≥ 31 层丢 2 个乘法，静态值错）。
    carriers = []
    batch = []
    for child, negated in terms:
        if child.kind == "param":
            return None
        child_parts = _a2_rpn_parts(ctx, child)
        if child_parts is None:
            text, dtype_child = _a2_build(ctx, child, min_prec=6)
            cat = dtype_child.cat if dtype_child is not None else "unknown"
            if cat in {"date", "datetime", "li", "pstr"}:
                return None
            tp = [text]
        else:
            tp = child_parts[0]
            if len(tp) > 100:
                sub = _a2_flat_carrier(ctx, child)
                if sub is None:
                    return None
                tp = [sub[0]]
        if negated:
            tp = ["0"] + tp + ["-"]
        batch.append(f"{fn}({', '.join(_a2_rpn_arg(p) for p in tp)})")
        if len(batch) >= 40:
            carriers.append(f"{batch_wrapper}({', '.join(batch)})")
            batch = []
    if batch:
        carriers.append(f"{batch_wrapper}({', '.join(batch)})")
    if len(carriers) == 1:
        return (carriers[0], dtype)
    outer = batch_wrapper
    return (f"{outer}({', '.join(carriers)})", dtype)


def _a2_try_flatten_addsub(ctx, node, min_prec):
    """D-b5 P1-A：± / * 子树的扁平 RPN 载体（g14 实测——逐对
    DORIS_INT_ADD/MUL 嵌套会把改写产物撑爆 SQLite 解析栈；真实 Doris
    对 32 层带运算括号与 300 运算符扁平混合链全部可执行）。

    整棵子树折叠为一个后序栈机载体 DORIS_DBL_RPN：int-int 走 64 位
    回绕（与逐对 DORIS_INT_ADD 同构）、任一浮点/文本按 _coerce_double
    解析并以 _doris_dbl_binary 语义出栈（'NaN'/'±Infinity' 文本规范化、
    NULL 传播——与逐对 DORIS_DBL_* 同构）。leaves > 120 时线性分段，
    后段以「前段载体值」为首参接续（栈机语义不变）。参数/日期/
    LARGEINT/字符串常量成分返回 None 走逐对路径（1105 折叠、FOLD
    占位等语义不变）。"""
    op = node.op
    if op not in {"+", "-", "*"}:
        return None
    carrier = _a2_flat_carrier(ctx, node)
    if carrier is None:
        return None
    node.changed = True
    return carrier


def _a2_binary_numeric(ctx, node, ltext, ltype, rtext, rtype):
    """算术二元节点（+ - * / % DIV）的类型化改写。"""
    op = node.op
    if op == "MOD":
        # P1-6：`mod` 关键字与 `%` 同语义（大小写无关，实测 7 mod 3 -> 1）。
        op = "%"
        node.op = "%"
    lcat, rcat = ltype.cat, rtype.cat
    lkind, rkind = node.args_raw[:2] if node.args_raw else ("raw", "raw")
    lstart, rstart = (node.args_raw[2:4] if node.args_raw
                      and len(node.args_raw) >= 4 else (None, None))

    # 1. 日期/时间操作数：按紧凑整数运算。
    if lcat in {"date", "datetime"} or rcat in {"date", "datetime"}:
        left = _a2_wrap_date(ctx, ltext, ltype) if lcat in {"date", "datetime"} \
            else ltext
        right = _a2_wrap_date(ctx, rtext, rtype) if rcat in {"date", "datetime"} \
            else rtext
        if lcat in _A2_TEXT_CATS and not (ltype.cat == "text" and ltype.const) \
                and ltype.cat != "pstr":
            # 文本列/运行时文本与日期：DORIS_NUM 解析失败为 NULL
            #（'2024-01-01' 词面量已在上方常量折叠分支处理为数值）。
            pass
        # E 规则：日期 ± 文本 → 文本侧按 DORIS_NUM 运行时解析
        #（dt - '2024-01-01' → DORIS_NUM('2024-01-01') → NULL → NULL）。
        if ltype.cat == "text":
            left = f"DORIS_NUM(({ltext}))"
        if rtype.cat == "text":
            right = f"DORIS_NUM(({rtext}))"
        if op == "/":
            return (f"DORIS_DIVIDE(({left}), ({right}))", _A2Type("float"))
        if op == "%":
            return (f"DORIS_MOD(({left}), ({right}))", _A2Type("num"))
        if op == "DIV":
            return (f"DORIS_DIV(({left}), ({right}))", _A2Type("num"))
        return (f"{left} {op} {right}", _A2Type("int"))

    # 2. 字符串参数（绑定字符串值的 ?）：折叠规则（D-b3 Y1；仅当该侧
    #    确为 `?` 参数节点——P1-5 实测 ABS(?) 等 pstr 结果函数走运行时
    #    DOUBLE 载体，不得折叠）。`/` 不折叠（运行时 NULL，S8）。
    if op in {"+", "-", "*", "%"} and (lcat == "pstr" or rcat == "pstr"):
        left_is_param = lcat == "pstr" and lkind in {"param", "sub"}
        right_is_param = rcat == "pstr" and rkind in {"param", "sub"}
        if left_is_param or right_is_param:
            param_index = (lstart if left_is_param
                           else rstart) if lstart is not None else 0
            other = rtype if left_is_param else ltype
            other_kind = rkind if left_is_param else lkind
            other_text = rtext if left_is_param else ltext
            if left_is_param and rcat == "pstr" and rkind == "param":
                # g10/db3 实测：? + ? 绑 ['1','2'] -> 3.0（DOUBLE 载体）。
                left_folded, _ = _a2_param_fold(ctx, node.children[0].start,
                                                force_double=True)
                right_folded, _ = _a2_param_fold(ctx, node.children[1].start,
                                                 force_double=True)
                return (f"{left_folded} {op} {right_folded}",
                        _A2Type("float"))
            other_int_literal = other.cat in {"int", "bool", "pint"}
            side_node = node.children[0] if left_is_param else node.children[1]
            side_kind = lkind if left_is_param else rkind
            if side_kind == "sub":
                # x2 实测：(SELECT ?) 作为算术直接操作数按 FE 常量折叠：
                # 绑定字符串不可解析报 1105；可解析/非字符串由
                # DORIS_FOLD_PARAM* 在 EXECUTE 期按字面量规则折叠（子查询
                # 运行时值传入，占位符在子查询内原样保留）。
                sub_text = ltext if left_is_param else rtext
                param_token_index = None
                for probe in range(side_node.start,
                                   min(side_node.end, side_node.start + 16)):
                    token = ctx.tokens[probe]
                    if token.kind == "symbol" and token.value == "?":
                        param_token_index = probe
                        break
                if param_token_index is None:
                    folded, mode = sub_text, "double"
                else:
                    position = ctx.param_prefix[param_token_index]
                    parameter_values = ctx.parameter_values or ()
                    value = parameter_values[position] \
                        if position < len(parameter_values) else None
                    folded, mode = _a2_value_fold_text(
                        value, sub_text,
                        force_double=not other_int_literal)
            else:
                folded, mode = _a2_param_fold(ctx, param_index,
                                              force_double=not other_int_literal)
            # 操作数保持原序（参数在右时折叠片段仍在右侧）。
            if left_is_param:
                left_piece, right_piece = folded, other_text
            else:
                left_piece, right_piece = other_text, folded
            if op == "%":
                # % 优先于 ±/* 的 INT 载体选择（DORIS_MOD / DORIS_DBL_MOD）。
                wrap = "DORIS_DBL_MOD" if mode != "int" else "DORIS_MOD"
                return (f"{wrap}(({left_piece}), ({right_piece}))",
                        _A2Type("float"))
            if mode == "int" and other.cat in {"int", "li", "bool", "pint"} \
                    and other_kind == "num":
                wrap = {"+": "DORIS_INT_ADD", "-": "DORIS_INT_SUB",
                        "*": "DORIS_INT_MUL"}[op]
                return (f"{wrap}(({left_piece}), ({right_piece}))",
                        _A2Type("int", wrap64=True))
            if other.cat in {"date", "datetime"}:
                right_piece = _a2_wrap_date(ctx, right_piece, other) \
                    if not left_is_param else other_text
            return (f"{left_piece} {op} {right_piece}", _A2Type("float"))

    # 3. `/`：任何数值形状都走 DORIS_DIVIDE（除零/不可解析 NULL，DOUBLE
    #    文本规则）；DECIMAL 字面量族两侧均为字面量时保持现状（范围外）。
    if op == "/":
        if lcat == "dec" or rcat == "dec":
            if lkind == "num" and rkind == "num":
                return (f"{ltext} {op} {rtext}", _A2Type("dec"))
            if lcat in _A2_FLOAT_CATS or rcat in _A2_FLOAT_CATS \
                    or lcat in _A2_TEXT_CATS or rcat in _A2_TEXT_CATS:
                return (f"DORIS_DIVIDE(({ltext}), ({rtext}))",
                        _A2Type("float"))
            ls = ltype.scale if ltype.scale is not None else 0
            rs = rtype.scale if rtype.scale is not None else 0
            return (f"DORIS_DEC_DIVIDE(({ltext}), ({rtext}), {ls}, {rs})",
                    _A2Type("dec"))
        return (f"DORIS_DIVIDE(({ltext}), ({rtext}))", _A2Type("float"))

    # 4. `%` / DIV：始终走 Doris 语义（SQLite % 截断整数、DIV 不存在）。
    if op == "%":
        if lcat == "li" or rcat == "li":
            return (f"DORIS_LI_MOD(({_a2_li_literal_text(lkind, ltext, ltype)}),"
                    f" ({_a2_li_literal_text(rkind, rtext, rtype)}))",
                    _A2Type("li"))
        if lcat in _A2_FLOAT_CATS or rcat in _A2_FLOAT_CATS \
                or lcat in _A2_TEXT_CATS or rcat in _A2_TEXT_CATS \
                or lcat == "pstr" or rcat == "pstr":
            # P1-5 实测：DOUBLE/文本载体 % -> fmod 语义（ABS(?) % 3 绑
            # '7' -> 1.0、vc % 2 -> NULL/NaN）。
            return (f"DORIS_DBL_MOD(({ltext}), ({rtext}))", _A2Type("float"))
        return (f"DORIS_MOD(({ltext}), ({rtext}))", _A2Type("num"))
    if op == "DIV":
        if lcat == "li" or rcat == "li":
            return (f"DORIS_LI_DIV(({_a2_li_literal_text(lkind, ltext, ltype)}),"
                    f" ({_a2_li_literal_text(rkind, rtext, rtype)}))",
                    _A2Type("li"))
        return (f"DORIS_DIV(({ltext}), ({rtext}))", _A2Type("num"))

    # 5. LARGEINT 语义（li 列 / li 字面量 / DORIS_ABS_LI / CAST LARGEINT
    #    产物）。SQLite 把 >2^53 的整数字面量转 REAL 丢精度——li 字面量
    #    按字符串传给 DORIS_LI_*（D-b5 g13 实测 …7890 + 1 -> …891）。
    if lcat == "li" or rcat == "li":
        ltext = _a2_li_literal_text(lkind, ltext, ltype)
        rtext = _a2_li_literal_text(rkind, rtext, rtype)
        if _a2_is_int_like(ltype) and _a2_is_int_like(rtype):
            wrap = {"+": "DORIS_LI_ADD", "-": "DORIS_LI_SUB",
                    "*": "DORIS_LI_MUL"}[op]
            return (f"{wrap}(({ltext}), ({rtext}))",
                    _A2Type("li" if op != "*" else "li"))
        if lcat in _A2_FLOAT_CATS or rcat in _A2_FLOAT_CATS:
            return (f"{ltext} {op} {rtext}", _A2Type("float"))
        return (f"{ltext} {op} {rtext}", _A2Type("unknown"))

    # 6. 文本列 / 运行时文本 / 浮点：DORIS_DBL_*（NaN/Infinity 按 IEEE
    #    传播，文本严格解析 NULL 传播）。
    if lcat in _A2_TEXT_CATS or rcat in _A2_TEXT_CATS \
            or lcat in _A2_FLOAT_CATS or rcat in _A2_FLOAT_CATS:
        wrap = {"+": "DORIS_DBL_ADD", "-": "DORIS_DBL_SUB",
                "*": "DORIS_DBL_MUL"}[op]
        return (f"{wrap}(({ltext}), ({rtext}))", _A2Type("float"))

    # 7. 64 位回绕：整数列/CAST BIGINT 产物/整数聚合/大字面量。
    if op in {"+", "-", "*"} and _a2_is_int_like(ltype) \
            and _a2_is_int_like(rtype):
        if ltype.wrap64 or rtype.wrap64:
            wrap = {"+": "DORIS_INT_ADD", "-": "DORIS_INT_SUB",
                    "*": "DORIS_INT_MUL"}[op]
            return (f"{wrap}(({ltext}), ({rtext}))",
                    _A2Type("int", wrap64=True))
        return (f"{ltext} {op} {rtext}", _A2Type("int"))

    return (f"{ltext} {op} {rtext}", _A2Type("unknown"))


def _a2_negate_text(text):
    """一元负号拼接：操作数文本以 '-' 开头时插空格，避免 '- -' 折叠成
    '--' 行注释（实测 SELECT 1- - -2 的链式一元负号）。"""
    stripped = text.lstrip()
    if stripped.startswith("-"):
        return "- " + text
    return "-" + text


def _a2_unary_numeric(ctx, node, text, dtype):
    """一元负号的类型化改写。"""
    cat = dtype.cat
    if cat == "date":
        return (_a2_negate_text(f"DORIS_DATE_TO_NUMBER(({text}))"), _A2Type("int"))
    if cat == "datetime":
        return (_a2_negate_text(f"DORIS_DATETIME_TO_NUMBER(({text}))"), _A2Type("int"))
    if cat == "text" and dtype.const:
        fold_input = _a2_const_operand_source(ctx, node.children[0], text)
        if fold_input is None:
            return (_a2_negate_text(text), dtype)
        folded = _a2_fold_const_string(ctx, fold_input)
        return (_a2_negate_text(folded), _A2Type("float"))
    if cat == "pstr" and _a2_unwrap(node.children[0]).kind == "param":
        folded, _mode = _a2_param_fold(
            ctx, _a2_unwrap(node.children[0]).start)
        return (_a2_negate_text(folded), _A2Type("float"))
    if cat == "float" and node.children[0].kind == "num":
        # 浮点字面量一元负号：保持字面量（SQLite float 语义一致；包装会
        # 破坏后续比较改写对数值字面量的识别，g11 实测 vc = -1e38）。
        return (f"-{text}", dtype)
    if cat in _A2_TEXT_CATS or cat in _A2_FLOAT_CATS:
        return (f"DORIS_DBL_SUB((0), ({text}))", _A2Type("float"))
    if cat == "li":
        child = _a2_unwrap(node.children[0]) if node.children else None
        if child is not None and child.kind == "num":
            stripped = text.strip()
            try:
                signed = -int(stripped)
            except ValueError:
                signed = None
            if signed is not None and -(1 << 63) <= signed < (1 << 63):
                # 实测 19030：一元负号后的有符号值落在 int64（含 -2^63）时
                # 真实 Doris 按 BIGINT 回绕语义（-9223372036854775808 - 1 ->
                # 9223372036854775807）；DORIS_CAST_INT 边界实参也保持数值。
                return (f"DORIS_INT_SUB((0), ({stripped}))",
                        _A2Type("int", wrap64=True))
            # 超出 int64 的字面量按 LARGEINT 精确文本（SQLite >2^53 转 REAL
            # 丢精度——字符串传给 DORIS_LI_*）。
            return (f"DORIS_LI_SUB((0), ('{stripped}'))", _A2Type("li"))
        return (f"DORIS_LI_SUB((0), ({text}))", _A2Type("li"))
    if cat in _A2_INT_CATS and dtype.wrap64:
        return (f"DORIS_INT_SUB((0), ({text}))", _A2Type("int", wrap64=True))
    return (_a2_negate_text(text), dtype)


def _a2_build(ctx, node, min_prec=0):
    """后序构建：返回 (改写文本, 结果类型)；文本与原片段一致时保持原文。
    min_prec：外层上下文要求的最低结合强度（D-b5 P1-A 分组括号最小化——
    子表达式结合强度不低于上下文时省略分组括号）。"""
    kind = node.kind
    if kind == "num":
        node.dtype = _a2_number_type(node.text)
        return node.text, node.dtype
    if kind == "str":
        node.dtype = _A2Type("text", const=True)
        return node.text, node.dtype
    if kind == "param":
        node.dtype = _a2_param_type(ctx, node.start)
        return node.text, node.dtype
    if kind == "null":
        node.dtype = _A2Type("null")
        return node.text, node.dtype
    if kind == "bool":
        node.dtype = _A2Type("bool", wrap64=True)
        return node.text, node.dtype
    if kind == "col":
        node.dtype = _a2_column_type(ctx, node.text)
        return node.text, node.dtype
    if kind == "raw":
        node.dtype = _A2Type("unknown")
        return node.text, node.dtype
    if kind == "sub":
        node.dtype = _a2_subquery_type(ctx, node)
        return node.text, node.dtype
    if kind == "group":
        child = node.children[0]
        if min_prec > 0 and _a2_node_prec(child) >= min_prec \
                and _a2_unwrap_groups(child) is not None \
                and _a2_unwrap_groups(child).kind != "sub":
            # D-b5 P1-A：分组括号最小化——子表达式结合强度不低于上下文
            # 时省略括号（32 层用户括号链的改写产物深度必须 ≤ SQLite
            # 解析栈预算）。
            text, dtype = _a2_build(ctx, child, min_prec=min_prec)
            node.changed = child.changed
            node.dtype = dtype
            return text, dtype
        text, dtype = _a2_build(ctx, node.children[0])
        child = node.children[0]
        result = _a2_assemble(ctx, node, [(child, text)])
        node.changed = child.changed
        node.dtype = dtype
        return result, dtype
    if kind == "unary":
        if node.op == "NOT":
            _text, _dtype = _a2_build(ctx, node.children[0])
            node.dtype = _A2Type("bool", wrap64=False)
            return node.text, node.dtype
        text, dtype = _a2_build(ctx, node.children[0])
        child = node.children[0]
        if node.op == "+":
            node.changed = child.changed
            node.dtype = dtype
            return _a2_assemble(ctx, node, [(child, text)]), dtype
        result, result_type = _a2_unary_numeric(ctx, node, text, dtype)
        node.changed = node.changed or result != node.text
        node.dtype = result_type
        return result, result_type
    if kind == "binary":
        op = node.op
        my_prec = _A2_BIN_PREC.get(op)
        if op in {"+", "-", "*"}:
            # D-b5 P1-A：先尝试整数 ± / * 链扁平化（g14 实测）——折叠时
            # 由 flattener 统一构建操作数，避免子树重复构建指数膨胀。
            flat = _a2_try_flatten_addsub(ctx, node, min_prec)
            if flat is not None:
                return flat
        if op in {"+", "-", "*", "/", "%", "DIV", "MOD"} and my_prec is not None:
            # D-b5 P1-A：算术操作数带上下文结合强度（分组括号最小化）。
            ltext, ltype = _a2_build(ctx, node.children[0], min_prec=my_prec)
            rtext, rtype = _a2_build(ctx, node.children[1], min_prec=my_prec + 1)
        else:
            ltext, ltype = _a2_build(ctx, node.children[0])
            rtext, rtype = _a2_build(ctx, node.children[1])
        if op == "| |":
            node.dtype = _A2Type("bool")
            # 数值/LARGEINT 语义操作数包 DORIS_NUM（运行时浮点载体经
            # _coerce_bool 数值路径 -> 1，g10 实测 ABS(?) || 0 绑
            # '9007199254740993' -> 1）；文本/字符串参数保持词表路径
            #（? || 0 绑 '7' -> NULL）。
            def _or_piece(text, dtype):
                if dtype is not None and (
                        dtype.cat in _A2_FLOAT_CATS
                        or dtype.cat in {"int", "li", "num", "dec"}):
                    return f"DORIS_NUM(({text}))"
                return text
            l_or = _or_piece(ltext, ltype)
            r_or = _or_piece(rtext, rtype)
            result = (f"DORIS_BOOL_OR(({l_or}), ({r_or}))")
            node.changed = result != node.text
            return result, node.dtype
        if op in {"AND", "OR", "XOR"}:
            node.dtype = _A2Type("bool")
            result = _a2_assemble(ctx, node, [(node.children[0], ltext),
                                              (node.children[1], rtext)])
            node.changed = node.children[0].changed or node.children[1].changed
            return result, node.dtype
        if op in _A2_COMPARISON_SYMBOLS:
            node.dtype = _A2Type("bool")
            result = _a2_assemble(ctx, node, [(node.children[0], ltext),
                                              (node.children[1], rtext)])
            node.changed = node.children[0].changed or node.children[1].changed
            return result, node.dtype
        # 算术运算符（+ - * / % DIV / mod 关键字）。
        if op in {"+", "-", "*", "/", "%", "DIV", "MOD"}:
            left_child, right_child = node.children
            # 字符串字面量直接操作数：FE 常量折叠（S5）。
            folded_any = False
            ltext_eff, rtext_eff = ltext, rtext
            ltype_eff, rtype_eff = ltype, rtype
            date_involved = ltype.cat in {"date", "datetime"} \
                or rtype.cat in {"date", "datetime"}
            if op in {"+", "-", "*", "%"} \
                    and ltype.cat == "text" and ltype.const and not date_involved:
                fold_input = _a2_const_operand_source(ctx, left_child, ltext)
                if fold_input is None:
                    ltext_eff, ltype_eff = ltext, ltype
                else:
                    ltext_eff = _a2_fold_const_string(ctx, fold_input)
                    ltype_eff = _a2_number_type(ltext_eff)
                    folded_any = True
            if op in {"+", "-", "*", "%"} \
                    and rtype.cat == "text" and rtype.const and not date_involved:
                fold_input = _a2_const_operand_source(ctx, right_child, rtext)
                if fold_input is None:
                    rtext_eff, rtype_eff = rtext, rtype
                else:
                    rtext_eff = _a2_fold_const_string(ctx, fold_input)
                    rtype_eff = _a2_number_type(rtext_eff)
                    folded_any = True
            node.args_raw = [left_child.kind, right_child.kind,
                             left_child.start, right_child.start]
            node.children = [_A2Node("raw", left_child.start,
                                     left_child.end, ltext_eff),
                             _A2Node("raw", right_child.start,
                                     right_child.end, rtext_eff)]
            node.children[0].dtype = ltype_eff
            node.children[1].dtype = rtype_eff
            result, result_type = _a2_binary_numeric(
                ctx, node, ltext_eff, ltype_eff, rtext_eff, rtype_eff)
            node.changed = folded_any or result != node.text
            node.dtype = result_type
            return result, result_type
        node.dtype = _A2Type("unknown")
        return node.text, node.dtype
    if kind == "cmp":
        pieces = [(child, _a2_build(ctx, child)[0]) for child in node.children]
        result = _a2_assemble(ctx, node, pieces)
        node.changed = any(child.changed for child, _ in pieces)
        node.dtype = _A2Type("bool")
        return result, node.dtype
    if kind == "case":
        return _a2_build_case(ctx, node)
    if kind == "func":
        return _a2_build_function(ctx, node)
    node.dtype = _A2Type("unknown")
    return node.text, node.dtype


def _a2_unify_branch_decimals(pieces, branch_positions, dtypes):
    """D-b5 五：IF / CASE 分支类型统一（g9 实测 19030）——INT 与
    DECIMAL 字面量/载体统一公共 DECIMAL 再渲染（IF(1 = 1, 7, 1.5) ->
    '7.0'、IF(1 = 1, 1, 1e0) -> '1' scale 0、CASE THEN 1 ELSE 1.5 ->
    '1.0'）。文本 × INT 保持文本（'7'）、INT × DOUBLE 先实测保持原样。
    返回 (new_pieces, dtype) 或 None（不适用）。"""
    dec_scales = [(dtype.scale or 0) for dtype in dtypes
                  if dtype is not None and dtype.cat == "dec"]
    if not dec_scales:
        return None
    # 任一 DECIMAL 分支 scale 未知（载体如 DORIS_DEC_DIVIDE 产物）时不
    # 统一——按 scale 0 包裹会把 '2.3333' 截成 '2'（g14 mixed 回归实测）。
    if any(dtype is not None and dtype.cat == "dec"
           and dtype.scale is None for dtype in dtypes):
        return None
    cats = {(dtype.cat if dtype is not None else "unknown")
            for dtype in dtypes}
    if not cats <= {"int", "bool", "pint", "num", "dec"}:
        return None
    scale = max(dec_scales)
    new_pieces = list(pieces)
    for position, dtype in zip(branch_positions, dtypes):
        # DECIMAL 分支也统一包裹（1e0 载体经 SQLite REAL 会丢 scale 文本，
        # DORIS_CAST_DECIMAL 按公共 scale 定点渲染）。
        text = new_pieces[position][1]
        if text.strip().upper().startswith("DORIS_CAST_DECIMAL("):
            continue
        if new_pieces[position][0] is not None:
            # _a2_assemble 只在任一子节点 changed 时拼接（S10）——标记被
            # 包裹的分支子节点。
            new_pieces[position][0].changed = True
        new_pieces[position] = (
            new_pieces[position][0],
            f"DORIS_CAST_DECIMAL(({text}), 38, {scale})")
    return new_pieces, _A2Type("dec", scale=scale)


def _a2_build_case(ctx, node):
    """CASE：THEN/ELSE 值类型合并；cond/operand 子表达式仅拼接改写。
    D-b5 五：INT × DECIMAL 分支统一公共 DECIMAL（分支包
    DORIS_CAST_DECIMAL）。"""
    children = node.children
    pieces = []
    value_types = []
    branch_positions = []
    for position, child in enumerate(children):
        text, dtype = _a2_build(ctx, child)
        pieces.append((child, text))
        if child.role in {"then", "else"}:
            value_types.append(dtype)
            branch_positions.append(position)
    merged = _a2_merge_types(value_types) if value_types \
        else _A2Type("unknown")
    unified = _a2_unify_branch_decimals(pieces, branch_positions, value_types)
    if unified is not None:
        pieces, merged = unified
        node.changed = True
    result = _a2_assemble(ctx, node, pieces)
    node.changed = node.changed or any(child.changed for child, _ in pieces)
    node.dtype = merged
    return result, node.dtype


def _a2_build_function(ctx, node):
    """函数节点：数值函数改名/日期实参包裹/聚合选择/类型推断。"""
    name = node.name
    pieces = []
    arg_texts = []
    arg_types = []
    for child in node.children:
        text, dtype = _a2_build(ctx, child)
        pieces.append((child, text))
        if child.role in {"arg", "cast_value", "over"} or child.role is None:
            arg_texts.append(text)
            arg_types.append(dtype)
    result_type = _A2Type("unknown")

    if name == "CAST":
        inner = node.text
        target = None
        tokens = ctx.tokens[node.start:node.end]
        depth = 0
        for probe in range(len(tokens)):
            token = tokens[probe]
            if token.value == "(":
                depth += 1
            elif token.value == ")":
                depth -= 1
            elif depth == 1 and token.kind == "word" \
                    and token.value.upper() == "AS" \
                    and probe + 1 < len(tokens):
                target = tokens[probe + 1].value.upper()
                break
        if target in {"BIGINT", "INT", "INTEGER", "TINYINT", "SMALLINT",
                      "LARGEINT"}:
            result_type = _A2Type("int", wrap64=target != "LARGEINT")
        elif target in {"DATE", "DATEV2"}:
            result_type = _A2Type("date")
        elif target in {"DATETIME", "DATETIMEV2", "TIMESTAMP"}:
            result_type = _A2Type("datetime")
        elif target in {"CHAR", "VARCHAR", "STRING", "TEXT"}:
            result_type = _A2Type("text")
        elif target in {"DOUBLE", "FLOAT", "REAL"}:
            result_type = _A2Type("float")
        elif target in {"DECIMAL", "DECIMALV2", "DECIMALV3"}:
            result_type = _A2Type("dec", scale=2)
        node.changed = node.children[0].changed
        node.dtype = result_type
        return _a2_assemble(ctx, node, pieces), node.dtype

    if name in {"SUM", "AVG", "MIN", "MAX", "COUNT"} and node.unit is None:
        inner_text = arg_texts[0] if arg_texts else ""
        inner_type = arg_types[0] if arg_types else _A2Type("unknown")
        # 聚合量词 DISTINCT / ALL（D-b5 B，g15 实测）：带量词的聚合按与
        # 不带量词相同的类型规则选择聚合变体——SUM(DISTINCT bi) 走 64 位
        # 回绕（SQLite 裸 SUM DISTINCT 会 integer overflow）、
        # SUM(ALL bi) 同 SUM(bi)；量词关键字在渲染时保留。
        if name == "SUM":
            if inner_type.cat in _A2_FLOAT_CATS \
                    or inner_type.cat in _A2_TEXT_CATS \
                    or inner_type.cat == "unknown":
                name = "DORIS_DBL_SUM"
                result_type = _A2Type("float")
            elif inner_type.cat == "date":
                inner_text = (f"DORIS_DATE_TO_NUMBER(({inner_text}))")
                name = "DORIS_INT_SUM"
                result_type = _A2Type("int", wrap64=True)
            elif inner_type.cat == "datetime":
                inner_text = (f"DORIS_DATETIME_TO_NUMBER(({inner_text}))")
                name = "DORIS_INT_SUM"
                result_type = _A2Type("int", wrap64=True)
            elif inner_type.cat == "li":
                name = "DORIS_INT_SUM"
                result_type = _A2Type("li")
            elif inner_type.cat in _A2_INT_CATS:
                name = "DORIS_WRAP_SUM"
                result_type = _A2Type("int", wrap64=True)
            else:
                name = "DORIS_DBL_SUM"
                result_type = _A2Type("float")
        elif name == "AVG":
            if inner_type.cat == "date":
                inner_text = (f"DORIS_DATE_TO_NUMBER(({inner_text}))")
            elif inner_type.cat == "datetime":
                inner_text = (f"DORIS_DATETIME_TO_NUMBER(({inner_text}))")
            name = "DORIS_DBL_AVG"
            result_type = _A2Type("float")
        elif name in {"MIN", "MAX"}:
            if inner_type.cat in _A2_FLOAT_CATS:
                # g7：DOUBLE 实参的 MIN/MAX 输出 Infinity/NaN 文本载体。
                # 文本列实参保持原语义：真实 MIN(vc)/MAX(vc) 按 TEXT 序
                # 返回字符串（'700'/'b' 实测），不走 double。
                name = "DORIS_DBL_" + name
                result_type = _A2Type("float")
            elif inner_type.cat == "date":
                result_type = _A2Type("date")
            elif inner_type.cat == "datetime":
                result_type = _A2Type("datetime")
            elif inner_type.cat == "li":
                result_type = _A2Type("li")
            elif inner_type.cat in _A2_INT_CATS:
                result_type = _A2Type("int", wrap64=True)
        node.changed = any(child.changed for child, _ in pieces)
        if arg_texts:
            arg_texts[0] = inner_text
        if node.op in {"DISTINCT", "ALL"}:
            # 聚合量词：变体选择后恢复量词关键字（SQLite 聚合支持
            # DISTINCT/ALL；COUNT(DISTINCT x) 语义不变）。
            arg_texts[0] = node.op + " " + arg_texts[0]
        rendered = f"{name}({', '.join(arg_texts)})"
        if rendered != node.text:
            node.changed = True
        node.dtype = result_type
        return rendered, result_type

    if name == "IF" and len(arg_types) == 3:
        result_type = _a2_merge_types([arg_types[1], arg_types[2]])
        unified = _a2_unify_branch_decimals(pieces, [1, 2], arg_types[1:3])
        if unified is not None:
            pieces, result_type = unified
            node.changed = True
        node.changed = node.changed or any(child.changed
                                           for child, _ in pieces)
        node.dtype = result_type
        return _a2_assemble(ctx, node, pieces), node.dtype

    if name == "FORMAT" and len(pieces) == 2 and len(arg_types) == 2:
        # D-b5 六（P2-D，实测 19030）：FORMAT 首参按其类型原样返回、
        # 忽略 scale 实参（FORMAT(ABS(7) / ABS(3), 2) ->
        # '2.3333333333333335'；整数/DECIMAL 字面量/文本实参同样原样；
        # NULL 传播）。SQLite 的 printf 语义会截断 DOUBLE——直接展开
        # 首参表达式（投影标签由别名保持原文）。
        node.changed = True
        node.dtype = arg_types[0]
        return (f"({pieces[0][1]})", node.dtype)

    if name in {"COALESCE", "IFNULL", "NULLIF"}:
        result_type = _a2_merge_types(arg_types)
        # g10 实测：COALESCE(字符串参数, 整数) 的公共类型为 INT（整数族）
        # ——字符串参数按 DORIS_CAST_INT(?, INT4 范围) 严格转换
        #（'9007199254740993' 超范围 -> NULL -> 0 -> 0 / 2 = 0.0）。
        has_param_str = any(arg.cat == "pstr" for arg in arg_types)
        has_int = any(arg.cat in {"int", "li", "num", "bool", "pint"}
                      for arg in arg_types)
        # g10 实测：COALESCE(字符串参数, 整数) 走 FE 逐次执行重规划语义——
        # DORIS_COALESCE_INT_PARAM：绑定值可按 TINYINT 解析 -> 整数
        #（'7' -> 7、'9007199254740993' 溢出 -> NULL -> 0），不可解析 ->
        # 保持字符串载体（'abc' -> 'abc'，/ 2 -> NULL）。
        if (name in {"COALESCE", "IFNULL"} and has_param_str and has_int
                and len(pieces) == 2
                and _a2_unwrap(pieces[0][0]).kind == "param"):
            param_node = _a2_unwrap(pieces[0][0])
            param_raw = _a2_token_text(ctx, param_node.start,
                                       param_node.start + 1)
            rendered = (f"DORIS_COALESCE_INT_PARAM({param_raw}, "
                        f"{pieces[1][1]})")
            # 绑定值为字符串时结果按浮点/文本载体参与算术（g10 实测
            # ' 7 ' -> 7.0 DOUBLE、'abc' -> 'abc' 文本 NULL 传播）。
            bound = None
            param_u = _a2_unwrap(pieces[0][0])
            if ctx.parameter_values is not None \
                    and param_u.start < len(ctx.param_prefix):
                position = ctx.param_prefix[param_u.start]
                if position < len(ctx.parameter_values):
                    bound = ctx.parameter_values[position]
            if isinstance(bound, str):
                # g10 实测：严格整数形式（'7'）-> INT 载体（% 3 -> '1'）；
                # 宽松/浮点/溢出/非数值（' 7 '/'1.5'/'inf'/'abc'）->
                # 浮点或文本载体（% 3 -> '1.0'/'nan'/NULL）。
                if _ARITH_STRICT_INT.fullmatch(bound):
                    node.dtype = _A2Type("int", wrap64=False)
                elif _re_fullmatch_decimal(bound):
                    node.dtype = _A2Type("dec", scale=0)
                else:
                    node.dtype = _A2Type("float")
            else:
                node.dtype = _A2Type("int", wrap64=True)
            node.changed = rendered != node.text or pieces[1][0].changed
            return rendered, node.dtype
        node.changed = any(child.changed for child, _ in pieces)
        node.dtype = result_type
        return _a2_assemble(ctx, node, pieces), node.dtype

    if name in {"DORIS_INTERVAL_ADD", "DORIS_INTERVAL_SUB"} \
            and len(arg_texts) >= 3:
        unit_text = arg_texts[2].strip().strip("'\"").upper()
        base_cat = arg_types[0].cat if arg_types else "unknown"
        if unit_text in _A2_DATE_UNIT_TIME_UNITS:
            # D-b4 g6 实测：HOUR/MINUTE/SECOND 将 DATE 提升为 DATETIME。
            result_type = _A2Type("datetime")
        elif base_cat == "datetime":
            result_type = _A2Type("datetime")
        else:
            result_type = _A2Type("date")
        node.changed = any(child.changed for child, _ in pieces)
        node.dtype = result_type
        return _a2_assemble(ctx, node, pieces), node.dtype

    if name in {"MOD", "DORIS_MOD", "DORIS_LI_MOD", "DORIS_DBL_MOD"} \
            and len(arg_texts) == 2:
        # MOD 族（含改写产物在 EXECUTE 期重改写）：字符串字面量直接实参
        # 折叠（S5）、字符串参数折叠（D-b3 Y1/P1-5）、日期实参包裹。
        target = name if name != "MOD" else "DORIS_MOD"
        runtime_double = False
        wrapped_args = []
        for position, (child, text) in enumerate(pieces):
            dtype = arg_types[position] if position < len(arg_types) \
                else _A2Type("unknown")
            if dtype.cat in {"date", "datetime"}:
                text = _a2_wrap_date(ctx, text, dtype)
                changed = True
                runtime_double = False
            elif dtype.cat == "text" and dtype.const:
                fold_input = _a2_const_operand_source(ctx, child, text)
                if fold_input is not None:
                    text = _a2_fold_const_string(ctx, fold_input)
                    changed = True
                else:
                    changed = child.changed
            elif dtype.cat == "pstr" \
                    and _a2_unwrap(child).kind == "param":
                other = arg_types[1 - position]
                other_int_literal = \
                    _a2_unwrap(node.children[1 - position]).kind == "num" \
                    and other is not None and other.cat in {"int", "bool"}
                text, mode = _a2_param_fold(ctx, _a2_unwrap(child).start,
                                            force_double=not other_int_literal)
                if mode == "double":
                    runtime_double = True
                changed = True
            elif dtype.cat in _A2_FLOAT_CATS or dtype.cat in _A2_TEXT_CATS \
                    or dtype.cat == "pstr":
                runtime_double = True
                changed = child.changed
            elif child.kind == "func" \
                    and child.name in {"COALESCE", "IFNULL",
                                       "DORIS_COALESCE_INT_PARAM"} \
                    and dtype.cat in {"int", "num", "float"} \
                    and any(arg.cat == "pstr" for arg in arg_types):
                # g10 实测：COALESCE(字符串参数, 整数) 的载体随绑定值变化
                #（' 7 ' -> 7.0 DOUBLE -> 1.0；'7' -> 7 INT -> 1）——MOD
                # 按 fmod（DORIS_COALESCE_INT_PARAM 运行时返回浮点载体）。
                runtime_double = True
                changed = child.changed
            else:
                changed = child.changed
            wrapped_args.append((text, changed))
        if runtime_double and name in {"MOD", "DORIS_MOD"}:
            target = "DORIS_DBL_MOD"
        body = ", ".join(text for text, _changed in wrapped_args)
        rendered = f"{target}({body})"
        changed = (any(changed for _t, changed in wrapped_args)
                   or rendered != node.text)
        node.changed = changed
        node.dtype = _A2Type("num")
        return rendered, node.dtype

    if name in _A2_CAST_PRODUCTS:
        cat = _A2_CAST_PRODUCTS[name]
        if cat == "dec":
            scale = 0
            if name == "DORIS_CAST_DECIMAL" and len(arg_texts) >= 3:
                try:
                    scale = int(arg_texts[2].strip())
                except ValueError:
                    scale = 0
            result_type = _A2Type("dec", scale=scale)
        else:
            result_type = _A2Type(cat)
        node.changed = any(child.changed for child, _ in pieces)
        node.dtype = result_type
        return _a2_assemble(ctx, node, pieces), node.dtype

    if name in {"CONCAT", "CONCAT_WS"}:
        # D-b4 g11/x4 实测：CONCAT 的浮点表达式实参按 DOUBLE 文本拼接
        #（CONCAT('v', ABS(id) / 2) -> 'v1'、CONCAT(ABS(7) / 2, '') ->
        # '3.5'）——非字面量 float 实参包 DORIS_TO_CHAR_DOUBLE；DECIMAL
        # 字面量实参保持原文（r2 回归实测 CONCAT(1.0, '') -> '1.0'，
        # SQLite str(1.0) 与之一致）。改写层完成，UDF 不再改 float。
        changed = False
        new_pieces = []
        for (child, text), dtype in zip(pieces, arg_types):
            if (child.kind != "num" and dtype is not None
                    and dtype.cat in _A2_FLOAT_CATS):
                text = f"DORIS_TO_CHAR_DOUBLE(({text}))"
                changed = True
            new_pieces.append((child, text))
        pieces = new_pieces
        node.changed = changed
        node.dtype = _A2Type("text")
        return _a2_assemble(ctx, node, pieces), node.dtype

    if name in {"DATE_ADD", "DATE_SUB", "DORIS_DATE_ADD", "DORIS_DATE_SUB",
                "DATE_TRUNC", "ADDDATE", "SUBDATE", "TIMESTAMPADD"} \
            or name in _INTERVAL_FAMILY_UPPER:
        # x3 实测：日期家族结果进数值上下文按紧凑数（DATE→yyyymmdd、
        # DATETIME→yyyymmddhhmmss）。datetime 实参 → datetime；HOUR/
        # MINUTE/SECOND 单位把 DATE 提升 DATETIME（TIMESTAMPADD(HOUR, 2,
        # d) → 20240131020000）；否则 date。裸 2 参别名（years_add、
        # days_sub 等）不经过 INTERVAL 改写，按家族表取单位。
        has_datetime = any(t.cat == "datetime" for t in arg_types)
        has_date = any(t.cat == "date" for t in arg_types)
        unit = ""
        for text in arg_texts:
            stripped = text.strip("'\" ").upper()
            if stripped in _INTERVAL_OPERATOR_UNITS:
                unit = stripped
                break
        if not unit and name in _INTERVAL_FAMILY_UPPER:
            unit = _INTERVAL_FAMILY_UPPER[name][1]
        raises = unit in {"HOUR", "MINUTE", "SECOND"}
        if has_datetime:
            result_type = _A2Type("datetime")
        elif raises and (has_date or not arg_types):
            result_type = _A2Type("datetime")
        else:
            result_type = _A2Type("date")
        node.changed = any(child.changed for child, _ in pieces)
        node.dtype = result_type
        return _a2_assemble(ctx, node, pieces), node.dtype

    if name in _A2_NUMERIC_RENAME:
        # DORIS_ 前缀产物重入时的裸名（结果类型/实参判断用）。
        base_name = name[6:] if name.startswith("DORIS_") else name
        target = "DORIS_" + name
        if name == "CEILING":
            target = "DORIS_CEILING"
        if name == "MOD":
            target = "DORIS_MOD"
        if target.startswith("DORIS_DORIS_"):
            target = target[len("DORIS_"):]
        wrapped_args = []
        dec_literal_scales = {}
        for position, (child, text) in enumerate(pieces):
            dtype = arg_types[position] if position < len(arg_types) \
                else _A2Type("unknown")
            if dtype.cat in {"date", "datetime"}:
                text = _a2_wrap_date(ctx, text, dtype)
                changed = True
            elif (name != "MOD" and dtype.cat == "dec"
                    and child.kind == "num"):
                # D-b2 Z2：DECIMAL 字面量实参按文本传给函数（SQLite 先转
                # double 丢精度：FLOOR(9007199254740993.7)、
                # ROUND(12345678901234567890.5)）；MOD 不改（1e1 是 DECIMAL
                # 字面量族，浮点路径语义实测一致）。
                text = "'" + child.text.strip() + "'"
                changed = True
                if base_name in {"ROUND", "TRUNCATE"} and position == 0:
                    # D-b5 C（实测 19030）：ROUND/TRUNCATE 首参是 DECIMAL
                    # 字面量时结果 scale = min(字面量 scale, 第二参)——
                    # TRUNCATE(1e0, 1) -> '1'（scale 0）、TRUNCATE(1e-7, 9)
                    # -> '0.0000001'（scale 7）、TRUNCATE(1.5, 4) -> '1.5'。
                    # 与字符串实参（结果 scale = 第二参，'2' -> '2.00'）
                    # 规则不同；字面量载体与字符串字面量在 UDF 层不可区分，
                    # 以第三个实参把字面量 scale 传给 UDF。
                    literal_scale = _a2_decimal_literal_scale(
                        child.text.strip())
                    if literal_scale is not None:
                        dec_literal_scales[position] = literal_scale
            elif name == "MOD" and dtype.cat == "text" and dtype.const:
                # MOD 的字符串字面量直接实参按 FE 常量折叠（S5）。
                fold_input = _a2_const_operand_source(ctx, child, text)
                if fold_input is not None:
                    text = _a2_fold_const_string(ctx, fold_input)
                    changed = True
            elif name == "MOD" and dtype.cat == "pstr" \
                    and child.kind == "param":
                text, _mode = _a2_param_fold(ctx, child.start)
                changed = True
            else:
                changed = child.changed
            wrapped_args.append((text, changed))
        if name == "MOD" and arg_types and len(pieces) == 2:
            # P1-5 实测：MOD(?, ABS(?)) 绑 ['7','3'] -> 1.0（对侧不是整
            # 数字面量时字符串参数按 DOUBLE 折叠）；MOD(?, 2) 绑 '1' ->
            # 1（对侧整数字面量保持 int 折叠，D-b3 Y1 不回退）。
            other_is_int_literal = [
                child.kind == "num" and child.dtype is not None
                and child.dtype.cat == "int"
                for child in node.children[:2]]
            for position, (child, text) in enumerate(pieces):
                if child.dtype is not None and child.dtype.cat == "pstr" \
                        and not other_is_int_literal[1 - position]:
                    text = _a2_param_fold(ctx, child.start,
                                          force_double=True)[0]
                    wrapped_args[position] = (text, True)
        if base_name == "ABS" and arg_types \
                and (arg_types[0].cat == "li"
                     or (arg_types[0].cat == "int"
                         and arg_types[0].wrap64)):
            # ABS(<BIGINT 列/LARGEINT>) -> LARGEINT 语义（ABS(bi) + 1 精确
            # 9223372036854775808）；ABS(<小整数字面量/INT 参数>) -> INT
            # （bi + ABS(1) 按 BIGINT 回绕 -> -9223372036854775808）。
            target = "DORIS_ABS_LI"
        elif base_name == "ABS" and arg_types \
                and arg_types[0].cat == "dec" \
                and node.children and _a2_unwrap(node.children[0]).kind == "num":
            # DECIMAL 字面量实参（加引号）走精确十进制展开（D-b2 Z1：
            # ABS(1e30) -> 1000…000）；文本载体走 DORIS_ABS DOUBLE 科学
            # 计数（g8 实测 ABS('-9223372036854775808')）。
            target = "DORIS_DEC_ABS"
        elif base_name in {"ROUND", "FLOOR", "CEIL", "CEILING", "TRUNCATE"} \
                and arg_types and arg_types[0].cat == "li":
            target = {"ROUND": "DORIS_ROUND_LI", "FLOOR": "DORIS_FLOOR_LI",
                      "CEIL": "DORIS_CEIL_LI", "CEILING": "DORIS_CEILING_LI",
                      "TRUNCATE": "DORIS_TRUNCATE_LI"}[base_name]
        if 0 in dec_literal_scales and len(wrapped_args) >= 2:
            # ROUND/TRUNCATE 家族的字面量 scale 标记实参（D-b5 C，见上）：
            # 追加在第 2 参之后。单参调用（d 缺省 0）不加标记——min(scale, 0)
            # 恒为 0（整数文本），标记会被 UDF 误当 digits。
            wrapped_args.insert(2, (str(dec_literal_scales[0]), False))
        body = ", ".join(text for text, _changed in wrapped_args)
        rendered = f"{target}({body})"
        changed = (any(changed for _t, changed in wrapped_args)
                   or rendered != node.text)
        node.changed = changed
        if base_name == "MOD":
            result_type = _A2Type("num")
        elif base_name == "ABS" and arg_types:
            cat = arg_types[0].cat
            if cat == "li" or (cat == "int" and cat_arg_wrap64(arg_types[0])):
                result_type = _A2Type("li")
            elif cat in {"date", "datetime"}:
                result_type = _A2Type("int")
            elif cat == "pstr":
                # P1-5：ABS(?) 绑字符串 -> 运行时 DOUBLE 载体（-ABS(?)、
                # ABS(?) + 1 走 DORIS_DBL_* 而非字面量折叠）。
                result_type = _A2Type("float")
            else:
                result_type = _A2Type(cat)
        elif base_name in {"ROUND", "FLOOR", "CEIL", "CEILING", "TRUNCATE"} \
                and arg_types:
            cat = arg_types[0].cat
            if cat in {"int", "date", "datetime", "pint"}:
                # D-b4 g10 实测：ROUND(?) 绑整数（pint）-> DECIMAL(38,0)
                #（ROUND(?) / 2 绑 7 -> '3.5000' NEWDECIMAL）。
                result_type = _A2Type("dec", scale=0)
            elif cat == "li":
                result_type = _A2Type("li")
            elif cat == "dec":
                result_type = _A2Type("dec")
            elif cat == "pstr":
                # P2-3/矩阵实测：ROUND(?) 绑整数形式字符串 -> DECIMAL
                # (38,0)（'7' -> '3.5000'、'1.5' -> '1.0000'）；宽松/浮点
                # 文本（' 7 '/'1e2'）-> DOUBLE（'1.0'/'3.5'）。
                param_node = _a2_unwrap(node.children[0])
                bound = None
                if ctx.parameter_values is not None \
                        and param_node.start < len(ctx.param_prefix):
                    position = ctx.param_prefix[param_node.start]
                    if position < len(ctx.parameter_values):
                        bound = ctx.parameter_values[position]
                stripped_bound = bound \
                    if isinstance(bound, str) else None
                if stripped_bound is not None \
                        and (_ARITH_STRICT_INT.fullmatch(stripped_bound)
                             or _re_fullmatch_decimal(stripped_bound)):
                    result_type = _A2Type("dec", scale=0)
                else:
                    result_type = _A2Type("float")
            else:
                result_type = _A2Type(cat)
        else:
            result_type = _A2Type("num")
        node.dtype = result_type
        return rendered, result_type

    if name in _A2_MATH_TEXT_RENAME:
        needs_rename = any(dtype.cat in _A2_TEXT_CATS
                           or dtype.cat in {"date", "datetime", "float"}
                           for dtype in arg_types)
        if needs_rename:
            wrapped = []
            for position, (child, text) in enumerate(pieces):
                dtype = arg_types[position]
                if dtype.cat in {"date", "datetime"}:
                    text = _a2_wrap_date(ctx, text, dtype)
                    wrapped.append((text, True))
                else:
                    wrapped.append((text, child.changed))
            body = ", ".join(text for text, _c in wrapped)
            rendered = f"DORIS_{name}({body})"
            changed = node.changed or any(c for _t, c in wrapped) \
                or rendered != node.text
            node.changed = changed
            node.dtype = _A2Type("float")
            return rendered, node.dtype
        node.changed = any(child.changed for child, _ in pieces)
        node.dtype = _A2Type("float")
        return _a2_assemble(ctx, node, pieces), node.dtype

    if name in _A2_TEXT_RESULT_FUNCTIONS:
        node.changed = any(child.changed for child, _ in pieces)
        node.dtype = _A2Type("text")
        return _a2_assemble(ctx, node, pieces), node.dtype

    if name == "DORIS_COALESCE_INT_PARAM" and arg_types \
            and arg_types[0].cat == "pstr":
        # g10 实测：绑定值可按 TINYINT 解析 -> 整数载体；否则浮点载体
        #（' 7 ' -> 7.0、'inf' -> inf、'abc' -> 'abc' 文本）。
        bound = None
        param_child = _a2_unwrap(node.children[0])
        if ctx.parameter_values is not None \
                and param_child.start < len(ctx.param_prefix):
            position = ctx.param_prefix[param_child.start]
            if position < len(ctx.parameter_values):
                bound = ctx.parameter_values[position]
        if isinstance(bound, str) \
                and _ARITH_STRICT_INT.fullmatch(bound):
            node.dtype = _A2Type("int", wrap64=False)
        else:
            node.dtype = _A2Type("float")
        node.changed = any(child.changed for child, _ in pieces)
        return _a2_assemble(ctx, node, pieces), node.dtype

    # 其余函数：保持原名，只拼接参数内改写。
    if name == "IF" and len(pieces) == 3 and len(arg_types) == 3:
        # D-b5 五：IF 分支类型统一（g9 实测，见 _a2_unify_branch_decimals）。
        unified = _a2_unify_branch_decimals(pieces, [1, 2], arg_types[1:3])
        if unified is not None:
            pieces, unified_type = unified
            node.changed = True
            node.dtype = unified_type
            return _a2_assemble(ctx, node, pieces), node.dtype
    node.changed = any(child.changed for child, _ in pieces)
    node.dtype = _A2Type("unknown")
    return _a2_assemble(ctx, node, pieces), node.dtype


def _a2_mod_fold_args(ctx, node, pieces, arg_types):
    """MOD 实参的折叠/包裹：字符串字面量折叠（S5）、字符串参数折叠
    （D-b3 Y1）。返回 [(text, changed)]。"""
    wrapped = []
    for child, text in pieces:
        dtype = child.dtype
        changed = child.changed
        if dtype.cat == "text" and dtype.const:
            text = _a2_fold_const_string(ctx, text)
            changed = True
        elif dtype.cat == "pstr":
            text, _mode = _a2_param_fold(ctx, child.start)
            changed = True
        wrapped.append((text, changed))
    return wrapped


def _a2_subquery_type(ctx, node):
    """标量子查询结果类型：首投影项推断；单一字符串字面量投影视为
    常量（FE 折叠成字面量，参与 + - * % 时按字面量规则）。"""
    inner = ctx.statement[ctx.tokens[node.start].end:
                          ctx.tokens[node.end - 1].start]
    tokens = _tokens(inner)
    select_index = None
    for probe, token in enumerate(tokens):
        if token.kind == "word" and token.value.upper() == "SELECT":
            select_index = probe
            break
    if select_index is None:
        return _A2Type("unknown")
    cursor = select_index + 1
    depth = 0
    item_end = len(tokens)
    for probe in range(cursor, len(tokens)):
        token = tokens[probe]
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            if depth == 0:
                item_end = probe
                break
            depth -= 1
        elif depth == 0:
            if token.value == ",":
                item_end = probe
                break
            if token.kind == "word" and token.value.upper() in {
                    "FROM", "WHERE", "GROUP", "ORDER", "HAVING", "LIMIT",
                    "UNION", "EXCEPT", "INTERSECT", "WINDOW"}:
                item_end = probe
                break
    projection = inner[tokens[cursor].start:tokens[item_end - 1].end] \
        if cursor < item_end else ""
    projection = projection.strip()
    if not projection:
        return _A2Type("unknown")
    projection_tokens = _tokens(projection)
    if len(projection_tokens) == 1 \
            and projection_tokens[0].kind == "string":
        return _A2Type("text", const=True)
    if len(projection_tokens) == 1 and projection_tokens[0].kind == "symbol" \
            and projection_tokens[0].value == "?":
        # x2 实测：(SELECT ?) 绑定字符串时 FE 将常量子查询折叠成字面量
        # 参与算术（'abc' + 1 -> 1105）——按 pstr 参数语义走折叠载体。
        return _A2Type("pstr")
    if len(projection_tokens) == 1 \
            and projection_tokens[0].kind == "word" \
            and projection_tokens[0].value[:1].isdigit():
        return _A2Type("int")
    try:
        inferred = _infer_expression_type(projection, ctx.tables, ctx.aliases)
    except DorisError:
        return _A2Type("unknown")
    if inferred is None:
        return _A2Type("unknown")
    upper = _type_root(str(inferred)).upper()
    if upper in _A2_INT_ROOTS or upper == "BOOLEAN":
        return _A2Type("int", wrap64=True)
    if upper == "LARGEINT":
        return _A2Type("li")
    if upper in {"FLOAT", "DOUBLE", "REAL"}:
        return _A2Type("float")
    if upper in {"CHAR", "VARCHAR", "STRING", "TEXT"}:
        return _A2Type("text")
    if upper in {"DATE", "DATEV2"}:
        return _A2Type("date")
    if upper in {"DATETIME", "DATETIMEV2", "TIMESTAMP"}:
        return _A2Type("datetime")
    if upper.startswith("DECIMAL"):
        return _A2Type("dec", scale=2)
    return _A2Type("unknown")


def _a2_matching_paren_at(ctx, open_index, end):
    tokens = ctx.tokens
    depth = 0
    for j in range(open_index, end):
        token = tokens[j]
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth -= 1
            if depth == 0:
                return j
    return None


def _a2_parse_primary(ctx, index, end):
    tokens = ctx.tokens
    token = tokens[index]
    upper = _a2_word(ctx, index)
    # 括号：子查询（整体保留、内层排队扫描）或分组表达式。
    if token.kind == "symbol" and token.value == "(":
        close = _a2_matching_paren_at(ctx, index, end)
        if close is None:
            return None, index
        inner_first = _a2_word(ctx, index + 1)
        if inner_first in {"SELECT", "WITH"}:
            ctx.pending.append((index + 1, close))
            node = _A2Node("sub", index, close + 1,
                           _a2_token_text(ctx, index, close + 1))
            return node, close + 1
        inner, cursor = _a2_parse_expression(ctx, index + 1, close, 0)
        if inner is None or cursor != close:
            return None, index
        node = _A2Node("group", index, close + 1,
                       _a2_token_text(ctx, index, close + 1),
                       children=[inner])
        return node, close + 1
    if token.kind == "string":
        node = _A2Node("str", index, index + 1,
                       ctx.statement[token.start:token.end])
        return node, index + 1
    if token.kind == "symbol" and token.value == "?":
        node = _A2Node("param", index, index + 1, token.value)
        return node, index + 1
    if upper in {"NULL", "TRUE", "FALSE"}:
        node = _A2Node("null" if upper == "NULL" else "bool", index,
                       index + 1, token.value)
        return node, index + 1
    if upper == "EXISTS" and index + 1 < end \
            and tokens[index + 1].value == "(":
        close = _a2_matching_paren_at(ctx, index + 1, end)
        if close is not None:
            ctx.pending.append((index + 2, close))
            node = _A2Node("sub", index, close + 1,
                           _a2_token_text(ctx, index, close + 1))
            return node, close + 1
        return None, index
    if upper == "CASE":
        return _a2_parse_case(ctx, index, end)
    if token.kind == "word" and token.value[:1].isdigit():
        return _a2_parse_number(ctx, index, end)
    if token.kind == "symbol" and token.value == "." \
            and index + 1 < end and tokens[index + 1].kind == "word" \
            and tokens[index + 1].value[:1].isdigit():
        # 前导点小数字面量（.5）。
        node = _A2Node("num", index, index + 2,
                       _a2_token_text(ctx, index, index + 2))
        return node, index + 2
    if token.kind in {"word", "identifier"}:
        if index + 1 < end and tokens[index + 1].value == "(":
            return _a2_parse_function(ctx, index, end)
        # 限定名（t.col / db.t.col）或普通列。
        cursor = index + 1
        while cursor + 1 < end and tokens[cursor].value == "." \
                and tokens[cursor + 1].kind in {"word", "identifier"} \
                and not tokens[cursor + 1].value[:1].isdigit():
            cursor += 2
        node = _A2Node("col", index, cursor,
                       _a2_token_text(ctx, index, cursor))
        return node, cursor
    return None, index


def _a2_parse_number(ctx, index, end):
    tokens = ctx.tokens
    cursor = index + 1
    # 数字字面量（词法把 1.5E+3 拆成 word '.' word '+' word、把 1e-323 拆
    # 成 word '1e' '-' word '323'——词法不吸收指数符号）。
    while cursor + 1 < end:
        nxt = tokens[cursor]
        accumulated = ctx.statement[tokens[index].start:tokens[cursor - 1].end]
        if nxt.kind == "symbol" and nxt.value == "." \
                and tokens[cursor + 1].kind == "word" \
                and (tokens[cursor + 1].value[:1].isdigit()
                     or tokens[cursor + 1].value[:1] in {"E", "e"}):
            cursor += 2
            continue
        if nxt.kind == "symbol" and nxt.value in {"+", "-"} \
                and tokens[cursor + 1].kind == "word" \
                and tokens[cursor + 1].value[:1].isdigit() \
                and (accumulated.rstrip().endswith(("e", "E"))
                     or (tokens[cursor - 1].kind == "symbol"
                         and tokens[cursor - 1].value == ".")):
            cursor += 2
            continue
        break
    node = _A2Node("num", index, cursor,
                   _a2_token_text(ctx, index, cursor))
    return node, cursor


def _a2_parse_case(ctx, index, end):
    """CASE ... END：定位词序列后，逐段解析 WHEN/THEN/ELSE 子表达式。"""
    tokens = ctx.tokens
    depth = 0
    close = None
    for probe in range(index, end):
        token = tokens[probe]
        if token.kind != "word":
            continue
        upper = token.value.upper()
        if upper == "CASE":
            depth += 1
        elif upper == "END":
            depth -= 1
            if depth == 0:
                close = probe
                break
    if close is None:
        return None, index
    # 词序列（顶层 CASE 深度内的 CASE/WHEN/THEN/ELSE/END 下标）。
    marks = []
    depth = 0
    for probe in range(index, close + 1):
        token = tokens[probe]
        if token.kind != "word":
            continue
        upper = token.value.upper()
        if upper == "CASE":
            depth += 1
            if depth == 1:
                marks.append((probe, "CASE"))
        elif upper == "END":
            depth -= 1
            if depth == 0:
                marks.append((probe, "END"))
        elif depth == 1 and upper in {"WHEN", "THEN", "ELSE"}:
            marks.append((probe, upper))
    node = _A2Node("case", index, close + 1,
                   _a2_token_text(ctx, index, close + 1))
    children = []
    searched = len(marks) >= 2 and marks[1][1] == "WHEN" \
        and marks[1][0] == marks[0][0] + 1
    if not searched:
        # 简单 CASE：CASE 操作数 …
        operand_start = marks[0][0] + 1
        operand_end = marks[1][0] if len(marks) > 1 else close
        if operand_end > operand_start:
            child, cursor = _a2_parse_expression(ctx, operand_start,
                                                 operand_end, 0)
            if child is not None and cursor == operand_end:
                child.role = "operand"
                children.append(child)
    pending = None
    for kind_index, (mark, kind) in enumerate(marks):
        if kind == "WHEN":
            pending = mark + 1
        elif kind == "THEN" and pending is not None:
            child, cursor = _a2_parse_expression(ctx, pending, mark, 0)
            if child is not None and cursor == mark:
                child.role = "when"
                children.append(child)
            pending = None
            # THEN 值
            value_end = (marks[kind_index + 1][0]
                         if kind_index + 1 < len(marks) else close)
            child, cursor = _a2_parse_expression(ctx, mark + 1, value_end, 0)
            if child is not None and cursor == value_end:
                child.role = "then"
                children.append(child)
        elif kind == "ELSE":
            child, cursor = _a2_parse_expression(ctx, mark + 1, close, 0)
            if child is not None and cursor == close:
                child.role = "else"
                children.append(child)
    node.children = children
    return node, close + 1


def _a2_parse_function(ctx, index, end):
    """函数调用：参数按表达式解析；CAST(x AS T) / OVER 子句特判。"""
    tokens = ctx.tokens
    name = tokens[index].value
    upper = name.upper()
    close = _a2_matching_paren_at(ctx, index + 1, end)
    if close is None:
        return None, index
    cursor = close + 1
    over_span = None
    if cursor < end and _a2_word(ctx, cursor) == "OVER" \
            and cursor + 1 < end and tokens[cursor + 1].value == "(":
        over_close = _a2_matching_paren_at(ctx, cursor + 1, end)
        if over_close is None:
            return None, index
        over_span = (cursor, over_close)
        cursor = over_close + 1
    node = _A2Node("func", index, cursor,
                   _a2_token_text(ctx, index, cursor), name=upper,
                   unit=over_span, args_raw=[])
    children = []
    if upper == "CAST":
        arg, _arg_cursor = _a2_parse_expression(ctx, index + 2, close, 0)
        if arg is None:
            return None, index
        arg.role = "cast_value"
        children.append(arg)
        node.children = children
        return node, cursor
    body_start = index + 2
    body_end = close
    if body_start >= body_end:
        node.children = children
        if over_span is not None:
            _a2_parse_over(ctx, node, over_span)
        return node, cursor
    # 顶层逗号切分参数。
    spans = []
    depth = 0
    span_start = body_start
    for probe in range(body_start, body_end):
        token = tokens[probe]
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth -= 1
        elif depth == 0 and token.value == ",":
            spans.append((span_start, probe))
            span_start = probe + 1
    spans.append((span_start, body_end))
    for position, (span_start, span_end) in enumerate(spans):
        text_span = _a2_token_text(ctx, span_start, span_end)
        head_upper = _a2_word(ctx, span_start)
        if head_upper == "DISTINCT":
            node.op = "DISTINCT"
            rest_start = span_start + 1
            child, child_cursor = _a2_parse_expression(ctx, rest_start,
                                                       span_end, 0)
            if child is not None and child_cursor == span_end:
                child.role = "arg"
                children.append(child)
            else:
                children.append(_A2Node("raw", span_start, span_end,
                                        text_span))
            continue
        if head_upper == "ALL":
            # 聚合量词 ALL（g15 实测：SUM(ALL bi) 与 SUM(bi) 同类型规则）
            node.op = "ALL"
            rest_start = span_start + 1
            child, child_cursor = _a2_parse_expression(ctx, rest_start,
                                                       span_end, 0)
            if child is not None and child_cursor == span_end:
                child.role = "arg"
                children.append(child)
            else:
                children.append(_A2Node("raw", span_start, span_end,
                                        text_span))
            continue
        if head_upper == "INTERVAL" or text_span.strip() == "*":
            children.append(_A2Node("raw", span_start, span_end, text_span))
            continue
        child, child_cursor = _a2_parse_expression(ctx, span_start, span_end,
                                                   0)
        if child is not None and child_cursor == span_end:
            child.role = "arg"
            children.append(child)
        else:
            children.append(_A2Node("raw", span_start, span_end, text_span))
    node.children = children
    if over_span is not None:
        _a2_parse_over(ctx, node, over_span)
    return node, cursor


def _a2_parse_over(ctx, node, over_raw):
    """OVER 子句：PARTITION BY / ORDER BY 内的表达式作为子节点解析改写。"""
    tokens = ctx.tokens
    start, close = over_raw
    cursor = start + 1
    while cursor < close:
        upper = _a2_word(ctx, cursor)
        if upper in {"PARTITION", "ORDER"}:
            clause = upper
            cursor += 1
            if _a2_word(ctx, cursor) == "BY":
                cursor += 1
            while cursor < close:
                token_upper = _a2_word(ctx, cursor)
                if token_upper in {"PARTITION", "ORDER"} \
                        or tokens[cursor].value == ")":
                    break
                child, child_cursor = _a2_parse_expression(ctx, cursor,
                                                           close, 0)
                if child is None or child_cursor <= cursor:
                    cursor += 1
                    continue
                child.role = "over"
                node.children.append(child)
                cursor = child_cursor
                if clause == "ORDER" and cursor < close \
                        and _a2_word(ctx, cursor) in {"ASC", "DESC"}:
                    cursor += 1
                if cursor < close and _a2_word(ctx, cursor) == "NULLS":
                    cursor += 2
                if cursor < close and tokens[cursor].value == ",":
                    cursor += 1
            continue
        cursor += 1



class _A2Bail(Exception):
    """解析深度/意外结构越界：该表达式保持原样（S11 显式上限）。"""


_A2_MAX_DEPTH = 200
# D-b5 H：单个表达式子树顶层 ± / * / % / DIV / MOD 运算符数上限（实测
# 19030 混合优先级链 1494 可执行、1495 起真实 1105；真实限制是表达式树
# 深度 <600——纯 ± 链约 600 个运算符即报错，compat 按顶层运算符计数，
# 两种形状的分界存在差异，见 docs/doris.md）。
_A2_MAX_EXPRESSION_OPERATORS = 1494
_A2_ARITH_SYMBOLS = {"+", "-", "*", "/", "%"}


def _a2_span_arith_operators(tokens: list, start: int, end: int) -> int:
    """子树 token 区间内顶层算术运算符数（括号内的属于子表达式）。"""
    count = 0
    depth = 0
    for k in range(start, end):
        token = tokens[k]
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth -= 1
        elif depth == 0 and (
                (token.kind == "symbol" and token.value in _A2_ARITH_SYMBOLS)
                or (token.kind == "word"
                    and token.value.upper() in {"DIV", "MOD"})):
            count += 1
    return count


def _virtual_relation_columns(session: DorisSession, body: str,
                              depth: int = 0) -> list[tuple[str, str | None]] | None:
    """派生表 / CTE 体的输出列 (name, type) 推断（D-b5 E，g15 实测）：
    内层投影是 DATE/DATETIME 族表达式时，外层算术必须按紧凑数语义
    （ABS(nd) -> 20240201、nd DIV 7 -> 2891447）。"""
    tokens = _tokens(body)
    if not tokens or tokens[0].kind != "word" \
            or tokens[0].value.upper() not in {"SELECT", "WITH"}:
        return None
    if depth > 4:
        return None
    try:
        tables, aliases = _referenced_tables(session, body)
    except DorisError:
        return None
    if depth < 4:
        for name_lower, record in _virtual_relation_records(
                session, body, depth=depth + 1).items():
            if name_lower not in aliases:
                aliases[name_lower] = record
    depth_marker = 0
    from_token = None
    for token in tokens[1:]:
        if token.value == "(":
            depth_marker += 1
        elif token.value == ")":
            depth_marker -= 1
        elif depth_marker == 0 and token.kind == "word" \
                and token.value.upper() == "FROM":
            from_token = token
            break
    projection = body[tokens[0].end:
                      from_token.start if from_token else len(body)].strip()
    projection = re.sub(r"(?is)^DISTINCT\s+", "", projection)
    columns: list[tuple[str, str | None]] = []
    for item in _split_top_level(projection):
        item = item.strip()
        if not item:
            return None
        try:
            output_name, kind, alias_start, _alias_end = \
                _qualify_item_info(item)
        except DorisError:
            return None
        expression = item[:alias_start].strip() if alias_start is not None \
            else item
        if not expression:
            return None
        try:
            inferred = _infer_expression_type(expression, tables, aliases,
                                              _shape_context=True)
        except DorisError:
            inferred = None
        columns.append((output_name, inferred))
    return columns


def _virtual_relation_records(session: DorisSession, statement: str,
                              depth: int = 0) -> dict[str, dict]:
    """派生表 `(SELECT …) alias` 与顶层 `WITH name AS (SELECT …)` 的
    别名 → 合成表记录（列类型推断），供算术改写的列类型解析使用
    （D-b5 E）。仅当别名未被基表占用时由调用方注入。"""
    records: dict[str, dict] = {}
    tokens = _tokens(statement)
    # 顶层 WITH 定义的 CTE。
    if tokens and tokens[0].kind == "word" \
            and tokens[0].value.upper() == "WITH" and depth == 0:
        position = 1
        if position < len(tokens) and tokens[position].kind == "word" \
                and tokens[position].value.upper() == "RECURSIVE":
            position += 1
        while position < len(tokens):
            if tokens[position].kind not in {"word", "identifier"}:
                break
            name = tokens[position].value.casefold()
            position += 1
            output_names = None
            if position < len(tokens) and tokens[position].value == "(":
                names_open = position
                while position < len(tokens) and tokens[position].value != ")":
                    position += 1
                output_names = [token.value for token
                                in tokens[names_open + 1:position]
                                if token.kind in {"word", "identifier"}]
                position += 1
            position += 1  # AS
            if position >= len(tokens):
                break
            open_index = position
            body_depth = 0
            while position < len(tokens):
                if tokens[position].value == "(":
                    body_depth += 1
                elif tokens[position].value == ")":
                    body_depth -= 1
                    if body_depth == 0:
                        break
                position += 1
            body = statement[tokens[open_index + 1].start:tokens[position].start]
            columns = _virtual_relation_columns(session, body, depth)
            if columns is not None:
                if output_names is not None \
                        and len(output_names) == len(columns):
                    columns = [(output_names[index], inferred)
                               for index, (_name, inferred)
                               in enumerate(columns)]
                records[name] = {"columns": [
                    {"name": name, "type": inferred}
                    for name, inferred in columns], "_cte": True}
            position += 1
            if position < len(tokens) and tokens[position].value == ",":
                position += 1
                continue
            break
    # 派生表：( SELECT … ) alias —— FROM/JOIN 关系位。
    for _keyword, first_index in _relation_positions(tokens,
                                                     {"FROM", "JOIN"}):
        if first_index >= len(tokens) or tokens[first_index].value != "(":
            continue
        close = _matching_paren(tokens, first_index)
        if close is None:
            continue
        alias_index = close + 1
        if alias_index < len(tokens) and tokens[alias_index].kind == "word" \
                and tokens[alias_index].value.upper() == "AS":
            alias_index += 1
        if alias_index >= len(tokens) or tokens[alias_index].kind \
                not in {"word", "identifier"}:
            continue
        alias = tokens[alias_index].value.casefold()
        if alias in records or alias in _QUALIFY_NON_ALIAS_KEYWORDS:
            continue
        body = statement[tokens[first_index + 1].start:tokens[close].start]
        columns = _virtual_relation_columns(session, body, depth)
        if columns is not None:
            records[alias] = {"columns": [
                {"name": name, "type": inferred}
                for name, inferred in columns], "_cte": True}
    return records


def _rewrite_arithmetic_impl(session: DorisSession, statement: str,
                             parameter_values, context) -> str:
    """D-b4：单遍结构化改写。扫描语句 token 流，对每个表达式起点做
    优先级解析，得到带类型的表达式树后只拼接需要改动的子树；标量子
    查询等内层区域排队补扫（线性，S11；深度上限 200，超出保持原样）。"""
    tokens = _tokens(statement)
    if len(tokens) < 2:
        return statement
    tables, aliases = _referenced_tables(session, statement)
    for name_lower, record in _virtual_relation_records(
            session, statement).items():
        if name_lower not in aliases:
            aliases[name_lower] = record
            tables.append(record)
    if context is not None:
        _kind, alias, record = context
        tables.append(record)
        if alias:
            aliases[alias.casefold()] = record
    param_prefix = [0] * (len(tokens) + 1)
    for index, token in enumerate(tokens):
        param_prefix[index + 1] = param_prefix[index] + (
            1 if token.kind == "symbol" and token.value == "?" else 0)
    ctx = _A2Context(session, statement, tokens, tables, aliases,
                     parameter_values, param_prefix)
    depths = _comparison_paren_depths(tokens)
    projection_items = _projection_item_spans(tokens, depths)
    rewrite_token_spans: list[tuple[int, int]] = []
    replacements: list[tuple[int, int, str]] = []

    # UPDATE SET 赋值号位置：`SET col = expr` 的 `=` 不是比较运算符——
    # 表达式扫描不得从赋值列名处起点吸收 `=`（g11 实测 SET v = 1 || 0
    # 是赋值 1||0 而非布尔 (v=1)||0）。
    assign_eq_indexes = set()
    if tokens and tokens[0].kind == "word" \
            and tokens[0].value.upper() == "UPDATE":
        set_index = None
        for probe, token in enumerate(tokens):
            if token.kind == "word" and token.value.upper() == "SET":
                set_index = probe
                break
        if set_index is not None:
            depth = 0
            for probe in range(set_index + 1, len(tokens)):
                token = tokens[probe]
                if token.value == "(":
                    depth += 1
                elif token.value == ")":
                    depth -= 1
                elif depth == 0 and token.kind == "word" \
                        and token.value.upper() in {"WHERE", "ORDER",
                                                    "LIMIT"}:
                    break
                elif depth == 0 and token.value == "=":
                    assign_eq_indexes.add(probe)
                elif depth == 0 and token.value == ",":
                    pass

    def scan(lo, hi, depth=0):
        if depth > _A2_MAX_DEPTH:
            return
        index = lo
        while index < hi:
            if (index + 1 < hi and index + 1 in assign_eq_indexes
                    and tokens[index].kind in {"word", "identifier"}):
                # SET 赋值列名：跳过，让值表达式从 '=' 之后开始解析。
                index += 2
                continue
            if not _a2_is_expression_start(ctx, index, hi):
                index += 1
                continue
            node = None
            next_index = index + 1
            try:
                node, next_index = _a2_parse_expression(ctx, index, hi, 0)
            except RecursionError:
                node = None
                next_index = index + 1
            if node is None or next_index <= index:
                index += 1
                continue
            # D-b5 H：表达式规模显式计数（实测 19030：混合优先级链 1494 个
            # 运算符可执行、1495 起真实报 1105 'The depth of the expression
            # tree is too big, make it less than 600'）——超限响亮报错而非
            # 悄悄退回 SQLite 语义；分界数值写进文档。
            if _a2_span_arith_operators(tokens, node.start, node.end) \
                    > _A2_MAX_EXPRESSION_OPERATORS:
                raise DorisError(
                    "The depth of the expression tree is too big, "
                    "make it less than 600", code=1105, sqlstate="HY000")
            try:
                text, _dtype = _a2_build(ctx, node)
            except DorisError:
                raise
            except RecursionError:
                # D-b5 H：构建递归超限（约 1000 层的深树）整段保持原样
                # （SQLite 语义）——只捕获 RecursionError，不再吞掉引擎
                # 自身缺陷。
                text = node.text
            if text != node.text:
                start_char = tokens[node.start].start
                end_char = tokens[node.end - 1].end
                replacements.append((start_char, end_char, text))
                rewrite_token_spans.append((node.start, node.end - 1))
            index = next_index

    scan(0, len(tokens))
    guard = 0
    while ctx.pending and guard < 64:
        guard += 1
        lo, hi = ctx.pending.pop()
        scan(lo, hi)
    if not replacements:
        return statement
    if projection_items and rewrite_token_spans:
        # 投影列标签 = 改写前的表达式原文（显式/隐式别名保持）。
        replacements.extend(_projection_alias_replacements(
            statement, tokens, projection_items, rewrite_token_spans))
    return _apply_replacements(statement, replacements)


def _arith_substitute_string_literals(statement: str, tokens: list[_Token],
                                      start: int, end: int) -> str:
    """D-b D：把 + - * 表达式片段内的字符串字面量替换为数值 token（整数
    字面量形式按整数运算、其它可解析形式按浮点；含 Unicode 数字（非
    ASCII 数字）的字面量按实测折叠为 NULL）。任一不可解析字面量报 1105
    `string literal … cannot be cast to double`。返回替换后的片段文本。"""
    pieces: list[str] = []
    for index in range(start, end):
        token = tokens[index]
        if token.kind != "string":
            pieces.append(statement[token.start:token.end])
            continue
        inner = token.value
        if inner.startswith("'") and inner.endswith("'") and len(inner) >= 2:
            inner = inner[1:-1]
        if any((not ch.isascii()) and ch.isdigit() for ch in inner):
            pieces.append("NULL")
            continue
        parsed = _strict_string_number(inner)
        if parsed is None:
            raise DorisError(
                # x1 实测：消息内字面量为去转义形态（'' -> '）。
                f"string literal '{inner.replace(chr(39) * 2, chr(39))}'"
                f" cannot be cast to double",
                code=1105, sqlstate="HY000")
        pieces.append(parsed[1])
    return "".join(pieces)


def _fold_param_text(value: str, *, integer: bool) -> str:
    """D-b3 Y1：字符串参数的算术折叠（19030 服务端 prepared 实测）。

    integer=True 且值为整数字面量形式（[+-]?[0-9]+）-> 整数 token
    （'01' -> '1'、'+1' -> '1'、'9007199254740993' 原样，精确 BIGINT）；
    其它可解析形式 -> DOUBLE token（'1e2' 原样，SQLite 解析为 REAL）；
    整数字面量形式的 DOUBLE 折叠 -> repr(float(...))（'1' -> '1.0'）；
    Unicode 数字（'١'）-> NULL token（实测 ? + 1 绑 '١' -> NULL）；
    无法解析 -> DorisError 1105（消息同字面量算术，值保留原文如 ' 1 '）。"""
    if any((not ch.isascii()) and ch.isdigit() for ch in value):
        return "NULL"
    if _ARITH_STRICT_INT.fullmatch(value):
        if integer:
            return str(int(value))
        return repr(float(value))
    parsed = _strict_string_number(value)
    if parsed is None:
        raise DorisError(
            f"string literal '{value}' cannot be cast to double",
            code=1105, sqlstate="HY000")
    return parsed[1]


def _arith_fold_string_params(statement: str, tokens: list[_Token],
                              left_start: int, index: int, right_end: int,
                              left_cat, left_kind, right_cat, right_kind,
                              parameter_values, param_prefix, operator: str,
                              ) -> str | None:
    """D-b3 Y1：+ - * % 中字符串参数的折叠改写文本。返回 None 表示不
    适用（对侧是列 -> 维持列值规则；无字符串参数；无参数值）。`?` 以
    DORIS_FOLD_PARAM(?)/DORIS_FOLD_PARAM_D(?) 保留（数量与次序不变），
    运行时按字面量规则返回整数/DOUBLE/NULL；无法解析在改写期报 1105
    （EXECUTE 阶段，消息同字面量算术）。"""
    left_param = left_kind == "param-str"
    right_param = right_kind == "param-str"
    if not left_param and not right_param:
        return None
    other_kind = right_kind if left_param else left_kind
    other_cat = right_cat if left_param else left_cat
    if other_kind == "column":
        return None

    def param_mode(side_start: int) -> str:
        value = parameter_values[param_prefix[side_start]]
        if not isinstance(value, str):
            return "keep"
        if any((not ch.isascii()) and ch.isdigit() for ch in value):
            return "null"
        if _ARITH_STRICT_INT.fullmatch(value):
            return "int"
        if _strict_string_number(value) is None:
            raise DorisError(
                f"string literal '{value}' cannot be cast to double",
                code=1105, sqlstate="HY000")
        return "double"

    def fold_call(side_start: int, mode: str) -> str:
        function = "DORIS_FOLD_PARAM" if mode == "int" \
            else "DORIS_FOLD_PARAM_D"
        flag = "1" if mode == "int" else "0"
        raw = statement[tokens[side_start].start:tokens[side_start].end]
        return f"{function}({raw}, {flag})"

    left_mode = param_mode(left_start) if left_param else None
    right_mode = param_mode(index + 1) if right_param else None
    if left_param and right_param:
        # ? + ? 实测 ['1','2'] -> 3.0（DOUBLE），即便两侧都是整数形式。
        left_mode = right_mode = "double"
    else:
        # 单参数：对侧为整数字面量且参数值为整数形式 -> int（精确/回绕
        # 经 DORIS_INT_*）；其余（小数字面量/另一参数）-> double。
        other_int_literal = other_kind == "number" and other_cat == "int"
        if not other_int_literal:
            if left_mode == "int":
                left_mode = "double"
            if right_mode == "int":
                right_mode = "double"

    def piece(side_start: int, side_end: int, param: bool, mode: str) -> str:
        if param:
            if mode in {"int", "double"}:
                return fold_call(side_start, mode)
            return fold_call(side_start, "double")
        return statement[tokens[side_start].start:tokens[side_end - 1].end]

    left_piece = piece(left_start, index, left_param, left_mode or "double")
    right_piece = piece(index + 1, right_end, right_param, right_mode or "double")
    use_int = ((left_param and left_mode == "int")
               or (right_param and right_mode == "int")) \
        and not (left_param and right_param)
    if use_int:
        wrap = {"+": "DORIS_INT_ADD", "-": "DORIS_INT_SUB",
                "*": "DORIS_INT_MUL", "%": "DORIS_MOD"}[operator]
        return f"{wrap}(({left_piece}), ({right_piece}))"
    if operator == "%":
        # DOUBLE 模式的 % 用 DORIS_MOD（SQLite 原生 % 截成整数）。
        return f"DORIS_MOD(({left_piece}), ({right_piece}))"
    return f"{left_piece} {operator} {right_piece}"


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
                    # D-b4 g6：日期/时间类型的表达式操作数（CAST(d AS
                    # DATE)、COALESCE(d, d)、CASE…END 等）按日期列语义
                    # 比较（DORIS_DT_KEY 紧凑键，实测 = 20240131 命中）。
                    for operand in (left, right):
                        if operand is not None and operand["kind"] == "expr":
                            expr_text = statement[operand["start"]:
                                                  operand["end"]]
                            try:
                                inferred = _infer_expression_type(
                                    expr_text, tables, aliases)
                            except DorisError:
                                inferred = None
                            if inferred is not None:
                                root = _type_root(str(inferred)).upper()
                                if root in {"DATE", "DATEV2"}:
                                    operand["kind"] = "column"
                                    operand["root"] = "DATE"
                                elif root in {"DATETIME", "DATETIMEV2",
                                              "TIMESTAMP"}:
                                    operand["kind"] = "column"
                                    operand["root"] = "DATETIME"
                    rewritten = _comparison_pair_rewrite(
                        session, statement, left, right, operator_text)
                    if rewritten is not None:
                        replacements.append(
                            (left["start"], right["end"], rewritten))
                        rewrite_token_spans.append((left["start_index"],
                                                    right_next - 1))
                        index = right_next
                        continue
                else:
                    # D-b3 Y2（镜像）：字符串参数 × 数值表达式（右操作数
                    # 为表达式时分类器返回 None）。
                    handled = _comparison_expr_pair_rewrite_mirrored(
                        session, statement, tokens, left, index, operator_text,
                        operator_end, tables, aliases, parameter_values,
                        param_prefix)
                    if handled is not None:
                        span, next_index, token_span = handled
                        replacements.append(span)
                        rewrite_token_spans.append(token_span)
                        index = next_index
                        continue
            else:
                # D-b3 Y2：数值表达式 × 字符串参数（左操作数为表达式时
                # 分类器返回 None；19030 服务端 prepared 实测）。
                handled = _comparison_expr_pair_rewrite(
                    session, statement, tokens, index, operator_text,
                    operator_end, tables, aliases, parameter_values,
                    param_prefix)
                if handled is not None:
                    span, next_index, token_span = handled
                    replacements.append(span)
                    rewrite_token_spans.append(token_span)
                    index = next_index
                    continue
                # D-b4 g6：日期/时间类型表达式 × 数值（CAST(d AS DATE) =
                # 20240131、COALESCE(d, d) = 20240131 -> 紧凑键比较）。
                handled = _comparison_date_expr_pair_rewrite(
                    session, statement, tokens, index, operator_text,
                    operator_end, tables, aliases)
                if handled is not None:
                    span, next_index, token_span = handled
                    replacements.append(span)
                    rewrite_token_spans.append(token_span)
                    index = next_index
                    continue
        index += 1
    if projection_items and rewrite_token_spans:
        replacements.extend(_projection_alias_replacements(
            statement, tokens, projection_items, rewrite_token_spans))
    return _apply_replacements(statement, replacements)


_INTERVAL_OPERATOR_UNITS = {"YEAR", "QUARTER", "MONTH", "WEEK", "DAY",
                            "HOUR", "MINUTE", "SECOND", "MICROSECOND"}
_INTERVAL_FAMILY_FUNCTIONS = {
    "DATE_ADD": (False, "DAY"),
    "days_add": (False, "DAY"),
    "date_add": (False, "DAY"),
    "ADDDATE": (False, "DAY"),
    "add_date": (False, "DAY"),
    "SUBDATE": (True, "DAY"),
    "sub_date": (True, "DAY"),
    "DATE_SUB": (True, "DAY"),
    "date_sub": (True, "DAY"),
    "years_add": (False, "YEAR"),
    "years_sub": (True, "YEAR"),
    "months_add": (False, "MONTH"),
    "months_sub": (True, "MONTH"),
    "days_sub": (True, "DAY"),
    "hours_add": (False, "HOUR"),
    "hours_sub": (True, "HOUR"),
    "minutes_add": (False, "MINUTE"),
    "minutes_sub": (True, "MINUTE"),
    "seconds_add": (False, "SECOND"),
    "seconds_sub": (True, "SECOND"),
}
# A2 解析器把函数名统一成大写（node.name=upper），家族表按大写键查。
_INTERVAL_FAMILY_UPPER = {key.upper(): value for key, value
                          in _INTERVAL_FAMILY_FUNCTIONS.items()}


def _strip_projection_label_comments(text: str) -> str:
    """投影标签用：去掉项文本中的块/行注释（真实 Doris 的列标签不含
    注释，g15 实测 `SELECT /* c */ (d + INTERVAL 1 DAY) + 0` 的标签是
    `(d + INTERVAL 1 DAY) + 0`）。字符串/标识符引号内不剥离。"""
    output: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if text.startswith("/*", index):
            end = text.find("*/", index + 2)
            index = length if end < 0 else end + 2
            continue
        if char == "-" and text.startswith("--", index):
            end = text.find("\n", index)
            index = length if end < 0 else end + 1
            continue
        if char == "#":
            end = text.find("\n", index)
            index = length if end < 0 else end + 1
            continue
        if char in "'\"`":
            start = index
            _value, index = _quoted(text, index, string_literal=char == "'")
            output.append(text[start:index])
            continue
        output.append(char)
        index += 1
    return "".join(output)


_ARITH_UNARY_PLUS_PREV_SYMBOLS = {"(", ",", "=", "<", ">", "<=", ">=",
                                  "<>", "!=", "<=>", "+", "-", "*", "/",
                                  "%", "||", "&", "|", ";"}


def _rewrite_unary_plus_string_const(session: DorisSession, statement: str
                                     ) -> str:
    """g2 实测：`+'7'` 在真实 Doris 是常量折叠——值 7 且列标签是 7。
    一元 + 后跟字符串字面量折叠为数值 token（不注册改写 span，投影标签
    随新文本成为折叠常量）；不可解析报 1105（消息同字面量算术）。前驱是
    操作数的二元 + 不动。"""
    for _round in range(8):
        tokens = _tokens(statement)
        replacements: list[tuple[int, int, str]] = []
        for index, token in enumerate(tokens):
            if token.kind != "symbol" or token.value != "+":
                continue
            if index == 0 or index + 1 >= len(tokens) \
                    or tokens[index + 1].kind != "string":
                continue
            prev = tokens[index - 1]
            unary = (prev.kind == "word"
                     and prev.value.upper() in _ARITH_BOUNDARY_WORDS) \
                or (prev.kind == "symbol"
                    and prev.value in _ARITH_UNARY_PLUS_PREV_SYMBOLS)
            if not unary:
                continue
            folded = _fold_param_text(tokens[index + 1].value, integer=True)
            replacements.append((token.start, tokens[index + 1].end, folded))
        if not replacements:
            return statement
        statement = _apply_replacements(statement, replacements)
    return statement


def _rewrite_interval_arithmetic(session: DorisSession, statement: str) -> str:
    """D-b2 E2：`x + INTERVAL n unit` / `x - INTERVAL n unit` 改写为
    DORIS_INTERVAL_ADD/SUB；DATE_ADD(x, INTERVAL n unit) 等函数形式改写
    为 3 参调用。`?` 数量与次序不变。函数形式先行（内层改写产物会成为
    运算符形式左操作数的原文），两段各自基于全文重新分词，避免偏移重叠。

    D-b5 D（g6/g15 实测 121+9 格）：投影列标签 = 原语句表达式原文
    （不含注释）——INTERVAL 载体不得泄漏进标签。为文本发生变化的投影项
    补 `AS "原文"`；显式/隐式别名与未变化项保持。"""
    if "INTERVAL" not in statement.upper() \
            and "TIMESTAMPADD" not in statement.upper():
        return statement
    original_tokens = _tokens(statement)
    original_items = _projection_item_spans(
        original_tokens, _comparison_paren_depths(original_tokens))
    original_texts = [
        statement[original_tokens[item_start].start:
                  original_tokens[item_end - 1].end]
        for item_start, item_end in original_items]
    rewritten = _rewrite_interval_functions(session, statement)
    for _ in range(8):
        next_statement = _rewrite_interval_operators(session, rewritten)
        if next_statement == rewritten:
            break
        rewritten = next_statement
    # 嵌套函数形式（DATE_ADD(DATE_ADD(…, INTERVAL …), INTERVAL …)，g15
    # 实测）：外层先行改写后内层留在载体实参里，再跑一轮函数形式。
    for _ in range(8):
        next_statement = _rewrite_interval_functions(session, rewritten)
        if next_statement == rewritten:
            break
        rewritten = next_statement
        for _round in range(8):
            operators_next = _rewrite_interval_operators(session, rewritten)
            if operators_next == rewritten:
                break
            rewritten = operators_next
    if rewritten == statement or not original_items:
        return rewritten
    new_tokens = _tokens(rewritten)
    new_items = _projection_item_spans(
        new_tokens, _comparison_paren_depths(new_tokens))
    if len(new_items) != len(original_items):
        return rewritten
    alias_replacements: list[tuple[int, int, str]] = []
    for (item_start, item_end), original_text in zip(new_items,
                                                     original_texts):
        item_char_start = new_tokens[item_start].start
        item_char_end = new_tokens[item_end - 1].end
        item_text = rewritten[item_char_start:item_char_end]
        if item_text == original_text or not item_text.strip():
            continue
        label = _strip_projection_label_comments(original_text).strip()
        try:
            _output_name, kind, alias_start, alias_end = \
                _qualify_item_info(item_text)
            original_kind = _qualify_item_info(original_text)[1]
        except DorisError:
            continue
        if kind == "explicit_as" and _output_name != label \
                and original_kind != "explicit_as":
            # 运算符形式 pass 用改写中文本补的机器别名不是原文——校正为
            # 原文标签（用户显式别名保持）。
            expr_part = item_text[:alias_start].rstrip()
            quoted = '"' + label.replace('"', '""') + '"'
            alias_replacements.append((item_char_start, item_char_end,
                                       expr_part + " AS " + quoted))
            continue
        if kind in {"explicit_as", "implicit"}:
            continue
        if not label:
            continue
        quoted = '"' + label.replace('"', '""') + '"'
        alias_replacements.append((item_char_end, item_char_end,
                                   f" AS {quoted}"))
    if not alias_replacements:
        return rewritten
    return _apply_replacements(rewritten, alias_replacements)


def _rewrite_interval_functions(session: DorisSession, statement: str) -> str:
    """函数形式：DATE_ADD/DATE_SUB/date_add/date_sub/days_add/years_add/
    months_add/months_sub/hours_add/hours_sub。带 INTERVAL 的 3 参写法
    改写为 DORIS_INTERVAL_ADD/SUB(值, 数量, '单位')；字面量基座 + 字面量
    数量在改写期直接求值（NULL/1105 与真实一致）；DATE_ADD 的 2 参旧写法
    (x, n) 按 DAY 处理。"""
    tokens = _tokens(statement)
    replacements: list[tuple[int, int, str]] = []
    rewrite_spans: list[tuple[int, int]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.kind == "word":
            if token.value.upper() == "TIMESTAMPADD" \
                    and index + 1 < len(tokens) \
                    and tokens[index + 1].value == "(":
                # D-b5 F（g15 实测）：TIMESTAMPADD(unit, n, base) ≡
                # DATE_ADD(base, INTERVAL n unit)。仅当基座是列引用/
                # 表达式（首字符非引号/数字）时改写——字符串字面量基座
                # 的输出是 DATETIME 文本（含小数秒），保留既有 TIMESTAMPADD
                # 语义（test_datetime 实测）。
                close = _matching_paren(tokens, index + 1)
                if close is not None and close > index + 2:
                    inner = statement[tokens[index + 2].start:
                                      tokens[close - 1].end]
                    parts = _split_top_level(inner)
                    base_text = parts[2].strip() if len(parts) == 3 else ""
                    if len(parts) == 3 and base_text \
                            and base_text[0] not in {"'", '"'} \
                            and not base_text[0].isdigit():
                        unit_text = parts[0].strip().strip("'\"").upper()
                        amount_text = parts[1].strip()
                        value_text = base_text
                        replacements.append(
                            (token.start, tokens[close].end,
                             _interval_call_replacement(
                                 session, value_text, amount_text,
                                 unit_text, negative=False)))
                        rewrite_spans.append((index, close))
                        index = close + 1
                        continue
            family = _INTERVAL_FAMILY_FUNCTIONS.get(token.value) \
                or _INTERVAL_FAMILY_FUNCTIONS.get(token.value.upper())
            if family is not None and index + 1 < len(tokens) \
                    and tokens[index + 1].value == "(":
                close = _matching_paren(tokens, index + 1)
                if close is not None and close > index + 2:
                    negative, default_unit = family
                    upper = token.value.upper()
                    inner = statement[tokens[index + 2].start:
                                      tokens[close - 1].end]
                    sub_tokens = _tokens(inner)
                    interval_indexes = [
                        k for k, st in enumerate(sub_tokens)
                        if st.kind == "word"
                        and st.value.upper() == "INTERVAL"
                        and _top_level_interval(sub_tokens, k)]
                    if len(interval_indexes) > 1:
                        # DATE_ADD(x, INTERVAL 1 DAY, INTERVAL 1 DAY) 实测
                        # 报 "Can not found function 'DATE_ADD' with 3
                        # arguments"。嵌套 DATE_ADD(DATE_ADD(…, INTERVAL …),
                        # INTERVAL …) 的内层 INTERVAL 不在顶层（D-b5 g15
                        # 实测真实可执行）。
                        raise DorisError(
                            f"Can not found function '{upper}' with "
                            f"{len(interval_indexes) + 1} arguments",
                            code=1105, sqlstate="HY000")
                    if interval_indexes:
                        j = interval_indexes[0]
                        span = _interval_amount_span(sub_tokens, j)
                        if span is not None:
                            amount_idx, unit_idx = span
                            amount_text = inner[sub_tokens[amount_idx].start:
                                                sub_tokens[unit_idx].start]
                            amount_text = amount_text.strip()
                            unit_text = sub_tokens[unit_idx].value.upper()
                            value_text = inner[:sub_tokens[j].start]
                            value_text = value_text.rstrip(", ").strip()
                            replacements.append(
                                (token.start, tokens[close].end,
                                 _interval_call_replacement(
                                     session, value_text, amount_text,
                                     unit_text, negative)))
                            rewrite_spans.append((index, close))
                            index = close + 1
                            continue
                    elif upper in {"DATE_ADD", "DATE_SUB", "date_add",
                                   "date_sub"}:
                        # 2 参形式 DATE_ADD(x, n)：n 在第二参。
                        parts = inner.rsplit(",", 1)
                        value_text = parts[0].strip()
                        amount_text = (parts[1].strip() if len(parts) > 1
                                       else "1")
                        function = ("DORIS_INTERVAL_SUB" if upper in
                                    {"DATE_SUB", "date_sub"}
                                    else "DORIS_INTERVAL_ADD")
                        new_call = (f"{function}(({value_text}), "
                                    f"({amount_text}), 'DAY')")
                        replacements.append((token.start, tokens[close].end,
                                             new_call))
                        rewrite_spans.append((index, close))
                        index = close + 1
                        continue
        index += 1
    if replacements and rewrite_spans:
        # 投影列标签保持原文（DATE_ADD(x, INTERVAL n unit) 等不暴露内部名）。
        depths = _comparison_paren_depths(tokens)
        projection_items = _projection_item_spans(tokens, depths)
        if projection_items:
            replacements.extend(_interval_projection_aliases(
                statement, tokens, projection_items, rewrite_spans))
    return _apply_replacements(statement, replacements)


def _interval_call_replacement(session: DorisSession, value_text: str,
                               amount_text: str, unit_text: str,
                               negative: bool) -> str:
    """字面量基座 + 字面量数量 → 改写期直接求值/报 1105（与真实 Doris
    一致）；其余 → DORIS_INTERVAL_ADD/SUB 调用。整数基座按 int 传入
    （真实 Doris：int 基座结果为 DATETIME 文本）。"""
    literal_value = (value_text[:1] in {"'", '"'} or value_text[:1].isdigit()) \
        and "(" not in value_text
    literal_amount = amount_text[:1].isdigit() or amount_text[:1] in {"+", "-"}
    if literal_value and literal_amount:
        # 局部导入规避 session <-> sql 循环导入。
        from .session import _interval_add
        value = value_text.strip("\"'")
        if value.isdigit():
            value = int(value)
        try:
            result_text = _interval_add(
                value, amount_text, unit_text, negative=negative,
                timezone=session._timezone)
        except DorisError:
            raise
        return "NULL" if result_text is None else "'" + result_text + "'"
    function = "DORIS_INTERVAL_SUB" if negative else "DORIS_INTERVAL_ADD"
    return (f"{function}(({value_text}), ({amount_text}), '{unit_text}')")


def _top_level_interval(sub_tokens: list, index: int) -> bool:
    """sub_tokens 中 index 处的 INTERVAL 是否在参数顶层（嵌套
    DATE_ADD(DATE_ADD(d, INTERVAL 1 DAY), INTERVAL 1 DAY) 的内层
    INTERVAL 属于子调用，不算外层参数——g15 实测真实可执行）。"""
    depth = 0
    for k in range(index):
        if sub_tokens[k].value == "(":
            depth += 1
        elif sub_tokens[k].value == ")":
            depth -= 1
    return depth == 0


def _interval_right_operand_end(tokens: list, start: int) -> int:
    """左 INTERVAL 形式 `INTERVAL n unit + x` 的右操作数终点（含）：
    函数调用整体吸收，其余吸收到顶层比较/布尔/子句边界为止。"""
    if start < len(tokens) and tokens[start].kind in {"word", "identifier"} \
            and start + 1 < len(tokens) and tokens[start + 1].value == "(":
        close = _matching_paren(tokens, start + 1)
        if close is not None:
            return close
    depths = _comparison_paren_depths(tokens)
    stop_depth = depths[start] if start < len(depths) else 0
    k = start
    while k < len(tokens):
        depth = depths[k]
        if depth < stop_depth:
            break
        token = tokens[k]
        if depth == stop_depth and (
                token.value in {")", ",", ";"}
                or (token.kind == "symbol" and token.value in
                    {"=", "<", ">", "<=", ">=", "<>", "!=", "<=>"})
                or (token.kind == "word" and token.value.upper() in
                    {"AND", "OR", "NOT", "XOR", "FROM", "WHERE", "GROUP",
                     "ORDER", "LIMIT", "HAVING", "THEN", "ELSE", "END",
                     "AS", "LIKE", "IN", "IS", "BETWEEN", "UNION",
                     "INTERSECT", "EXCEPT", "ON"})):
            break
        k += 1
    return k - 1 if k > start else start


def _rewrite_interval_operators(session: DorisSession, statement: str) -> str:
    """运算符形式：`x + INTERVAL n unit` / `x - INTERVAL n unit`，以及
    左 INTERVAL 形式 `INTERVAL n unit + x`（g15 实测真实可执行）。左操作
    数从 '+/-' 回溯到最近的边界（括号深度感知，函数调用/括号表达式整体）。"""
    tokens = _tokens(statement)
    replacements: list[tuple[int, int, str]] = []
    rewrite_spans: list[tuple[int, int]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.kind == "word" \
                and token.value.upper() == "INTERVAL" and index >= 2 \
                and tokens[index - 1].kind == "symbol" \
                and tokens[index - 1].value in {"+", "-"}:
            negative = tokens[index - 1].value == "-"
            span = _interval_amount_span(tokens, index)
            if span is not None:
                amount_idx, unit_idx = span
                amount_text = statement[tokens[amount_idx].start:
                                        tokens[unit_idx].start].strip()
                unit_text = tokens[unit_idx].value.upper()
                left_end = index - 2  # '+/-' 前一个 token
                left_start = _interval_left_operand_start(tokens, left_end)
                # 链式 INTERVAL（(d + INTERVAL 1 DAY) + INTERVAL 2 DAY，
                # x3 实测）：本遍只改写与已改写 span 不重叠的区间，嵌套
                # 外层交由下一遍（_rewrite_interval_arithmetic 迭代到收敛）。
                if any(not (unit_idx < s or e < left_start)
                       for s, e in rewrite_spans):
                    index += 1
                    continue
                left_text = statement[tokens[left_start].start:
                                      tokens[left_end].end]
                function = ("DORIS_INTERVAL_SUB" if negative
                            else "DORIS_INTERVAL_ADD")
                replacements.append(
                    (tokens[left_start].start, tokens[unit_idx].end,
                     f"{function}(({left_text}), ({amount_text}), "
                     f"'{unit_text}')"))
                rewrite_spans.append((left_start, unit_idx))
                index = unit_idx + 1
                continue
        elif token.kind == "word" \
                and token.value.upper() == "INTERVAL":
            # 左 INTERVAL 形式：`INTERVAL n unit + x`（前驱不是 ± 运算符，
            # 真实 Doris 可执行，g15 实测）——等价 x + INTERVAL n unit。
            span = _interval_amount_span(tokens, index)
            if span is not None:
                amount_idx, unit_idx = span
                prev = tokens[index - 1] if index else None
                unary_context = prev is None or (
                    prev.kind == "word"
                    and prev.value.upper() in {
                        "SELECT", "WHERE", "AND", "OR", "NOT", "THEN",
                        "ELSE", "WHEN", "ON", "HAVING", "AS", "DISTINCT",
                        "ALL", "BY"}) \
                    or (prev.kind == "symbol"
                        and prev.value in _ARITH_UNARY_PLUS_PREV_SYMBOLS)
                if unary_context and unit_idx + 1 < len(tokens) \
                        and tokens[unit_idx + 1].kind == "symbol" \
                        and tokens[unit_idx + 1].value == "+":
                    right_start = unit_idx + 2
                    right_end = _interval_right_operand_end(tokens, right_start)
                    if right_end >= right_start and not any(
                            not (right_end < s or e < index)
                            for s, e in rewrite_spans):
                        amount_text = statement[tokens[amount_idx].start:
                                                tokens[unit_idx].start].strip()
                        unit_text = tokens[unit_idx].value.upper()
                        right_text = statement[tokens[right_start].start:
                                               tokens[right_end].end]
                        replacements.append(
                            (token.start, tokens[right_end].end,
                             f"DORIS_INTERVAL_ADD(({right_text}), "
                             f"({amount_text}), '{unit_text}')"))
                        rewrite_spans.append((index, right_end))
                        index = right_end + 1
                        continue
        index += 1
    if replacements and rewrite_spans:
        # 投影列标签保持原文（'2024-01-31' + INTERVAL 1 DAY 等）。
        depths = _comparison_paren_depths(tokens)
        projection_items = _projection_item_spans(tokens, depths)
        if projection_items:
            replacements.extend(_interval_projection_aliases(
                statement, tokens, projection_items, rewrite_spans))
    return _apply_replacements(statement, replacements)


def _interval_projection_aliases(statement: str, tokens: list[_Token],
                                 items: list[tuple[int, int]],
                                 rewrite_spans: list[tuple[int, int]]) \
        -> list[tuple[int, int, str]]:
    """INTERVAL 改写的投影标签恢复：仅当改写覆盖到项尾（如
    `'2024-01-31' + INTERVAL 1 MONTH' 的 `1 MONTH` 会被通用隐式别名检测
    误判）时把项原文恢复为带引号别名；显式/隐式别名项（改写未达项尾）
    保持原标签。"""
    replacements: list[tuple[int, int, str]] = []
    for item_start, item_end in items:
        last = item_end - 1
        if not any(item_start <= s and e == last
                   for s, e in rewrite_spans):
            continue
        item_text = statement[tokens[item_start].start:tokens[last].end]
        if not item_text.strip():
            continue
        quoted = '"' + item_text.strip().replace('"', '""') + '"'
        replacements.append((tokens[last].end, tokens[last].end,
                             f" AS {quoted}"))
    return replacements


def _interval_left_operand_start(tokens: list[_Token], left_end: int) -> int:
    """左操作数起点：从 left_end 向左扫描（括号深度感知，D-b4 g6 修正：
    以 left_end 的绝对括号深度为界。函数调用基座（CURRENT_DATE()、
    ABS(CURRENT_DATE() + INTERVAL …) 的内层）吸收到函数名；越过外层
    '('（SELECT 等语句边界）即止。"""
    depths = _comparison_paren_depths(tokens)
    stop_depth = depths[left_end] if left_end < len(depths) else 0
    k = left_end
    # 函数名基座：left_end 是函数调用的收 ')' 时（直接 name( … ) 或
    # name(… ) 之后再无更多组），起点左移到调用名并下移深度界。
    if k > 0 and tokens[k].kind in {"word", "identifier"} \
            and tokens[k - 1].kind in {"word", "identifier"} \
            and tokens[k - 1].value.upper() not in _ARITH_BOUNDARY_WORDS:
        k = k - 1
        stop_depth = depths[k] if k < len(depths) else 0
    elif (k > 1 and tokens[k - 1].kind == "symbol"
            and tokens[k - 1].value == ")") \
            or (k >= 1 and tokens[k].kind == "symbol"
                and tokens[k].value == ")"):
        probe_from = k if tokens[k].kind == "symbol" \
            and tokens[k].value == ")" else k - 1
        depth = 0
        open_idx = None
        for probe in range(probe_from, -1, -1):
            if tokens[probe].value == ")":
                depth += 1
            elif tokens[probe].value == "(":
                depth -= 1
                if depth == 0:
                    open_idx = probe
                    break
        if open_idx is not None:
            if open_idx - 1 >= 0 \
                    and tokens[open_idx - 1].kind in {"word", "identifier"} \
                    and tokens[open_idx - 1].value.upper() \
                    not in _ARITH_BOUNDARY_WORDS:
                # 函数调用基座：吸收到调用名。
                k = open_idx - 1
            else:
                # 无名括号组基座（(d + INTERVAL 1 DAY) + INTERVAL 2 DAY，
                # x3 实测）：整组为左操作数。
                k = open_idx
            stop_depth = depths[k] if k < len(depths) else 0
    while k > 0:
        prev = tokens[k - 1]
        if depths[k - 1] < stop_depth:
            # 深度低于操作数起点深度：抵达外层 '('（如 ABS( 的开括号），
            # 操作数不越出所属组。
            break
        if prev.kind == "word" \
                and prev.value.upper() in _ARITH_BOUNDARY_WORDS:
            break
        if prev.kind == "symbol" and prev.value in {
                ",", "=", "<", ">", "<=", ">=", "<>", "!=", "<=>",
                "+", "-", "*", "/", "%"}:
            break
        k -= 1
    return k if k > 0 else 0


def _interval_amount_span(tokens: list[_Token],
                          interval_idx: int) -> tuple[int, int] | None:
    """INTERVAL 与单位之间的数量 span：数字词（1 / 5）、+ - . ? 符号、
    数字字符串均可；遇到首个单位词返回（起点, 单位位）；出现其他词/
    符号（如列名）视为非数量 → None。`?` 数量与次序不变。"""
    start = interval_idx + 1
    k = start
    n = len(tokens)
    while k < n:
        tok = tokens[k]
        if tok.kind == "symbol" and tok.value == "(":
            # 括号表达式数量（INTERVAL (1 + 1) DAY、INTERVAL (7 % 3) DAY，
            # x3 实测）：整体跳过括号组再找单位词。
            depth = 0
            close = None
            for probe in range(k, n):
                if tokens[probe].value == "(":
                    depth += 1
                elif tokens[probe].value == ")":
                    depth -= 1
                    if depth == 0:
                        close = probe
                        break
            if close is None:
                return None
            k = close + 1
            continue
        if tok.kind == "word":
            upper = tok.value.upper()
            if upper in _INTERVAL_OPERATOR_UNITS:
                return (start, k) if k > start else None
            if not tok.value.isdigit() and upper != "NULL":
                # 函数调用数量（INTERVAL ABS(1) DAY，g11 实测 DATE_ADD(d,
                # INTERVAL ABS(1) DAY)）：整体跳过括号组再找单位词。
                if k + 1 < n and tokens[k + 1].value == "(":
                    depth = 0
                    close = None
                    for probe in range(k + 1, n):
                        if tokens[probe].value == "(":
                            depth += 1
                        elif tokens[probe].value == ")":
                            depth -= 1
                            if depth == 0:
                                close = probe
                                break
                    if close is not None:
                        k = close + 1
                        continue
                return None
        elif tok.kind == "symbol":
            if tok.value not in {"+", "-", ".", "?"}:
                return None
        elif tok.kind != "string":
            return None
        k += 1
    return None


def _rewrite_sqlite_statement(session: DorisSession, statement: str, *,
                              bound_parameters: bool = False,
                              parameters: Sequence | None = None) -> str:
    # D-b5 P1-A：用户可见上限（词法单元 / 嵌套）只在入口对用户原文强制；
    # 改写过程内部的再分词（改写产物会包函数调用、加深深度、增加单元数）
    # 不套用用户上限——超限仍是响亮的 1235，而不是悄悄退回 SQLite 语义。
    _tokens(statement)
    enforce_token = _LEX_ENFORCE_USER_LIMITS.set(False)
    try:
        return _rewrite_sqlite_statement_impl(session, statement,
                                              bound_parameters=bound_parameters,
                                              parameters=parameters)
    except (sqlite3.OperationalError, DorisError) as exc:
        # 改写期目录查询受执行超时进度处理器约束：超时中断统一还原为
        # 3024 超时语义（真实 Doris 对应查询超时）。
        if "interrupted" in str(exc).lower():
            raise DorisError("查询超过时间限制", code=3024,
                             sqlstate="HY000") from None
        raise
    finally:
        _LEX_ENFORCE_USER_LIMITS.reset(enforce_token)


def _rewrite_sqlite_statement_impl(session: DorisSession, statement: str, *,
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
    depths = _comparison_paren_depths(tokens)
    projection_items = _projection_item_spans(tokens, depths)
    rewrite_token_spans: list[tuple[int, int]] = []
    # D-a2 R8（实测 19030，+08:00）：带/不带括号都接受；
    # CURDATE 裸名与 NOW 裸名保持报错（与真实一致）；
    # LOCALTIME() 与 LOCALTIMESTAMP[()] 是 DATETIME，LOCALTIME 裸名是 TIME。
    time_function_rewrites = {
        "CURRENT_TIMESTAMP": ("DORIS_CURRENT_TIMESTAMP",
                              "DORIS_CURRENT_TIMESTAMP()"),
        "CURRENT_DATE": ("DORIS_CURRENT_DATE", "DORIS_CURRENT_DATE()"),
        "CURRENT_TIME": ("DORIS_CURRENT_TIME", "DORIS_CURRENT_TIME()"),
        "CURDATE": ("DORIS_CURRENT_DATE", None),
        "LOCALTIME": ("DORIS_CURRENT_TIMESTAMP", "DORIS_CURRENT_TIME()"),
        "LOCALTIMESTAMP": ("DORIS_CURRENT_TIMESTAMP",
                           "DORIS_CURRENT_TIMESTAMP()"),
        "CURRENT_USER": ("DORIS_CURRENT_USER", "DORIS_CURRENT_USER()"),
    }
    for index, token in enumerate(tokens):
        if token.kind != "word":
            continue
        rewrite = time_function_rewrites.get(token.value.upper())
        if rewrite is None:
            continue
        # D-a3 X5：限定名（t_cd.current_date 等，前驱为 '.'）是列引用，
        # 不改写；裸名才是函数（实测有同名列时仍为函数）。`AS current_date`
        # 形态的关键字别名同样不改写（由下方别名加引号逻辑处理）。
        if index > 0 and (tokens[index - 1].value == "."
                          or tokens[index - 1].value.upper() == "AS"):
            continue
        with_parens, bare = rewrite
        if index + 1 < len(tokens) and tokens[index + 1].value == "(":
            replacements.append((token.start, token.end, with_parens))
        elif bare is not None:
            replacements.append((token.start, token.end, bare))
        rewrite_token_spans.append((index, index))
    # D-a3 X5：`AS current_date` 形态的裸关键字别名 SQLite 报语法错
    # （真实 Doris 接受），加引号保持标签。
    keyword_alias_names = set(time_function_rewrites)
    for index in range(len(tokens) - 2):
        token = tokens[index]
        if token.kind != "word" or token.value.upper() != "AS":
            continue
        alias_token = tokens[index + 1]
        if alias_token.kind == "word" \
                and alias_token.value.upper() in keyword_alias_names:
            replacements.append((alias_token.start, alias_token.end,
                                 '"' + alias_token.value + '"'))
    if projection_items and rewrite_token_spans:
        # 投影列标签保持原文（CURRENT_DATE() 等不改写为内部函数名）。
        replacements.extend(_projection_alias_replacements(
            statement, tokens, projection_items, rewrite_token_spans))
    rewritten = _rewrite_datetime_units(
        _apply_replacements(rewritten, replacements))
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
    # g2 实测：一元 + 后跟字符串字面量常量折叠（列标签 = 折叠常量）——
    # 先于 CAST/算术 pass，避免改写 span 触发原文别名（真实标签是折叠
    # 常量而非原文）。
    rewritten = _rewrite_unary_plus_string_const(session, rewritten)
    # CAST 转换语义（A-H）：文本/列 -> 目标类型按实测 Doris 行为包函数。
    rewritten = _rewrite_cast_coercions(
        session, rewritten, parameters=parameters, context=comparison_context)
    # D-b2 E2：INTERVAL 日期运算（先于算术改写，避免 +/- 被数值语义吞掉）。
    rewritten = _rewrite_interval_arithmetic(session, rewritten)
    # D-b：算术与相关表达式的隐式转换（A/C/D/E/F/I/J/K）。
    rewritten = _rewrite_arithmetic(
        session, rewritten, parameters=parameters, context=comparison_context)
    # 简单 CASE 改写为搜索式（需转换的 WHEN 对复用比较 pass 的判定），
    # 生成 `WHEN <op> = <v>` 形式后由跨类型比较 pass 统一改写。
    rewritten = _rewrite_simple_case(
        session, rewritten, parameters=parameters, context=comparison_context)
    # D-b5 四：搜索式 CASE 的非比较 WHEN 条件按 IF 真值表包裹
    # DORIS_CASE_PRED（g9 实测）。
    rewritten = _rewrite_searched_case_predicates(
        session, rewritten, parameters=parameters, context=comparison_context)
    # g2 实测：一元 + 后跟字符串字面量常量折叠（列标签 = 折叠常量）。
    rewritten = _rewrite_unary_plus_string_const(session, rewritten)
    rewritten = _rewrite_cross_type_comparisons(
        session, rewritten, parameters=parameters, context=comparison_context)
    rewritten = _rewrite_complex_access(session, rewritten)
    if first_keyword(statement) == "INSERT":
        rewritten = _rewrite_unique_key_insert(session, rewritten)
    if first_keyword(statement) in {"INSERT", "UPDATE"}:
        # D-b4 P2-2：数值写入侧强制（整型族目标列向零截断、越界/NaN/
        # Infinity -> NULL、文本严格解析——DORIS_CAST_INT 语义；HEAD 上
        # `SET n = 10 / 4` 存 2，`/` 改写为 DOUBLE 后需显式恢复）。
        rewritten = _rewrite_numeric_write_coercions(session, rewritten)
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
    "ALL", "AS", "XOR", "DIV", "MOD", "END",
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
        _reject_reserved_physical_identifiers(session, tokens)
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
    _reject_reserved_physical_identifiers(session, tokens)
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
    _reject_reserved_physical_identifiers(session, _tokens(text))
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
    _reject_reserved_physical_identifiers(session, _tokens(text))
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
                else _merged_projection_types(session, statement,
                                              rewritten, names,
                                              tuple(bindings)))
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
    parsed = int(value)
    if not -(1 << 127) <= parsed < (1 << 127):
        # 实测 19030：数值字面量超出 LARGEINT 范围是 FE 字面量错误
        #（Can not create LargeIntLiteral by value : N，1105）。
        raise DorisError("Can not create LargeIntLiteral by value : "
                         + value.lstrip("+"),
                         code=1105, sqlstate="HY000")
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
        # 实测 19030：字符串形式的越界 LARGEINT 写入不报错、存 NULL——
        # 交由写入侧 DORIS_CAST_LARGEINT 置 NULL（数值字面量越界才是 FE
        # 字面量错误）。范围内字符串仍规范化为精确文本载体。
        parsed = int(tokens[0].value)
        if -(1 << 127) <= parsed < (1 << 127):
            return _sql_string(str(parsed))
        return None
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


_WRITE_INT_ROOTS = frozenset({
    "TINYINT", "SMALLINT", "INT", "INTEGER", "BIGINT", "INT1", "INT2",
    "INT4", "INT8", "YEAR",
})
_WRITE_INT_BOUNDS = {
    "TINYINT": (-(2 ** 7), 2 ** 7 - 1),
    "INT1": (-(2 ** 7), 2 ** 7 - 1),
    "SMALLINT": (-(2 ** 15), 2 ** 15 - 1),
    "INT2": (-(2 ** 15), 2 ** 15 - 1),
    "INT": (-(2 ** 31), 2 ** 31 - 1),
    "INT4": (-(2 ** 31), 2 ** 31 - 1),
    "INTEGER": (-(2 ** 31), 2 ** 31 - 1),
    "BIGINT": (-(2 ** 63), 2 ** 63 - 1),
    "INT8": (-(2 ** 63), 2 ** 63 - 1),
    "YEAR": (1901, 2155),
}


def _write_target_kind(type_name):
    """数值族目标列的写入强制类别（D-b5 三：数值族 × 任何来源）。

    返回 ("int", lo, hi) / ("li",) / ("dec", precision, scale) /
    ("double",) / None（非数值族）。"""
    if not type_name:
        return None
    root = _type_root(str(type_name)).upper()
    if root in _WRITE_INT_ROOTS:
        return ("int",) + _WRITE_INT_BOUNDS[root]
    if root == "LARGEINT":
        return ("li",)
    if root in {"DECIMAL", "DECIMALV2", "DECIMALV3", "NUMERIC"}:
        located = re.search(r"\(\s*(\d+)\s*,\s*(\d+)\s*\)", str(type_name))
        if located is None:
            return None
        return ("dec", int(located.group(1)), int(located.group(2)))
    if root == "DOUBLE":
        return ("double",)
    return None


_WRITE_PLAIN_INT_TEXT = re.compile(r"[+-]?[0-9]+")
_WRITE_PLAIN_NUMBER_TEXT = re.compile(
    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_WRITE_CAST_PREFIXES = {
    "int": "DORIS_CAST_INT(",
    "li": "DORIS_CAST_LARGEINT(",
    "dec": "DORIS_CAST_DECIMAL(",
    "double": "DORIS_TO_DOUBLE_CAST(",
}


def _write_coercion_replacement(kind, value_text):
    """数值族写入值的强制改写文本（D-b5 三，g13 全口径实测）：

    - INT 族：向零截断、越界/NaN/Infinity -> NULL、文本严格解析
      （DORIS_CAST_INT）。纯整数字面量且能容纳 -> 原样（最常见 INSERT
      不包裹）；越界纯整数字面量 -> 按精确文本包裹（'128' -> NULL，
      '9223372036854775808' -> NULL）；带小数点/指数的纯字面量在改写期
      精确折叠（Decimal 向零截断后范围内 -> 整数字面量、越界 -> NULL），
      避免 SQLite 把 >2^53 的字面量转 REAL 丢精度。
    - LARGEINT：DORIS_CAST_LARGEINT（±2^127 越界 NULL、输出文本载体）；
      纯字面量改写期折叠为精确文本（1e20 -> '100000000000000000000'、
      1e39 -> NULL、9223372036854775806.9 -> '9223372036854775806'）。
    - DECIMAL(p, s)：DORIS_CAST_DECIMAL（HALF_UP 到 s 位、带 scale 文本、
      整数位超 (p-s) -> NULL）；纯字面量按精确文本传入（SQLite REAL
      转换丢精度）。
    - DOUBLE：DORIS_TO_DOUBLE_CAST（文本严格解析 'abc' -> NULL、'inf' ->
      Infinity、NaN 以文本载体）；数值原样。
    其余（表达式/参数/字符串字面量/列引用）原样包裹；NULL/DEFAULT 与已
    包裹的载体跳过。`?` 数量与次序不变。"""
    stripped = value_text.strip()
    upper = stripped.upper()
    if upper in {"NULL", "DEFAULT"}:
        return None
    if upper.startswith(_WRITE_CAST_PREFIXES[kind[0]]):
        return None
    if kind[0] == "int":
        _, lo, hi = kind
        if _WRITE_PLAIN_INT_TEXT.fullmatch(stripped):
            if lo <= int(stripped) <= hi:
                return None
            return f"DORIS_CAST_INT({_sql_string(stripped)}, {lo}, {hi})"
        if _WRITE_PLAIN_NUMBER_TEXT.fullmatch(stripped):
            try:
                truncated = int(Decimal(stripped))
            except (InvalidOperation, ValueError):
                truncated = None
            if truncated is None:
                return None
            if lo <= truncated <= hi:
                return str(truncated)
            return "NULL"
        return f"DORIS_CAST_INT({stripped}, {lo}, {hi})"
    if kind[0] == "li":
        if _WRITE_PLAIN_NUMBER_TEXT.fullmatch(stripped):
            try:
                truncated = int(Decimal(stripped))
            except (InvalidOperation, ValueError):
                truncated = None
            if truncated is None:
                return None
            if -(1 << 127) <= truncated < (1 << 127):
                return _sql_string(str(truncated))
            return "NULL"
        return f"DORIS_CAST_LARGEINT({stripped})"
    if kind[0] == "dec":
        _, precision, scale = kind
        if _WRITE_PLAIN_NUMBER_TEXT.fullmatch(stripped):
            stripped = _sql_string(stripped)
        return f"DORIS_CAST_DECIMAL({stripped}, {precision}, {scale})"
    # double
    if _WRITE_PLAIN_NUMBER_TEXT.fullmatch(stripped):
        stripped = _sql_string(stripped)
    return f"DORIS_TO_DOUBLE_CAST({stripped})"


def _rewrite_numeric_write_coercions(session: DorisSession, statement: str
                                     ) -> str:
    """D-b5 三（D-b4 P2-2 全口径）：数值族目标列 × 任何来源的写入值强制
    ——INT 族 DORIS_CAST_INT(值, lo, hi)、LARGEINT DORIS_CAST_LARGEINT、
    DECIMAL(p, s) DORIS_CAST_DECIMAL、DOUBLE DORIS_TO_DOUBLE_CAST。
    覆盖 INSERT VALUES 单行/多行、INSERT … SELECT 逐位、UPDATE SET 与
    服务端 prepared（`?` 原位包裹，数量与次序不变）。"""
    tokens = _tokens(statement)
    head = tokens[0].value.upper() if tokens else ""
    if head == "UPDATE":
        # UPDATE 目标表不经过 FROM/INTO（_referenced_tables 不解析），
        # 直接按 UPDATE [db.]table 形态取 catalog 记录。
        record = None
        probe = 1
        database = None
        table_name = None
        if probe < len(tokens) and tokens[probe].kind in {"word",
                                                          "identifier"}:
            if probe + 1 < len(tokens) and tokens[probe + 1].value == "." \
                    and probe + 2 < len(tokens) \
                    and tokens[probe + 2].kind in {"word", "identifier"}:
                database = tokens[probe].value
                table_name = tokens[probe + 2].value
            else:
                table_name = tokens[probe].value
        if table_name is not None:
            database = _selected_database(session, database)
            record = session.table_record(database, table_name)
        if record is None:
            return statement
    else:
        # INSERT 目标表从 INTO [db.]table 形态解析（INSERT … SELECT 的
        # _referenced_tables 首表是 FROM 表，不是目标表）。
        probe = 1
        database = None
        table_name = None
        while probe < len(tokens) and not (
                tokens[probe].kind == "word"
                and tokens[probe].value.upper() == "INTO"):
            probe += 1
        probe += 1
        if probe < len(tokens) and tokens[probe].kind in {"word",
                                                          "identifier"}:
            table_name = tokens[probe].value
            if probe + 1 < len(tokens) and tokens[probe + 1].value == "." \
                    and probe + 2 < len(tokens) \
                    and tokens[probe + 2].kind in {"word", "identifier"}:
                database = table_name
                table_name = tokens[probe + 2].value
        if table_name is None:
            return statement
        database = _selected_database(session, database)
        record = session.table_record(database, table_name)
        if record is None:
            return statement
    columns = {entry.get("name"): entry.get("type")
               for entry in record.get("columns") or []}
    replacements: list[tuple[int, int, str]] = []
    if head == "UPDATE":
        set_index = None
        for index, token in enumerate(tokens):
            if token.kind == "word" and token.value.upper() == "SET":
                set_index = index
                break
        if set_index is None:
            return statement
        # SET 列表结束位置：顶层 WHERE/逗号后下一语句边界。
        set_end = len(tokens)
        depth = 0
        for probe in range(set_index + 1, len(tokens)):
            token = tokens[probe]
            if token.value == "(":
                depth += 1
            elif token.value == ")":
                depth -= 1
            elif depth == 0 and token.kind == "word" \
                    and token.value.upper() in {"WHERE", "ORDER", "LIMIT"}:
                set_end = probe
                break
        # 顶层逗号切分 `col = expr`。
        depth = 0
        spans = []
        span_start = set_index + 1
        for probe in range(set_index + 1, set_end):
            token = tokens[probe]
            if token.value == "(":
                depth += 1
            elif token.value == ")":
                depth -= 1
            elif depth == 0 and token.value == ",":
                spans.append((span_start, probe))
                span_start = probe + 1
        spans.append((span_start, set_end))
        for span_start, span_end in spans:
            if span_end - span_start < 3:
                continue
            name_token = tokens[span_start]
            if tokens[span_start + 1].value != "=":
                continue
            name = name_token.value.strip('`"')
            type_name = columns.get(name)
            if type_name is None and len(tokens) > span_start + 2 \
                    and tokens[span_start + 1].value == ".":
                continue
            kind = _write_target_kind(type_name)
            if kind is None:
                continue
            expr_start = span_start + 2
            expr_end = span_end
            if expr_end <= expr_start:
                continue
            value_text = statement[tokens[expr_start].start:
                                   tokens[expr_end - 1].end]
            replacement = _write_coercion_replacement(kind, value_text)
            if replacement is None:
                continue
            replacements.append((tokens[expr_start].start,
                                 tokens[expr_end - 1].end, replacement))
    elif head == "INSERT":
        # 列清单定位（可选）；VALUES 行或 SELECT 投影逐位包裹。
        # 深度感知扫描：跳过列清单括号，识别 VALUES / SELECT / WITH /
        # 括号包裹的查询体（(SELECT …) / (WITH … SELECT …)，dbt 形态）。
        cursor = 1
        depth = 0
        target_word = None
        paren_open = None
        paren_close = None
        while cursor < len(tokens):
            token = tokens[cursor]
            if token.value == "(":
                if depth == 0 and paren_open is None:
                    paren_open = cursor
                depth += 1
            elif token.value == ")":
                depth -= 1
                if depth == 0 and paren_open is not None:
                    paren_close = cursor
            elif depth == 0 and token.kind == "word" \
                    and token.value.upper() in {"VALUES", "SELECT", "SET",
                                                "WITH"}:
                target_word = token.value.upper()
                break
            cursor += 1
        paren_body_end = None
        if target_word is None and paren_open is not None:
            # 括号包裹的查询体（(SELECT …) / (WITH … SELECT …)，dbt 形态）：
            # 内层第一个 depth-0 SELECT 是主查询（WITH 体在更深括号内）。
            inner_end = paren_close if paren_close is not None \
                else len(tokens) - 1
            inner_depth = 0
            for probe in range(paren_open + 1, inner_end):
                token = tokens[probe]
                if token.value == "(":
                    inner_depth += 1
                elif token.value == ")":
                    inner_depth -= 1
                elif inner_depth == 0 and token.kind == "word" \
                        and token.value.upper() == "SELECT":
                    target_word = "SELECT"
                    cursor = probe
                    paren_body_end = inner_end
                    break
        if target_word == "WITH":
            # WITH 前缀：主查询是其后第一个 depth-0 SELECT。
            inner_depth = 0
            for probe in range(cursor + 1, len(tokens)):
                token = tokens[probe]
                if token.value == "(":
                    inner_depth += 1
                elif token.value == ")":
                    inner_depth -= 1
                elif inner_depth == 0 and token.kind == "word" \
                        and token.value.upper() == "SELECT":
                    target_word = "SELECT"
                    cursor = probe
                    break
        if target_word not in {"VALUES", "SELECT"}:
            return statement
        scan_end = paren_body_end if paren_body_end is not None else len(tokens)
        # 列名清单：INSERT INTO tbl (a, b, c)
        column_names = None
        for probe in range(1, cursor):
            if tokens[probe].value == "(" and probe > 1:
                close = None
                depth = 0
                for candidate in range(probe, cursor):
                    if tokens[candidate].value == "(":
                        depth += 1
                    elif tokens[candidate].value == ")":
                        depth -= 1
                        if depth == 0:
                            close = candidate
                            break
                if close is not None and close <= cursor:
                    column_names = [
                        token.value.strip('`"')
                        for token in tokens[probe + 1:close]
                        if token.kind in {"word", "identifier"}]
                    break
        if column_names is None:
            column_names = list(columns.keys())
        if target_word == "VALUES":
            rows: list[tuple[int, int]] = []
            probe = cursor + 1
            expect_row = True
            while probe < len(tokens):
                token = tokens[probe]
                if token.value == "(":
                    close = None
                    depth = 0
                    for candidate in range(probe, len(tokens)):
                        if tokens[candidate].value == "(":
                            depth += 1
                        elif tokens[candidate].value == ")":
                            depth -= 1
                            if depth == 0:
                                close = candidate
                                break
                    if close is None:
                        break
                    rows.append((probe, close))
                    probe = close + 1
                    expect_row = False
                    continue
                if token.value == "," and not expect_row:
                    probe += 1
                    expect_row = True
                    continue
                # 顶层词（ON CONFLICT / SELECT / LIMIT 等）终止 VALUES 行
                # 扫描（P2-2 修正：ON CONFLICT 目标列清单不是 VALUES 行）。
                break
            for row_open, row_close in rows:
                depth = 0
                spans = []
                span_start = row_open + 1
                for probe in range(row_open + 1, row_close):
                    token = tokens[probe]
                    if token.value == "(":
                        depth += 1
                    elif token.value == ")":
                        depth -= 1
                    elif depth == 0 and token.value == ",":
                        spans.append((span_start, probe))
                        span_start = probe + 1
                spans.append((span_start, row_close))
                for position, (span_start, span_end) in enumerate(spans):
                    if position >= len(column_names):
                        continue
                    type_name = columns.get(column_names[position])
                    kind = _write_target_kind(type_name)
                    if kind is None:
                        continue
                    value_text = statement[tokens[span_start].start:
                                           tokens[span_end - 1].end]
                    replacement = _write_coercion_replacement(kind, value_text)
                    if replacement is None:
                        continue
                    replacements.append((
                        tokens[span_start].start, tokens[span_end - 1].end,
                        replacement))
        elif target_word == "SELECT":
            # INSERT … SELECT：SELECT 投影逐项按位（目标列清单）包裹。
            select_start = tokens[cursor].start
            depth = 0
            projection_end = tokens[scan_end - 1].end if scan_end \
                else len(statement)
            for probe in range(cursor, scan_end):
                token = tokens[probe]
                if token.value == "(":
                    depth += 1
                elif token.value == ")":
                    depth -= 1
                elif depth == 0 and probe > cursor \
                        and token.kind == "word" \
                        and token.value.upper() in {"FROM", "WHERE", "ORDER",
                                                    "LIMIT", "GROUP",
                                                    "HAVING", "ON",
                                                    "UNION", "EXCEPT",
                                                    "INTERSECT"}:
                    projection_end = token.start
                    break
            projection = statement[select_start:projection_end]
            inner_tokens = _tokens(projection)
            # 跳过 SELECT [DISTINCT] 关键字后逐顶层逗号切分投影项。
            item_cursor = 1
            if item_cursor < len(inner_tokens) \
                    and inner_tokens[item_cursor].kind == "word" \
                    and inner_tokens[item_cursor].value.upper() == "DISTINCT":
                item_cursor += 1
            depth = 0
            item_spans = []
            item_start = item_cursor
            for probe in range(item_cursor, len(inner_tokens)):
                token = inner_tokens[probe]
                if token.value == "(":
                    depth += 1
                elif token.value == ")":
                    depth -= 1
                elif depth == 0 and token.value == ",":
                    item_spans.append((item_start, probe))
                    item_start = probe + 1
            item_spans.append((item_start, len(inner_tokens)))
            for position, (item_start, item_end) in enumerate(item_spans):
                if position >= len(column_names) or item_end <= item_start:
                    continue
                type_name = columns.get(column_names[position])
                kind = _write_target_kind(type_name)
                if kind is None:
                    continue
                # 投影项可能带 `AS "原文"` 别名后缀（标签保持 pass 对
                # INSERT … SELECT 内层 SELECT 也生效）——只包裹别名前的
                # 表达式部分。
                expr_end = item_end
                depth = 0
                for probe in range(item_start, item_end):
                    token = inner_tokens[probe]
                    if token.value == "(":
                        depth += 1
                    elif token.value == ")":
                        depth -= 1
                    elif depth == 0 and token.kind == "word" \
                            and token.value.upper() == "AS":
                        expr_end = probe
                if expr_end <= item_start:
                    expr_end = item_end
                value_text = projection[inner_tokens[item_start].start:
                                        inner_tokens[expr_end - 1].end]
                replacement = _write_coercion_replacement(kind, value_text)
                if replacement is None:
                    continue
                replacements.append((
                    select_start + inner_tokens[item_start].start,
                    select_start + inner_tokens[expr_end - 1].end,
                    replacement))
    if not replacements:
        return statement
    return _apply_replacements(statement, replacements)


import contextvars as _contextvars

_ACTIVE_PARAM_VALUES = _contextvars.ContextVar(
    "_ACTIVE_PARAM_VALUES", default=None)


def _param_bound_is_str(index: int, tokens: list) -> bool:
    """`?` 在该位置的绑定是否为字符串载体（线上 VAR_STRING）。"""
    values = _ACTIVE_PARAM_VALUES.get()
    if values is None:
        return False
    position = sum(1 for token in tokens[:index]
                   if token.kind == "symbol" and token.value == "?")
    if position >= len(values):
        return False
    return isinstance(values[position], str)


def _param_bound_category(index: int, tokens: list) -> str | None:
    """`?` 的绑定值类别（EXECUTE 期推断用）：int / float / text / null /
    None（未设置/越界——保持无声明旧行为）。"""
    values = _ACTIVE_PARAM_VALUES.get()
    if values is None:
        return None
    position = sum(1 for token in tokens[:index]
                   if token.kind == "symbol" and token.value == "?")
    if position >= len(values):
        return None
    value = values[position]
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "int"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    text = str(value)
    if _ARITH_STRICT_INT.fullmatch(text):
        return "int"
    if _strict_string_number(text):
        return "float"
    return "text"


def _merged_projection_types(session: DorisSession, statement: str,
                             rewritten: str, names: list[str],
                             bindings: tuple = ()) -> list:
    # 逐项推断由 _merged_projection_types_inner 完成；这里仅保留签名。
    return _merged_projection_types_inner(session, statement, rewritten,
                                          names, tuple(bindings))


def _merged_projection_types_inner(session: DorisSession, statement: str,
                                   rewritten: str, names: list[str],
                                   bindings: tuple = ()) -> list:
    """见 _merged_projection_types。逐项推断：裸 `?` 需要感知自己在语句中
    的参数序号，因此逐项设置偏移后的绑定值上下文。"""
    def _infer_with_bindings(text, offset):
        token = _ACTIVE_PARAM_VALUES.set(tuple(bindings[offset:]))
        try:
            return _infer_projection_types(session, text, names)
        except Exception:  # noqa: BLE001
            return [None] * len(names)
        finally:
            _ACTIVE_PARAM_VALUES.reset(token)

    try:
        primary = _infer_with_bindings(rewritten, 0)
    except Exception:  # noqa: BLE001 改写文本含物理表名等不可解析时回退
        primary = [None] * len(names)
    if all(item is None for item in primary):
        return _infer_with_bindings(statement, 0)
    fallback = _infer_with_bindings(statement, 0)
    if len(primary) != len(fallback):
        return fallback
    return [p if p is not None else f
            for p, f in zip(primary, fallback)]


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


def _infer_expression_type(expression: str, tables, aliases,
                           _arith_depth: int = 0,
                           _shape_context: bool = False) -> str | None:
    # D-b4 g5：外层括号不影响类型（id + (6 / 3) 的右操作数推断需穿透）。
    stripped = expression.strip()
    while stripped.startswith("(") and stripped.endswith(")"):
        inner = stripped[1:-1].strip()
        inner_tokens = _tokens(inner) if inner else []
        depth = 0
        balanced = True
        for token in inner_tokens:
            if token.value == "(":
                depth += 1
            elif token.value == ")":
                depth -= 1
                if depth < 0:
                    balanced = False
                    break
        if not balanced or depth != 0 or not inner:
            break
        expression = inner
        stripped = expression.strip()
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
    if head in {"DORIS_INTERVAL_ADD", "DORIS_INTERVAL_SUB", "DATE_ADD",
                "DATE_SUB", "ADDDATE", "SUBDATE"} \
            and len(tokens) >= 3 and tokens[1].value == "(" \
            and _arith_depth < 64 and _shape_context:
        # D-b5 E（g15 实测）：日期家族表达式作为派生表/CTE 输出列时，
        # 外层算术按 DATE/DATETIME 紧凑数语义——类型随单位（DAY 及以上
        # DATE、HOUR/MINUTE/SECOND DATETIME；DATETIME 基座恒 DATETIME）。
        try:
            arguments, _span = _parenthesized(expression, tokens[1].start)
            parts = _split_top_level(arguments)
        except DorisError:
            parts = []
        unit_text = None
        base_text = None
        if head in {"DORIS_INTERVAL_ADD", "DORIS_INTERVAL_SUB"} \
                and len(parts) >= 3:
            base_text = parts[0].strip()
            unit_text = parts[2].strip().strip("'\"").upper()
        elif head in {"DATE_ADD", "DATE_SUB", "ADDDATE", "SUBDATE"} \
                and len(parts) == 2:
            base_text = parts[0].strip()
            for token_j in _tokens(parts[1]):
                if token_j.kind == "word" and token_j.value.upper() in \
                        {"YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "HOUR",
                         "MINUTE", "SECOND", "MICROSECOND"}:
                    unit_text = token_j.value.upper()
        if unit_text is not None:
            if unit_text in {"HOUR", "MINUTE", "SECOND", "MICROSECOND"}:
                return "DATETIME"
            base_type = _infer_expression_type(
                base_text, tables, aliases,
                _arith_depth=_arith_depth + 1) if base_text else None
            if _type_root(base_type or "").upper() in {
                    "DATETIME", "DATETIMEV2", "TIMESTAMP", "TIMESTAMPV2"}:
                return "DATETIME"
            return "DATE"
    if head == "CAST":
        # D-b4 g8：表达式含顶层算术运算符（CAST('3' AS STRING) % 2）时
        # 走算术扫描的 DOUBLE/DECIMAL 规则，不再按 CAST 目标类型声明。
        _cast_depths = _comparison_paren_depths(tokens)
        _cast_top_arith = any(
            _cast_depths[idx] == 0 and idx > 0 and token.kind == "symbol"
            and token.value in {"+", "-", "*", "/", "%"}
            for idx, token in enumerate(tokens))
        if not _cast_top_arith:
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
    # 比较谓词返回 BOOLEAN（真实 Doris 类型码 TINY(1)，值 0/1；D-b3 Y3：
    # 修前 ABS(?) = 1 因 ABS 的 DOUBLE 推断在二进制协议返回 1.0）。CASE
    # 表达式内的比较不算（CASE ... END 整体是值表达式，类型走值推断）。
    depth = 0
    case_depth = 0
    for token in tokens:
        if token.kind == "word":
            upper = token.value.upper()
            if upper == "CASE":
                case_depth += 1
                continue
            if case_depth > 0:
                if upper == "END":
                    case_depth -= 1
                continue
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth = max(0, depth - 1)
        elif (depth == 0 and case_depth == 0 and token.kind == "symbol"
                and token.value in {"=", "<", ">", "<=", ">=", "<>", "!=",
                                    "<=>"}):
            return "BOOLEAN"
    # D-b2 Z3：一元 ± 的算术与文本列参与算术同为 DOUBLE 语义（- vc 实测
    # '-1'，非 '-1.0'）。
    if tokens and tokens[0].kind == "symbol" \
            and tokens[0].value in {"+", "-"} and len(tokens) >= 2:
        rest = expression[tokens[1].start:].strip()
        rest_type = _infer_expression_type(rest, tables, aliases,
                                           _arith_depth=_arith_depth + 1)
        if rest_type is not None and _type_root(rest_type) in {
                "CHAR", "VARCHAR", "STRING", "TEXT", "LARGEINT",
                "DOUBLE", "FLOAT"}:
            return "DOUBLE"
    # D-a3 X3a：含浮点操作数的算术表达式按 Doris 语义推断为 DOUBLE
    # （协议层按 D-a 文本规则渲染：1 + SQRT(4) -> '3'）。递归深度随运算符
    # 数线性增长，上限 64 层（超出保持无声明，避免 RecursionError：
    # 1500 个 + 的 3002 token 语句在上限内）。
    depth = 0
    _top_level_arith = False
    for index, token in enumerate(tokens):
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth = max(0, depth - 1)
        elif (depth == 0 and index > 0 and token.kind == "symbol"
              and token.value in {"+", "-", "*", "/", "%"}):
            _top_level_arith = True
            # D-b2 E2：`x ± INTERVAL n unit` 是日期推进（非数值算术），
            # 类型随单位——DAY 及以上 DATE，HOUR/MINUTE/SECOND DATETIME。
            if index + 1 < len(tokens) and tokens[index + 1].kind == "word" \
                    and tokens[index + 1].value.upper() == "INTERVAL":
                unit_text = None
                for token_j in tokens[index + 2:]:
                    if token_j.kind == "word" and token_j.value.upper() in \
                            {"YEAR", "QUARTER", "MONTH", "WEEK", "DAY",
                             "HOUR", "MINUTE", "SECOND", "MICROSECOND"}:
                        unit_text = token_j.value.upper()
                if unit_text in {"HOUR", "MINUTE", "SECOND", "MICROSECOND"}:
                    return "DATETIME"
                return "DATE"
            left = expression[tokens[0].start:token.start].strip()
            right = expression[token.end:tokens[-1].end].strip()
            if _arith_depth >= 64:
                # 审查发现 4：运算符拆分分支的递归深度随运算符数线性增长
                # （1500 个 + 的语句在上限内），超限保持无声明。
                return None
            # D-b4 g10：`?` 直接作为操作数时按绑定值参与类型推断
            # （? + 1 绑 '7' -> INT '8'；绑 '1e2' -> DOUBLE '101.0'）。
            if left == "?":
                category = _param_bound_category(0, tokens)
                if category == "float":
                    return "DOUBLE"
                if category in {"int", "null"}:
                    left_type = "BIGINT"
                    left_root = "BIGINT"
            if right == "?":
                category = _param_bound_category(
                    max((idx for idx, token in enumerate(tokens)
                         if token.kind == "symbol" and token.value == "?"),
                        default=0), tokens)
                if category == "float":
                    return "DOUBLE"
                if category in {"int", "null"}:
                    right_type = "BIGINT"
                    right_root = "BIGINT"
            left_type = _infer_expression_type(left, tables, aliases,
                                               _arith_depth=_arith_depth + 1)
            right_type = _infer_expression_type(right, tables, aliases,
                                                _arith_depth=_arith_depth + 1)
            float_roots = {"FLOAT", "DOUBLE"}
            left_root = _type_root(left_type) if left_type else None
            right_root = _type_root(right_type) if right_type else None
            if left_root in float_roots or right_root in float_roots:
                return "DOUBLE"
            # D-b C/K：文本参与算术结果为 DOUBLE（vc + 1 -> '3'）。
            # D-b3：LARGEINT 不声明（li + 1 精确 int128 载体为文本/整数，
            # 声明 DOUBLE 会让二进制协议把整数编码成 .0）。
            text_roots = {"CHAR", "VARCHAR", "STRING", "TEXT"}
            if ((left_type and left_root in text_roots)
                    or (right_type and right_root in text_roots)):
                return "DOUBLE"
            # D-b A/K：整数相除得 DOUBLE（1 / 2 -> '0.5'）；DECIMAL 字面量
            # 侧保持声明外（文本 0.75000 属范围外）。
            decimal_roots = {"DECIMAL", "DECIMALV2", "DECIMALV3"}
            if token.value == "/" \
                    and (left_root in decimal_roots
                         or right_root in decimal_roots):
                # D-b4 g8 实测：DECIMAL 字面量/函数结果的除法按 DECIMAL
                # 文本渲染（ROUND(?) / 2 绑 '7' -> '3.5000'，二进制
                # NEWDECIMAL 文本载体）。
                return "DECIMAL"
            if token.value == "/" \
                    and left_root not in decimal_roots \
                    and right_root not in decimal_roots:
                return "DOUBLE"
            # D-b4 g8/g10：浮点/文本载体的 % 结果为 DOUBLE 文本
            #（CAST('3' AS STRING) % 2 -> '1'、MOD(ABS(?), 3) 绑 'inf'
            # -> 'nan'）；整型 % 整型不声明（BIGINT 整数文本）。
            if token.value == "%" \
                    and ((left_type and left_root in text_roots)
                         or (right_type and right_root in text_roots)
                         or left_root in float_roots
                         or right_root in float_roots):
                return "DOUBLE"
            # D-b3 Y1：参数参与 + - * % 不再声明 DOUBLE——整数字面量形式
            # 的字符串参数折叠为整数运算（? + 1 绑 '1' -> 2 SMALLINT），
            # 类型码由执行值推断（Y5：整数表达式统一报 BIGINT 属已知差异）。
            break
    if head in {"ZEROBLOB", "RANDOMBLOB"}:
        return "BLOB"
    if head == "X" and len(tokens) == 2 and tokens[1].kind == "string":
        return "BLOB"
    if (len(tokens) == 1 and tokens[0].kind == "symbol"
            and tokens[0].value == "?" and _top_level_arith):
        # D-b4 g10：裸 `?` 按绑定值推断（EXECUTE 期感知实际类型）。仅算术
        # 上下文生效——裸 SELECT ? 的类型码保持旧行为（D-a3 协议矩阵）。
        category = _param_bound_category(0, tokens)
        if category == "float":
            return "DOUBLE"
        if category == "int":
            return "BIGINT"
        if category == "text":
            return "VARCHAR"
        if category == "null":
            return "NULL"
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
    # D-b4 g10：顶层 DIV 的结果恒为整数族（实测 ABS(?) DIV 2 二进制
    # LONGLONG）；顶层 || / OR / AND / XOR 结果为 BOOLEAN（TINYINT(1)）。
    depth = 0
    case_depth = 0
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.kind == "word":
            upper = token.value.upper()
            if upper == "CASE":
                case_depth += 1
                index += 1
                continue
            if case_depth > 0:
                if upper == "END":
                    case_depth -= 1
                index += 1
                continue
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and case_depth == 0 \
                and token.kind == "word" \
                and token.value.upper() == "DIV":
            return "BIGINT"
        elif depth == 0 and case_depth == 0 \
                and token.kind == "word" \
                and token.value.upper() in {"OR", "AND", "XOR"}:
            return "BOOLEAN"
        elif depth == 0 and case_depth == 0 \
                and token.kind == "symbol" \
                and token.value == "|" and index + 1 < len(tokens) \
                and tokens[index + 1].value == "|":
            return "BOOLEAN"
        index += 1
    _coalesce_part_arith = False
    if head in {"COALESCE", "IFNULL", "NULLIF"} and len(tokens) >= 3 \
            and tokens[1].value == "(" and _arith_depth < 64:
        arguments, _ = _parenthesized(expression, tokens[1].start)
        for part in _split_top_level(arguments):
            part_tokens = _tokens(part)
            part_depths = _comparison_paren_depths(part_tokens)
            if any(part_depths[idx] == 0 and idx > 0
                   and token.kind == "symbol"
                   and token.value in {"+", "-", "*", "/", "%"}
                   for idx, token in enumerate(part_tokens)):
                _coalesce_part_arith = True
                break
    if head in {"COALESCE", "IFNULL", "NULLIF"} and len(tokens) >= 3 \
            and tokens[1].value == "(" and _arith_depth < 64 \
            and (_coalesce_part_arith or _shape_context):
        # D-b4 g11 实测：COALESCE(NULLIF(id, 1) / 2, 0) -> DOUBLE（任一
        # 分支 DOUBLE 即 DOUBLE 声明，整值无小数点渲染 '1'）。
        # D-b4 g6：全日期分支 -> DATE（COALESCE(d, d) = 20240131 的
        # 紧凑键比较依赖 DATE 推断）。
        arguments, _ = _parenthesized(expression, tokens[1].start)
        if arguments:
            parts = [part.strip() for part in _split_top_level(arguments)
                     if part.strip()]
            date_roots = {"DATE", "DATEV2"}
            datetime_roots = {"DATETIME", "DATETIMEV2", "TIMESTAMP",
                              "TIMESTAMPV2"}
            part_roots = []
            for part in parts:
                part_roots.append(_type_root(
                    str(_infer_expression_type(part, tables, aliases,
                                               _arith_depth=_arith_depth + 1,
                                               _shape_context=_shape_context)
                        or "")).upper())
            # NULL 字面量/NULL 推断分支不参与日期合并（NULLIF(d, NULL)）。
            effective = [root for root, part in zip(part_roots, parts)
                         if root or _param_bound_category(0, tokens) == "x"
                         or True]
            effective = [root for root in part_roots if root]
            if effective and all(root in date_roots or root in datetime_roots
                                 for root in effective):
                return ("DATETIME" if any(root in datetime_roots
                                          for root in effective)
                        else "DATE")
            for part in parts:
                if _infer_expression_type(part, tables, aliases,
                                          _arith_depth=_arith_depth + 1,
                                          _shape_context=_shape_context) \
                        == "DOUBLE":
                    return "DOUBLE"
            if any(_type_root(str(_infer_expression_type(
                    part, tables, aliases,
                    _arith_depth=_arith_depth + 1,
                    _shape_context=_shape_context) or "")).upper()
                   in {"CHAR", "VARCHAR", "STRING", "TEXT"} for part in parts):
                # D-b4 g8 实测：COALESCE(NULL, '3') % 2 -> '1'（文本分支
                # 的 % 走 DOUBLE 文本）。
                return "VARCHAR"
    if head == "CASE" and _arith_depth < 64 \
            and (_top_level_arith or _shape_context):
        # D-b4 g6：CASE 的 THEN/ELSE 值类型合并（全日期 -> DATE 等），
        # 供日期表达式 × 数值的紧凑键比较使用。
        depth = 0
        marks = []
        for probe, token in enumerate(tokens):
            if token.kind != "word":
                continue
            upper = token.value.upper()
            if upper == "CASE":
                depth += 1
            elif upper == "END":
                depth -= 1
            elif depth == 1 and upper in {"THEN", "ELSE"}:
                marks.append((probe, upper))
        values = []
        for mark_index, (mark, kind) in enumerate(marks):
            # THEN/ELSE 值片段到下一个标记/收尾 END 的前一个 token 为止
            #（不含 END 本身）。
            value_end = (marks[mark_index + 1][0] - 1
                         if mark_index + 1 < len(marks) else len(tokens) - 2)
            part = expression[tokens[mark + 1].start:
                              tokens[value_end].end].strip()
            if part:
                values.append(_infer_expression_type(
                    part, tables, aliases, _arith_depth=_arith_depth + 1))
        if values:
            date_roots = {"DATE", "DATEV2"}
            datetime_roots = {"DATETIME", "DATETIMEV2", "TIMESTAMP",
                              "TIMESTAMPV2"}
            roots = [_type_root(str(item or "")).upper() for item in values]
            if roots and all(root for root in roots) \
                    and all(root in date_roots or root in datetime_roots
                            for root in roots):
                return ("DATETIME" if any(root in datetime_roots
                                          for root in roots) else "DATE")
            if any(_type_root(str(item or "")).upper() == "DOUBLE"
                   for item in values):
                return "DOUBLE"
            if any(_type_root(str(item or "")).upper()
                   in {"CHAR", "VARCHAR", "STRING", "TEXT"}
                   for item in values):
                return "VARCHAR"
    if head in {"DATE_ADD", "DATE_SUB", "ADDDATE", "SUBDATE", "days_add",
                "years_add", "months_add", "months_sub", "hours_add",
                "hours_sub"} and _arith_depth < 64 \
            and (_top_level_arith or _shape_context):
        # D-b4 g6 实测：DATE_ADD(d, INTERVAL 1 HOUR) -> DATETIME（HOUR 及
        # 更小单位将 DATE 提升为 DATETIME）。
        arguments, _ = _parenthesized(expression, tokens[1].start)
        if arguments:
            parts = [part.strip() for part in _split_top_level(arguments)
                     if part.strip()]
            base = None
            unit_text = None
            if len(parts) >= 2:
                base = _infer_expression_type(parts[0], tables, aliases,
                                              _arith_depth=_arith_depth + 1)
                for probe in range(1, len(parts)):
                    for token_u in _tokens(parts[probe]):
                        if token_u.kind == "word" and token_u.value.upper() \
                                in {"YEAR", "QUARTER", "MONTH", "WEEK", "DAY",
                                    "HOUR", "MINUTE", "SECOND",
                                    "MICROSECOND"}:
                            unit_text = token_u.value.upper()
                            break
                    if unit_text:
                        break
            if unit_text in {"HOUR", "MINUTE", "SECOND", "MICROSECOND"}:
                return "DATETIME"
            if base is not None \
                    and _type_root(str(base)).upper() in {"DATETIME",
                                                          "DATETIMEV2",
                                                          "TIMESTAMP"}:
                return "DATETIME"
            return "DATE"
    if head in {"DORIS_INTERVAL_ADD", "DORIS_INTERVAL_SUB"} \
            and _arith_depth < 64 and (_top_level_arith or _shape_context):
        arguments, _ = _parenthesized(expression, tokens[1].start)
        if arguments:
            parts = [part.strip() for part in _split_top_level(arguments)
                     if part.strip()]
            base = None
            unit = None
            if len(parts) >= 3:
                base = _infer_expression_type(parts[0], tables, aliases,
                                              _arith_depth=_arith_depth + 1)
                unit = parts[2].strip().strip("'\"").upper()
            if unit in {"HOUR", "MINUTE", "SECOND", "MICROSECOND"}:
                return "DATETIME"
            if base is not None \
                    and _type_root(str(base)).upper() in {"DATETIME",
                                                          "DATETIMEV2",
                                                          "TIMESTAMP"}:
                return "DATETIME"
            return "DATE"
    if head in {"CONCAT", "CONCAT_WS", "LOWER", "LCASE", "UPPER", "UCASE",
                "TRIM", "LTRIM", "RTRIM", "REPLACE", "SUBSTRING", "SUBSTR",
                "MID", "LEFT", "RIGHT", "REVERSE", "LPAD", "RPAD"} \
            and _top_level_arith:
        return "VARCHAR"
    if head in {"DORIS_TO_DATE", "DORIS_TO_DATE_V", "DORIS_DATE_OF_TEXT",
                "DORIS_INT_TO_DATE"}:
        return "DATE"
    if head in {"DORIS_TO_DATETIME", "DORIS_INT_TO_DATETIME"}:
        return "DATETIME"
    if head == "IF" and len(tokens) >= 3 and tokens[1].value == "(":
        # D-b4 g9：IF(cond, a, b) 结果类型取 a/b 公共类型（文本 -> VARCHAR
        # 声明供一元负号走 DOUBLE 文本；整型不声明——类型码归 Y5 已知
        # 差异；浮点 -> DOUBLE）。条件类型不参与。
        arguments, _ = _parenthesized(expression, tokens[1].start)
        if arguments:
            parts = _split_top_level(arguments)
            if len(parts) == 3 and _arith_depth < 64:
                branch_types = [
                    _infer_expression_type(part.strip(), tables, aliases,
                                           _arith_depth=_arith_depth + 1)
                    for part in parts[1:]]
                branch_roots = [_type_root(item).upper()
                                if item else None
                                for item in branch_types]
                text_roots = {"CHAR", "VARCHAR", "STRING", "TEXT"}
                float_roots = {"FLOAT", "DOUBLE", "REAL"}
                if any(root in float_roots for root in branch_roots):
                    return "DOUBLE"
                if any(root in text_roots for root in branch_roots):
                    return "VARCHAR"
                if all(branch_roots) and all(
                        root == "LARGEINT" for root in branch_roots):
                    return "LARGEINT"
                return None
    if head == "DORIS_TO_FLOAT_CAST":
        # D-b4 回归修正（r3 csn_float_* 实测）：CAST('1.005' AS FLOAT)
        # 声明 FLOAT(4)（协议按 32 位最短往返渲染 '1.005'，非 DOUBLE 的
        # '1.0049999952316284'）。
        return "FLOAT"
    if head == "DORIS_DBL_RPN":
        # D-b5 P1-A：± / * 扁平 RPN 载体含浮点叶子时声明 DOUBLE
        #（协议按 DOUBLE 渲染：CONCAT('3','') + 2 -> '5'；int-only 树
        # 不经此处——A2 dtype 走 int wrap64 精确文本）。
        return "DOUBLE"
    if head in {"DORIS_DIVIDE", "DORIS_NUM", "DORIS_TO_DOUBLE_CAST",
                "DORIS_DBL_ADD", "DORIS_DBL_SUB",
                "DORIS_DBL_MUL", "DORIS_DBL_MOD", "DORIS_SINH", "DORIS_COSH",
                "DORIS_TANH", "SINH", "COSH", "TANH", "DORIS_LN", "DORIS_LOG",
                "DORIS_EXP"}:
        # D-b A/C：除法与文本算术结果为 DOUBLE（协议文本 7 / 2 -> '3.5'、
        # vc + 1 -> '3'）；D-b2 Z3：CAST(… AS DOUBLE) 改写产物同为
        # DOUBLE 语义（SUM(CAST('nan' AS DOUBLE)) 聚合改名依赖此推断）。
        # D-b4：DORIS_DBL_*（文本列/DOUBLE 载体的 + - *）与 LN/LOG/EXP/
        # SINH/COSH/TANH 改写产物同为 DOUBLE（NaN/Infinity 文本规则、
        # 整值无小数点渲染）。
        return "DOUBLE"
    if head in {"SUM", "AVG", "MIN", "MAX"} and len(tokens) >= 3 \
            and tokens[1].value == "(":
        # D-b2 Z3：实参推断为 DOUBLE 的聚合按 DOUBLE 声明（协议文本
        # SUM(vc + 0) -> '1'、SUM(CAST('nan' AS DOUBLE)) -> 'NaN'）。
        arguments, _ = _parenthesized(expression, tokens[1].start)
        if arguments:
            parts = _split_top_level(arguments)
            if len(parts) == 1 and parts[0].strip():
                inner_text = parts[0].strip()
                if inner_text.upper().startswith("DISTINCT"):
                    inner_text = inner_text[8:].strip()
                if _infer_expression_type(inner_text, tables, aliases,
                                          _arith_depth=_arith_depth + 1) \
                        == "DOUBLE":
                    return "DOUBLE"
    # D-b3 Y5：INTERVAL 形式的结果类型码（真实 DATE(10)/DATETIME(12)）
    # 不再推断声明——声明的 DATE/DATETIME 会让二进制协议把字符串值按
    # DATE/DATETIME 编码截断小数秒/时间部分（实测 '…10:20:31.5' ->
    # '10:20:31'、int 基座 DATETIME 丢失）；值与标签不受影响，类型码
    # 归入 Y5 已知差异。
    if head in {"DORIS_DBL_SUM", "DORIS_DBL_AVG", "DORIS_DBL_MIN",
                "DORIS_DBL_MAX"}:
        # D-b 审查发现 2：DOUBLE 表达式的聚合按 DOUBLE 文本规则渲染
        # （SUM(CAST('nan' AS DOUBLE)) -> 'NaN'、MAX(CAST('inf' AS DOUBLE))
        #  -> 'Infinity'）。
        return "DOUBLE"
    if head in {"ABS", "FLOOR", "CEIL", "CEILING", "ROUND", "MOD",
                "TRUNCATE", "SIGN", "DORIS_ROUND", "DORIS_TRUNCATE",
                "DORIS_ABS", "DORIS_FLOOR", "DORIS_CEIL", "DORIS_CEILING",
                "DORIS_SIGN"}:
        # D-b F：文本列实参 -> DOUBLE 声明（协议按 DOUBLE 文本渲染：
        # MOD(vc, 2) -> '1'、CEIL(vc) -> '1'）；BIGINT/LARGEINT/整型输入
        # 由 DORIS_* 精确实现保留整数文本（审查发现 1），不在此列。
        # D-b4 P2-3：首参为 DOUBLE 类型表达式（DORIS_DIVIDE/DORIS_DBL_*
        # 产物）时结果按 DOUBLE 文本（ROUND(SUM(id) / COUNT(*), 2) ->
        # '2'、ROUND(ABS(7) / ABS(3), 2) -> '2.33'）。
        if head in {"ROUND", "TRUNCATE", "DORIS_ROUND", "DORIS_TRUNCATE"} \
                and len(tokens) >= 3 and tokens[1].value == "(":
            arguments, _ = _parenthesized(expression, tokens[1].start)
            if arguments:
                parts = _split_top_level(arguments)
                if parts and parts[0].strip() == "?" and _arith_depth < 64:
                    # P2-3/矩阵实测：ROUND(?) 绑整数/十进制形式字符串
                    # 或整数参数 -> DECIMAL(38,0)（'7'->'3.5000'、
                    # '1.5'->'1.0000'）；绑浮点/指数/宽松文本
                    # （' 7 '/'1e2'）-> DOUBLE。先于 arg_inferred 判定。
                    values = _ACTIVE_PARAM_VALUES.get()
                    bound_str = None
                    bound_int = False
                    if values:
                        position = sum(1 for token in tokens[:2]
                                       if token.kind == "symbol"
                                       and token.value == "?")
                        if position < len(values):
                            bound = values[position]
                            if isinstance(bound, str):
                                bound_str = bound
                            elif isinstance(bound, int) \
                                    and not isinstance(bound, bool):
                                bound_int = True
                    if bound_int or (bound_str is not None
                                     and _ARITH_STRICT_INT.fullmatch(
                                         bound_str.strip())):
                        return "DECIMAL"
                    if bound_str is not None:
                        stripped = bound_str.strip()
                        import re as _re
                        if _re.fullmatch(
                                r"[+-]?\d+(\.\d*)?", stripped):
                            return "DECIMAL"
                    return "DOUBLE"
                if parts and parts[0].strip() and _arith_depth < 64:
                    arg_inferred = _infer_expression_type(
                        parts[0].strip(), tables, aliases,
                        _arith_depth=_arith_depth + 1)
                    if arg_inferred == "DOUBLE":
                        return "DOUBLE"
        first_arg_text = False
        if len(tokens) >= 3 and tokens[1].value == "(":
            arg_token = tokens[2]
            if head in {"MOD", "DORIS_MOD"} and _arith_depth < 64:
                # D-b4 g10：MOD 实参推断为 DOUBLE（ABS(?) 等）时结果按
                # DOUBLE 文本（MOD(ABS(?), 3) 绑 'inf' -> 'nan' 二进制
                # 浮点载体）。
                arguments, _ = _parenthesized(expression, tokens[1].start)
                if arguments:
                    parts = _split_top_level(arguments)
                    if parts and parts[0].strip():
                        if _infer_expression_type(
                                parts[0].strip(), tables, aliases,
                                _arith_depth=_arith_depth + 1) == "DOUBLE":
                            return "DOUBLE"
            if arg_token.kind in {"word", "identifier"} \
                    and not arg_token.value[:1].isdigit():
                arg_type = _expression_column_type(
                    tokens[2:3], tables, aliases)
                if arg_type and _type_root(arg_type) in {
                        "CHAR", "VARCHAR", "STRING", "TEXT"}:
                    first_arg_text = True
            elif (arg_token.kind == "symbol" and arg_token.value == "?"
                    or arg_token.kind == "string") and head != "MOD":
                # D-b3 Y3：字符串参数/字符串字面量按列值规则走 DOUBLE 解析
                # （ABS(?) 绑 ' 1 ' -> 1.0、ABS('inf') -> 'Infinity'/
                # 二进制 inf——两种协议都与真实一致）。MOD 走字面量规则
                # （Y1：MOD(?, 2) 绑 '1' -> 1），不声明 DOUBLE。
                # D-b4 g10：`?` 绑定值为整数/浮点时按实际类型。
                if arg_token.kind == "symbol" and arg_token.value == "?":
                    category = _param_bound_category(2, tokens)
                    first_arg_text = category in {"text", "float", None}
                elif arg_token.kind == "string":
                    # D-b4 g8：字符串字面量实参可解析为有限数值时按 DECIMAL
                    # 字面量语义（ROUND('7.4', 1) - 0.4 -> '7.0' 不声明
                    # DOUBLE）；'inf'/'nan' 词按 DOUBLE（ABS('inf') ->
                    # 'Infinity'）。
                    inner_text = arg_token.value
                    if inner_text.startswith("'") and inner_text.endswith("'") \
                            and len(inner_text) >= 2:
                        inner_text = inner_text[1:-1]
                    lowered = inner_text.strip().lower()
                    if lowered.lstrip("+-") in {"inf", "infinity", "nan"}:
                        first_arg_text = True
                else:
                    first_arg_text = True
        if first_arg_text:
            # D-b4 g10：表达式含顶层算术运算符时该声明不适用——
            # ABS(?) + 1 绑整数 7 -> 8（INT，DOUBLE 声明会编码成 8.0）。
            if _top_level_arith:
                return None
            return "DOUBLE"
    if head in {"SQRT", "POW", "POWER", "EXP", "LN", "LOG", "LOG2", "LOG10",
                "SIN", "COS", "TAN", "ASIN", "ACOS", "ATAN", "ATAN2", "COT",
                "DEGREES", "RADIANS", "PI"}:
        # D-a3 X3a 实测（19030 协议原始文本）：这些函数返回 DOUBLE 语义，
        # 协议文本按 D-a DOUBLE 规则渲染（SQRT(4) -> '2'）。
        # 审查修正（D-b）：ABS/FLOOR/CEIL/CEILING/ROUND/MOD/SIGN 对 BIGINT/
        # LARGEINT 输入保留精确整数文本（ABS(-9007199254740993) ->
        # 9007199254740993、30 位 LARGEINT 原样），不得声明 DOUBLE 走浮点
        # 渲染；其 DOUBLE 字面量结果由值推断覆盖（FLOOR(2.5) -> 2.0 ->
        # DOUBLE -> '2'）。
        return "DOUBLE"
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
                    if all(root in int_roots | float_roots
                           | set(_DECIMAL_TYPES) for root in roots) \
                            and set(roots) & float_roots:
                        # x4 实测：GREATEST(ABS(id) / 2, 0.5) DOUBLE ×
                        # DECIMAL 字面量 -> DOUBLE（'1'，非 '1.0'）。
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
        # 实测（r3 of_1dot0/of_1e0/of_1e20）：裸数字字面量（含指数形态）
        # 都是 DECIMAL 字面量，列类型为 NEWDECIMAL，不是 DOUBLE。
        return "DECIMAL"
    if head in {"NOW", "CURRENT_TIMESTAMP", "DORIS_CURRENT_TIMESTAMP",
                "DATE_TRUNC", "TIMESTAMPADD"}:
        return "DATETIME"
    if head in {"CURRENT_DATE", "CURDATE", "DORIS_CURRENT_DATE"}:
        return "DATE"
    if head in {"CURRENT_TIME", "DORIS_CURRENT_TIME"}:
        return "TIME"
    if head in {"CURRENT_USER", "DORIS_CURRENT_USER"}:
        return "VARCHAR"
    if head == "LOCALTIME":
        # 实测（D-a2 R8）：LOCALTIME 裸名是 TIME，LOCALTIME() 是 DATETIME。
        if len(tokens) > 1 and tokens[1].value == "(":
            return "DATETIME"
        return "TIME"
    if head == "LOCALTIMESTAMP":
        return "DATETIME"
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
        if len(tokens) >= max_tokens and _LEX_ENFORCE_USER_LIMITS.get():
            raise DorisError(
                f"SQL 词法单元数不能超过 {max_tokens}",
                code=1235, sqlstate="42000")
        if char == "(":
            depth += 1
            if depth > max_nesting and _LEX_ENFORCE_USER_LIMITS.get():
                raise DorisError(
                    f"SQL 嵌套层数不能超过 {max_nesting}",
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
        if char == ")":
            depth = max(0, depth - 1)
        tokens.append(_Token("symbol", char, index, index + 1))
        index += 1
    return tokens
