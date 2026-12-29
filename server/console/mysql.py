"""控制台的 MySQL API：支持 ``mysql57`` / ``mysql80`` 的只读浏览、建表与认证管理。

接口（统一 ``{"ok": true, "data": ...}`` 包裹）：

- ``GET  /api/mysql57|mysql80/overview``：表/视图清单、行数、文件大小（含 WAL）、版本与端口；
- ``GET  /api/mysql57|mysql80/table?name=``：列结构、DDL + 前 100 行；
- ``POST /api/mysql57|mysql80/query``：``{"sql": "..."}``，只允许单条只读语句；
- ``POST /api/mysql57|mysql80/tables``：新建表；
- ``GET/PUT /api/mysql57|mysql80/auth``：查看/更新单用户认证（不含密码）；
- ``GET  /api/mysql57|mysql80/auth/password``：按需查看当前认证密码（``no-store``）；
- ``POST/DELETE /api/mysql57|mysql80/demo``：写入/清理示例表。

读取接口一律以 SQLite 只读 URI（``mode=ro``）+ ``PRAGMA query_only=ON`` 打开，
避免浏览接口意外建库或阻塞业务写入。
"""
from __future__ import annotations

import copy
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from ..config import DEFAULT_PORTS
from ..mysql import auth as mysql_auth
from ..mysql.sql import Session, first_keyword, split_statements
from ..s3.http import HttpResponse, Request
from . import demo as demo_api
from .base import ApiError, ok, query, read_json

__all__ = ["handle"]

#: 服务名 → (完整版本串, 大版本)
SERVICES = {
    "mysql57": ("5.7.44", "5.7"),
    "mysql80": ("8.0.36", "8.0"),
}

_READONLY_HEADS = {"select", "with", "show", "describe", "desc", "explain",
                   "values", "table"}
_MAX_PREVIEW_ROWS = 100
_MAX_QUERY_ROWS = 500
_MAX_QUERY_BYTES = 4 * 1024 * 1024
_MAX_QUERY_LENGTH = 16_384
_MAX_CREATE_COLUMNS = 100
_QUERY_TIMEOUT_SECONDS = 5.0
_COUNT_TIMEOUT_SECONDS = 1.5
_AUTO_COUNT_MAX_BYTES = 64 * 1024 * 1024
_BUSY_TIMEOUT_MS = 5_000
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,62}$")
_ALLOWED_TYPES = frozenset({
    "TINYINT", "SMALLINT", "MEDIUMINT", "INT", "INTEGER", "BIGINT",
    "FLOAT", "DOUBLE", "DECIMAL", "NUMERIC", "TEXT", "TINYTEXT",
    "MEDIUMTEXT", "LONGTEXT", "VARCHAR", "CHAR", "BLOB", "LONGBLOB",
    "BINARY", "VARBINARY", "DATE", "TIME", "DATETIME", "TIMESTAMP",
    "YEAR", "JSON", "BOOLEAN", "BOOL", "BIT",
})
_PARAM_TYPE_RE = re.compile(
    r"^(VARCHAR|CHAR|VARBINARY|BINARY)\s*\(\s*\d{1,5}\s*\)$"
    r"|^(DECIMAL|NUMERIC)\s*\(\s*\d{1,2}(?:\s*,\s*\d{1,2})?\s*\)$",
    re.IGNORECASE,
)
_DEFAULT_KEYWORDS = frozenset({
    "NULL", "TRUE", "FALSE", "CURRENT_TIMESTAMP", "CURRENT_DATE", "CURRENT_TIME",
})
_NUMBER_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


def handle(middleware, request: Request) -> HttpResponse:
    path = request.path or ""
    parts = [part for part in path.strip("/").split("/") if part]
    if len(parts) < 2 or parts[0] != "api" or parts[1] not in SERVICES:
        raise ApiError("未知 mysql 接口", status=404, code="NotFound")
    service = parts[1]
    action = "/".join(parts[2:])
    method = request.method
    if parts[2:3] == ["demo"]:
        return demo_api.handle(middleware, request, service)
    if action == "overview" and method == "GET":
        return _overview(middleware, service)
    if action == "table" and method == "GET":
        return _table(middleware, service, request)
    if action == "query" and method == "POST":
        return _query(middleware, service, request)
    if action == "tables" and method == "POST":
        return _create_table(middleware, service, request)
    if action == "auth" and method == "GET":
        return _get_auth(middleware, service)
    if action == "auth" and method == "PUT":
        return _update_auth(middleware, service, request)
    if action == "auth/password" and method == "GET":
        return _reveal_auth_password(middleware, service)
    raise ApiError("未知 mysql 接口", status=404, code="NotFound")


# ---------------------------------------------------------------- 环境与文件


def _data_dir(middleware) -> str:
    supervisor = getattr(middleware, "supervisor", None)
    if supervisor is not None:
        try:
            project = supervisor.snapshot().get("project") or {}
            if project.get("data"):
                return os.path.abspath(project["data"])
        except Exception:  # noqa: BLE001
            pass
    return os.path.abspath(getattr(middleware, "data_dir", "data"))


def _path(middleware, service: str) -> str:
    explicit = getattr(middleware, "path", None)
    if explicit:
        return os.fspath(explicit)
    return os.path.join(_data_dir(middleware), f"{service}.db")


def _file_stats(path: str) -> tuple[bool, int, int, float]:
    if not os.path.exists(path):
        return False, 0, 0, 0.0
    try:
        st = os.stat(path)
        size = int(st.st_size)
        mtime = float(st.st_mtime)
    except OSError:
        return False, 0, 0, 0.0
    wal_path = path + "-wal"
    wal_size = 0
    if os.path.exists(wal_path):
        try:
            wst = os.stat(wal_path)
            wal_size = int(wst.st_size)
            mtime = max(mtime, float(wst.st_mtime))
        except OSError:
            pass
    return True, size, wal_size, mtime


def _service_info(middleware, service: str) -> dict:
    """读取 MySQL 服务配置（绝不在此函数外直接返回密码）。"""
    version, major = SERVICES[service]
    port = DEFAULT_PORTS[service]
    database = "sqliteany"
    auth_plugin = mysql_auth.default_plugin(major)
    auth_raw = None

    supervisor = getattr(middleware, "supervisor", None)
    if supervisor is not None:
        try:
            for item in supervisor.snapshot().get("services") or []:
                if item.get("name") == service and item.get("port") is not None:
                    port = int(item["port"])
                    break
        except Exception:  # noqa: BLE001
            pass
        if hasattr(supervisor, "active_project"):
            try:
                svc = supervisor.active_project().service(service)
                if svc is not None:
                    database = str(svc.options.get("database") or database).strip() or "sqliteany"
                    if svc.options.get("auth_plugin"):
                        auth_plugin = str(svc.options["auth_plugin"]).strip()
                    auth_raw = svc.options.get("auth")
            except Exception:  # noqa: BLE001
                pass
    else:
        if getattr(middleware, "database", None):
            database = str(middleware.database)
        if getattr(middleware, "plugin", None):
            auth_plugin = str(middleware.plugin)
        if getattr(middleware, "port", None):
            port = int(middleware.port)
        raw = getattr(middleware, "auth", None)
        if isinstance(raw, tuple) and len(raw) == 2:
            auth_raw = f"{raw[0]}:{raw[1]}"
        elif isinstance(raw, str):
            auth_raw = raw

    auth_enabled = False
    auth_user = ""
    auth_password = ""
    if isinstance(auth_raw, dict):
        user = str(auth_raw.get("user") or "").strip()
        if user:
            auth_enabled = True
            auth_user = user
            auth_password = str(auth_raw.get("password") or "")
    elif isinstance(auth_raw, str) and ":" in auth_raw:
        user, password = auth_raw.split(":", 1)
        user = user.strip()
        if user:
            auth_enabled = True
            auth_user = user
            auth_password = password

    return {
        "version": version,
        "major": major,
        "port": port,
        "database": database,
        "authPlugin": auth_plugin,
        "authEnabled": auth_enabled,
        "authUser": auth_user,
        "_password": auth_password,
    }


def _live_mysql(middleware, service: str):
    supervisor = getattr(middleware, "supervisor", None)
    if supervisor is not None and hasattr(supervisor, "get_middleware"):
        try:
            return supervisor.get_middleware(service)
        except Exception:  # noqa: BLE001
            return None
    return None


@contextmanager
def _open_readonly(path: str):
    if not os.path.exists(path):
        raise ApiError(f"数据文件不存在：{os.path.basename(path)}", status=404,
                       code="NotFound")
    try:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5.0)
        conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA query_only=ON")
    except sqlite3.Error as exc:
        raise ApiError(f"打开数据文件失败：{exc}", status=500,
                       code="DatabaseError") from None
    try:
        yield conn
    finally:
        conn.close()


def _open_writable(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        conn = sqlite3.connect(path, isolation_level=None, timeout=5.0)
        conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        return conn
    except sqlite3.Error as exc:
        raise ApiError(f"打开数据文件失败：{exc}", status=500,
                       code="DatabaseError") from None


def _quote(name: str) -> str:
    return "`" + str(name).replace("`", "``") + "`"


def _with_deadline(conn: sqlite3.Connection, timeout_seconds: float):
    deadline = time.monotonic() + timeout_seconds

    def _check():
        return 1 if time.monotonic() > deadline else 0

    conn.set_progress_handler(_check, 5_000)


def _table_entries(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    rows = conn.execute(
        "SELECT name, type, COALESCE(sql, '') FROM sqlite_master "
        "WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name").fetchall()
    return [(str(row[0]), str(row[1]).upper(), str(row[2])) for row in rows]


def _columns(conn: sqlite3.Connection, name: str) -> list[dict]:
    rows = conn.execute(f"PRAGMA table_info({_quote(name)})").fetchall()
    return [{
        "name": str(row[1]),
        "type": str(row[2] or ""),
        "notNull": bool(row[3]),
        "default": row[4],
        "primaryKey": bool(row[5]),
    } for row in rows]


def _count_rows(conn: sqlite3.Connection, name: str,
                deadline: float) -> int | None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    _with_deadline(conn, remaining)
    try:
        row = conn.execute(f"SELECT COUNT(*) FROM {_quote(name)}").fetchone()
        return int(row[0] or 0) if row else 0
    except sqlite3.Error:
        return None
    finally:
        conn.set_progress_handler(None, 0)


def _cell(value):
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "\\x" + bytes(value).hex()
    if isinstance(value, (int, float, str, bool)):
        return value
    return str(value)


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
        candidate = {**data, "rows": rows[:count], "truncated": True,
                     "rowCount": count}
        limited = ok(candidate)
        if len(limited.body) <= byte_budget:
            best = limited
            low = count + 1
        else:
            high = count - 1
    if best is None:
        raise ApiError("单行结果超过响应字节限制", status=413,
                       code="ResponseTooLarge")
    return best


# ---------------------------------------------------------------- 查询接口


def _overview(middleware, service: str) -> HttpResponse:
    info = _service_info(middleware, service)
    path = _path(middleware, service)
    exists, size, wal_size, mtime = _file_stats(path)
    total_size = size + wal_size
    counts_skipped = total_size > _AUTO_COUNT_MAX_BYTES
    tables: list[dict] = []
    total_rows: int | None = 0

    if exists:
        with _open_readonly(path) as conn:
            deadline = time.monotonic() + _COUNT_TIMEOUT_SECONDS
            for name, obj_type, _sql in _table_entries(conn):
                columns = _columns(conn, name)
                if counts_skipped:
                    rc = None
                else:
                    rc = _count_rows(conn, name, deadline)
                    if rc is None:
                        counts_skipped = True
                if rc is None or total_rows is None:
                    total_rows = None
                else:
                    total_rows += rc
                tables.append({
                    "name": name,
                    "objectType": obj_type,
                    "rows": rc,
                    "columns": len(columns),
                })

    return ok({
        "service": service,
        "version": info["version"],
        "serverVersion": info["version"],
        "major": info["major"],
        "port": info["port"],
        "database": info["database"],
        "authPlugin": info["authPlugin"],
        "authEnabled": info["authEnabled"],
        "authUser": info["authUser"] or "root",
        "file": os.path.basename(path),
        "size": size,
        "walSize": wal_size,
        "totalSize": total_size,
        "mtime": mtime,
        "tableCount": len(tables),
        "totalRows": total_rows,
        "countsSkipped": counts_skipped,
        "tables": tables,
    })


def _table(middleware, service: str, request: Request) -> HttpResponse:
    name = query(request, "name", "").strip()
    if not name:
        raise ApiError("缺少参数 name（表名）")
    path = _path(middleware, service)
    with _open_readonly(path) as conn:
        entries = {entry[0]: entry for entry in _table_entries(conn)}
        if name not in entries:
            raise ApiError(f"表不存在：{name}", status=404, code="NotFound")
        _name, obj_type, create_sql = entries[name]
        columns = _columns(conn, name)
        _with_deadline(conn, _QUERY_TIMEOUT_SECONDS)
        try:
            cursor = conn.execute(
                f"SELECT * FROM {_quote(name)} LIMIT {_MAX_PREVIEW_ROWS}")
            rows = cursor.fetchall()
            names = [description[0] for description in (cursor.description or [])]
        except sqlite3.Error as exc:
            raise ApiError(f"读取表失败：{exc}", status=400,
                           code="QueryError") from None
        finally:
            conn.set_progress_handler(None, 0)
        total = _count_rows(
            conn, name, deadline=time.monotonic() + _COUNT_TIMEOUT_SECONDS)
        return _bounded_ok({
            "name": name,
            "objectType": obj_type,
            "createSql": create_sql,
            "columns": columns,
            "columnNames": names,
            "rows": [[_cell(value) for value in row] for row in rows],
            "rowCount": len(rows),
            "totalRows": total,
            "limit": _MAX_PREVIEW_ROWS,
        }, _MAX_QUERY_BYTES)


def _query(middleware, service: str, request: Request) -> HttpResponse:
    data = read_json(request)
    sql = str(data.get("sql") or "").strip()
    if not sql:
        raise ApiError("sql 不能为空")
    if len(sql.encode("utf-8")) > _MAX_QUERY_LENGTH:
        raise ApiError(f"SQL 超过 {_MAX_QUERY_LENGTH} 字节限制")
    statements = split_statements(sql)
    if not statements:
        raise ApiError("sql 里没有可执行的语句")
    if len(statements) > 1:
        raise ApiError("只允许执行一条只读语句（不要带多个分号）")
    statement = statements[0]
    head = first_keyword(statement).lower()
    if head not in _READONLY_HEADS:
        raise ApiError(
            f"只允许只读语句（SELECT / SHOW / DESCRIBE / EXPLAIN），"
            f"收到 {head or '空'}", status=400, code="ReadOnly")
    info = _service_info(middleware, service)
    path = _path(middleware, service)
    if not os.path.exists(path):
        raise ApiError(f"{service} 数据文件不存在：{os.path.basename(path)}",
                       status=404, code="NotFound")
    conn = _open_writable(path)
    try:
        session = Session(
            conn, database=info["database"], user="console",
            server_version=info["version"], connection_id=0)
        # Session 初始化要 ATTACH/填充 information_schema，必须在 query_only 之前；
        # 之后只执行 Session.execute 的只读分支。
        conn.execute("PRAGMA query_only=ON")
        started = time.perf_counter()
        _with_deadline(conn, _QUERY_TIMEOUT_SECONDS)
        try:
            result = session.execute(statement)
        except sqlite3.OperationalError as exc:
            if "interrupted" in str(exc).lower():
                raise ApiError(
                    f"SQL 执行超时（超过 {_QUERY_TIMEOUT_SECONDS:g} 秒）",
                    status=408, code="QueryTimeout") from None
            raise ApiError(f"SQL 执行失败：{exc}", status=400,
                           code="QueryError") from None
        except Exception as exc:  # noqa: BLE001 - 试跑框统一转成 400
            raise ApiError(f"SQL 执行失败：{exc}", status=400,
                           code="QueryError") from None
        finally:
            conn.set_progress_handler(None, 0)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        columns = [column.name for column in (result.columns or [])]
        rows = result.rows[:_MAX_QUERY_ROWS]
        return _bounded_ok({
            "database": info["database"],
            "columns": columns,
            "rows": [[_cell(value) for value in row] for row in rows],
            "rowCount": len(rows),
            "truncated": len(result.rows) > _MAX_QUERY_ROWS,
            "elapsedMs": elapsed_ms,
        }, _MAX_QUERY_BYTES)
    finally:
        conn.close()


# ---------------------------------------------------------------- 建表


def _normalize_type(raw: object) -> str:
    text = " ".join(str(raw or "VARCHAR(255)").strip().split())
    upper = text.upper()
    if upper in _ALLOWED_TYPES:
        return upper
    if _PARAM_TYPE_RE.fullmatch(text):
        return upper
    raise ApiError(f"不支持的列类型：{text}", status=400, code="InvalidType")


def _normalize_default(raw: object) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if len(text) > 256:
        raise ApiError("默认值过长（最多 256 字符）", status=400, code="InvalidDefault")
    upper = text.upper()
    if upper in _DEFAULT_KEYWORDS:
        return upper
    if _NUMBER_RE.fullmatch(text):
        return text
    if len(text) >= 2 and text[0] == "'" and text[-1] == "'":
        inner = text[1:-1].replace("''", "'")
        return "'" + inner.replace("'", "''") + "'"
    return "'" + text.replace("'", "''") + "'"


def _build_create_table_sql(table_name: str, columns: list[dict]) -> tuple[str, str]:
    pk_cols = [col["name"] for col in columns if col["primaryKey"]]
    mysql_defs: list[str] = []
    sqlite_defs: list[str] = []
    for col in columns:
        col_type = col["type"]
        # MySQL 展示 DDL
        m_parts = [_quote(col["name"]), col_type]
        if col["notNull"]:
            m_parts.append("NOT NULL")
        if col["autoIncrement"]:
            m_parts.append("AUTO_INCREMENT")
        if col["default"] is not None:
            m_parts.append(f"DEFAULT {col['default']}")
        mysql_defs.append(" ".join(m_parts))

        # SQLite 实际执行 DDL（保留 INTEGER PRIMARY KEY AUTOINCREMENT 语义）
        if col["autoIncrement"]:
            s_parts = [_quote(col["name"]), "INTEGER"]
            if len(pk_cols) == 1 and col["primaryKey"]:
                s_parts.append("PRIMARY KEY AUTOINCREMENT")
        else:
            s_parts = [_quote(col["name"]), col_type]
            if len(pk_cols) == 1 and col["primaryKey"]:
                s_parts.append("PRIMARY KEY")
        if col["notNull"]:
            s_parts.append("NOT NULL")
        if col["default"] is not None:
            s_parts.append(f"DEFAULT {col['default']}")
        sqlite_defs.append(" ".join(s_parts))

    if len(pk_cols) > 1:
        quoted_pks = ", ".join(_quote(c) for c in pk_cols)
        mysql_defs.append(f"PRIMARY KEY ({quoted_pks})")
        sqlite_defs.append(f"PRIMARY KEY ({quoted_pks})")
    elif len(pk_cols) == 1:
        mysql_defs.append(f"PRIMARY KEY ({_quote(pk_cols[0])})")

    display_ddl = f"CREATE TABLE {_quote(table_name)} (\n  " + ",\n  ".join(mysql_defs) + "\n)"
    exec_ddl = f"CREATE TABLE {_quote(table_name)} (\n  " + ",\n  ".join(sqlite_defs) + "\n)"
    return display_ddl, exec_ddl


def _create_table(middleware, service: str, request: Request) -> HttpResponse:
    data = read_json(request)
    table_name = str(data.get("name") or "").strip()
    if not _IDENT_RE.fullmatch(table_name):
        raise ApiError(
            "表名必须以字母或下划线开头，仅支持字母、数字、下划线和连字符（1-63 位）",
            status=400, code="InvalidTableName")
    if table_name.lower().startswith("sqlite_"):
        raise ApiError(f"不允许使用保留表名：{table_name}",
                       status=400, code="InvalidTableName")

    raw_columns = data.get("columns")
    if not isinstance(raw_columns, list) or not raw_columns:
        raise ApiError("至少需要定义一列", status=400, code="InvalidColumns")
    if len(raw_columns) > _MAX_CREATE_COLUMNS:
        raise ApiError(f"列数不能超过 {_MAX_CREATE_COLUMNS}",
                       status=400, code="InvalidColumns")

    columns: list[dict] = []
    seen: set[str] = set()
    for idx, raw_col in enumerate(raw_columns):
        if not isinstance(raw_col, dict):
            raise ApiError(f"第 {idx + 1} 列格式非法", status=400, code="InvalidColumns")
        col_name = str(raw_col.get("name") or "").strip()
        if not _IDENT_RE.fullmatch(col_name):
            raise ApiError(f"第 {idx + 1} 列名非法：{col_name or '空'}",
                           status=400, code="InvalidColumnName")
        key = col_name.lower()
        if key in seen:
            raise ApiError(f"列名重复：{col_name}", status=400, code="DuplicateColumn")
        seen.add(key)
        col_type = _normalize_type(raw_col.get("type"))
        default_val = _normalize_default(raw_col.get("default"))
        auto_inc = bool(raw_col.get("autoIncrement"))
        is_pk = bool(raw_col.get("primaryKey"))
        if auto_inc and not is_pk:
            raise ApiError(f"自增列 {col_name} 必须为主键",
                           status=400, code="InvalidColumns")
        columns.append({
            "name": col_name,
            "type": col_type,
            "primaryKey": is_pk,
            "notNull": bool(raw_col.get("notNull")),
            "autoIncrement": auto_inc,
            "default": default_val,
        })

    display_ddl, exec_ddl = _build_create_table_sql(table_name, columns)
    path = _path(middleware, service)
    conn = _open_writable(path)
    try:
        existing = {entry[0] for entry in _table_entries(conn)}
        if table_name in existing:
            raise ApiError(f"表已存在：{table_name}", status=409, code="AlreadyExists")
        try:
            conn.execute(exec_ddl)
        except sqlite3.Error as exc:
            raise ApiError(f"建表失败：{exc}", status=400, code="QueryError") from None
    finally:
        conn.close()
    return ok({"service": service, "name": table_name, "sql": display_ddl})


# ---------------------------------------------------------------- 认证管理


def _get_auth(middleware, service: str) -> HttpResponse:
    info = _service_info(middleware, service)
    return ok({
        "service": service,
        "authEnabled": info["authEnabled"],
        "user": info["authUser"],
        "authPlugin": info["authPlugin"],
    })


def _reveal_auth_password(middleware, service: str) -> HttpResponse:
    info = _service_info(middleware, service)
    if not info["authEnabled"]:
        raise ApiError("当前未启用密码认证", status=404, code="NotFound")
    return ok({
        "service": service,
        "user": info["authUser"],
        "password": info["_password"],
    })


def _update_auth(middleware, service: str, request: Request) -> HttpResponse:
    data = read_json(request)
    info = _service_info(middleware, service)
    enabled = bool(data.get("enabled", True))
    if not enabled:
        new_auth = None
        new_user = ""
    else:
        user = str(data.get("user") or "").strip()
        if not _IDENT_RE.fullmatch(user):
            raise ApiError(
                "用户名必须以字母或下划线开头，仅支持字母、数字、下划线和连字符（1-63 位）",
                status=400, code="InvalidUser")
        raw_pass = data.get("password")
        if raw_pass is None or str(raw_pass) == "":
            if info["authEnabled"] and info["_password"] != "":
                password = info["_password"]
            else:
                raise ApiError("启用认证时密码不能为空",
                               status=400, code="InvalidPassword")
        else:
            password = str(raw_pass)
        new_auth = f"{user}:{password}"
        new_user = user

    supervisor = getattr(middleware, "supervisor", None)
    if supervisor is None:
        raise ApiError("当前运行模式不支持在线修改认证配置",
                       status=400, code="UnsupportedMode")
    project = supervisor.active_project()
    svc = project.service(service)
    if svc is None:
        raise ApiError(f"未找到 {service} 服务配置", status=404, code="NotFound")

    old_options = copy.deepcopy(svc.options)
    live_mw = _live_mysql(middleware, service)
    synced = False
    try:
        svc.options["auth"] = new_auth
        if live_mw is not None and hasattr(live_mw, "sync_auth"):
            live_mw.sync_auth(new_auth)
            synced = True
        if hasattr(supervisor, "save_config"):
            supervisor.save_config()
    except Exception as exc:
        svc.options.clear()
        svc.options.update(old_options)
        if synced and live_mw is not None and hasattr(live_mw, "sync_auth"):
            try:
                live_mw.sync_auth(old_options.get("auth"))
            except Exception:  # noqa: BLE001
                pass
        raise ApiError(f"保存认证配置失败：{exc}", status=500,
                       code="ConfigSaveError") from None

    return ok({
        "service": service,
        "authEnabled": enabled,
        "user": new_user,
        "authPlugin": info["authPlugin"],
        "hotReloaded": synced,
    })
