"""Doris management API: catalog overview, bounded preview, and read-only query."""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager

from ..config import DEFAULT_PORTS
from ..doris.session import DorisError, DorisSession
from ..doris.sql import first_keyword
from ..s3.http import HttpResponse, Request
from . import demo as demo_api
from .base import ApiError, ok, query, read_json

__all__ = ["handle"]

MAX_PREVIEW_ROWS = 100
MAX_QUERY_ROWS = 500
MAX_QUERY_BYTES = 4 * 1024 * 1024
MAX_QUERY_LENGTH = 16_384
MAX_OVERVIEW_ITEMS = 500
QUERY_TIMEOUT = 5.0
_READONLY_HEADS = {"SELECT", "SHOW", "DESC", "DESCRIBE"}


def handle(middleware, request: Request) -> HttpResponse:
    path = request.path or ""
    parts = [part for part in path.strip("/").split("/") if part]
    if len(parts) < 2 or parts[:2] != ["api", "doris"]:
        raise ApiError("未知 Doris 接口", status=404, code="NotFound")
    action = "/".join(parts[2:])
    if parts[2:3] == ["demo"]:
        return demo_api.handle(middleware, request, "doris")
    if action == "overview" and request.method == "GET":
        return _overview(middleware, request)
    if action == "table" and request.method == "GET":
        return _table(middleware, request)
    if action == "query" and request.method == "POST":
        return _query(middleware, request)
    raise ApiError("未知 Doris 接口", status=404, code="NotFound")


def _data_dir(middleware) -> str:
    supervisor = getattr(middleware, "supervisor", None)
    if supervisor is not None:
        project = supervisor.snapshot().get("project") or {}
        if project.get("data"):
            return os.path.abspath(project["data"])
    return os.path.abspath(getattr(middleware, "data_dir", "data"))


def _path(middleware) -> str:
    return os.path.join(_data_dir(middleware), "doris.db")


def _configured_port(middleware) -> int:
    supervisor = getattr(middleware, "supervisor", None)
    if supervisor is not None:
        for service in supervisor.snapshot().get("services") or []:
            if service.get("name") == "doris":
                port = service.get("port")
                return DEFAULT_PORTS["doris"] if port is None else port
    return DEFAULT_PORTS["doris"]


@contextmanager
def _session(middleware, database: str | None = None):
    path = _path(middleware)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        conn = sqlite3.connect(path, isolation_level=None, timeout=5.0)
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error as exc:
        raise ApiError(f"打开 Doris 数据文件失败：{exc}", status=500,
                       code="DatabaseError") from None
    session = None
    try:
        session = DorisSession(conn)
        if database:
            try:
                session.use_database(database)
            except DorisError as exc:
                raise _api_error(exc) from None
        yield session
    finally:
        if session is not None:
            session.close()
        else:
            conn.close()


def _api_error(exc: DorisError) -> ApiError:
    status = 404 if exc.code in (1049, 1051, 1091, 1146) else 400
    return ApiError(exc.message, status=status, code="DorisError",
                    details={"mysqlCode": exc.code, "sqlstate": exc.sqlstate})


def _bounded_ok(data: dict, byte_budget: int) -> HttpResponse:
    response = ok(data)
    if len(response.body) <= byte_budget:
        return response
    rows = data.get("rows")
    if not isinstance(rows, list):
        raise ApiError("响应元数据超过字节限制", status=413,
                       code="ResponseTooLarge")
    low, high = 0, len(rows)
    best = None
    while low <= high:
        count = (low + high) // 2
        candidate = {**data, "rows": rows[:count], "truncated": True}
        if "rowCount" in candidate:
            candidate["rowCount"] = count
        if "totalRows" in candidate:
            candidate["totalRows"] = None
        limited = ok(candidate)
        if len(limited.body) <= byte_budget:
            best = limited
            low = count + 1
        else:
            high = count - 1
    if best is None:
        raise ApiError("响应元数据超过字节限制", status=413,
                       code="ResponseTooLarge")
    return best


def _overview(middleware, request: Request) -> HttpResponse:
    database = query(request, "database", "").strip() or None
    path = _path(middleware)
    with _session(middleware, database) as session:
        databases = session.list_databases(limit=MAX_OVERVIEW_ITEMS + 1)
        databases_truncated = len(databases) > MAX_OVERVIEW_ITEMS
        databases = databases[:MAX_OVERVIEW_ITEMS]
        selected = database
        tables = []
        tables_truncated = False
        if selected:
            summaries = session.table_summaries(
                selected, limit=MAX_OVERVIEW_ITEMS + 1)
            tables_truncated = len(summaries) > MAX_OVERVIEW_ITEMS
            tables = [{"name": name, "rows": None, "columns": column_count}
                      for name, column_count in summaries[:MAX_OVERVIEW_ITEMS]]
        exists = os.path.exists(path)
        return ok({
            "version": "DorisCompat v1",
            "serverVersion": "DorisCompat v1",
            "database": selected,
            "port": _configured_port(middleware),
            "databases": databases,
            "databasesTruncated": databases_truncated,
            "file": os.path.basename(path),
            "size": os.path.getsize(path) if exists else 0,
            "mtime": os.path.getmtime(path) if exists else 0,
            "tableCount": len(tables),
            "tablesTruncated": tables_truncated,
            "totalRows": None,
            "tables": tables,
        })


def _table(middleware, request: Request) -> HttpResponse:
    database = query(request, "database", "").strip()
    name = query(request, "name", "").strip()
    if not database or not name:
        raise ApiError("需要 database 和 name 参数")
    with _session(middleware, database) as session:
        record = session.table_record(database, name)
        if record is None:
            raise ApiError(f"表不存在：{database}.{name}", status=404, code="NotFound")
        try:
            result = session.execute(
                f"SELECT * FROM {_quote(name)} LIMIT {MAX_PREVIEW_ROWS + 1}",
                max_rows=MAX_PREVIEW_ROWS + 1,
                max_bytes=MAX_QUERY_BYTES,
                timeout=QUERY_TIMEOUT)
        except DorisError as exc:
            raise _api_error(exc) from None
        rows = result.rows[:MAX_PREVIEW_ROWS]
        column_names = result.columns
        truncated = result.truncated or len(result.rows) > MAX_PREVIEW_ROWS
        return _bounded_ok({
            "database": database,
            "name": name,
            "columns": record["columns"],
            "columnNames": column_names,
            "rows": [[_cell(value) for value in row] for row in rows],
            "rowCount": len(rows),
            "totalRows": None if truncated else len(result.rows),
            "limit": MAX_PREVIEW_ROWS,
            "truncated": truncated,
        }, MAX_QUERY_BYTES)


def _query(middleware, request: Request) -> HttpResponse:
    body = read_json(request)
    statement = str(body.get("sql") or "").strip()
    if not statement:
        raise ApiError("sql 不能为空")
    if len(statement.encode("utf-8")) > MAX_QUERY_LENGTH:
        raise ApiError(f"SQL 超过 {MAX_QUERY_LENGTH} 字节限制")
    try:
        head = first_keyword(statement)
    except DorisError as exc:
        raise _api_error(exc) from None
    if head not in _READONLY_HEADS:
        raise ApiError("控制台只允许 SELECT、SHOW、DESC 查询", code="ReadOnly")
    database = str(body.get("database") or "").strip() or None
    with _session(middleware, database) as session:
        try:
            result = session.execute(
                statement, max_rows=MAX_QUERY_ROWS, max_bytes=MAX_QUERY_BYTES,
                timeout=QUERY_TIMEOUT)
        except DorisError as exc:
            raise _api_error(exc) from None
    return _bounded_ok({
        "columns": result.columns,
        "rows": [[_cell(value) for value in row] for row in result.rows],
        "rowCount": len(result.rows),
        "affectedRows": result.affected_rows,
        "truncated": result.truncated,
    }, MAX_QUERY_BYTES)


def _quote(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def _cell(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "\\x" + bytes(value).hex()
    return str(value)
