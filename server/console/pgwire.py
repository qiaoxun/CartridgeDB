"""控制台的 pgwire API：支持单库 ``pgwire.db`` 与多库 ``pgwire/<db>.db``。

接口（统一 ``{"ok": true, "data": ...}`` 包裹）：

- ``GET  /api/pgwire/overview[?database=]``：库清单、表清单（含模式/行数/列数）、文件大小、版本；
- ``GET  /api/pgwire/table?name=[&database=]``：列结构（PRAGMA table_info）+ 前 100 行；
- ``POST /api/pgwire/query``：``{"sql": "...", "database": "..."}``，只允许只读的 SELECT/PRAGMA/EXPLAIN；
- ``POST /api/pgwire/databases``：``{"name": "...", "users": [...]}``，多库模式下新建数据库并热注册；
- ``POST /api/pgwire/tables``：``{"database": "...", "schema": "public", "name": "...", "columns": [...]}``，新建表；
- ``GET  /api/pgwire/users``：用户列表（不含密码）；
- ``GET  /api/pgwire/users/<name>/password``：按需查看/复制单个用户密码；
- ``POST /api/pgwire/users``：新建用户（旧 auth / Trust 模式自动迁移为 users）；
- ``PUT  /api/pgwire/users/<name>``：修改用户库权限与/或重置密码；
- ``DELETE /api/pgwire/users/<name>``：删除用户（禁止删除最后一个用户）；
- ``POST/DELETE /api/pgwire/demo[?database=]``：写入/清理示例表。

读取接口一律以 SQLite 只读 URI（``mode=ro``）+ ``PRAGMA query_only=ON`` 打开，
配合 ``busy_timeout`` 和进度中断超时，避免控制台阻塞写入或拖慢大库。
"""
from __future__ import annotations

import copy
import os
import re
import sqlite3
import time
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import unquote

from ..pgwire.sql import first_keyword, split_statements
from ..pgwire.wire import VERSION_TEXT
from ..s3.http import HttpResponse, Request
from . import demo as demo_api
from .base import ApiError, ok, query, read_json

__all__ = ["handle"]

#: 试跑框允许的语句首关键字（EXPLAIN 只解释不执行，仍是只读）
_READONLY_HEADS = {"select", "pragma", "explain"}

_MAX_PREVIEW_ROWS = 100
_MAX_QUERY_ROWS = 500
_MAX_QUERY_BYTES = 4 * 1024 * 1024
_MAX_QUERY_LENGTH = 16_384
_QUERY_TIMEOUT_SECONDS = 5.0
_COUNT_TIMEOUT_SECONDS = 1.5
#: 超过该大小（含 WAL）的库在 overview 中跳过全表 COUNT(*)，避免大库拖慢首屏
_AUTO_COUNT_MAX_BYTES = 64 * 1024 * 1024
_BUSY_TIMEOUT_MS = 5_000
_DB_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,63}$")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,62}$")
_RESERVED_TABLES = frozenset({
    "pg_tables", "pg_class", "pg_namespace", "pg_database", "pg_type",
})
_ALLOWED_TYPES = frozenset({
    "INTEGER", "INT", "BIGINT", "SMALLINT", "REAL", "FLOAT",
    "DOUBLE PRECISION", "NUMERIC", "DECIMAL", "TEXT", "VARCHAR",
    "CHAR", "BOOLEAN", "BOOL", "BLOB", "BYTEA", "DATE", "TIME",
    "TIMESTAMP", "TIMESTAMPTZ", "JSON", "JSONB", "UUID",
})
_PARAM_TYPE_RE = re.compile(
    r"^(VARCHAR|CHAR)\s*\(\s*\d{1,5}\s*\)$|^(NUMERIC|DECIMAL)\s*\(\s*\d{1,3}(?:\s*,\s*\d{1,3})?\s*\)$",
    re.IGNORECASE,
)
_DEFAULT_KEYWORDS = frozenset({
    "NULL", "TRUE", "FALSE", "CURRENT_TIMESTAMP", "CURRENT_DATE", "CURRENT_TIME",
})
_NUMBER_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_MAX_CREATE_COLUMNS = 100


def handle(middleware, request: Request) -> HttpResponse:
    path = request.path or ""
    parts = [part for part in path.strip("/").split("/") if part]
    if len(parts) < 2 or parts[0] != "api" or parts[1] != "pgwire":
        raise ApiError("未知 pgwire 接口", status=404, code="NotFound")
    action = "/".join(parts[2:])
    method = request.method
    if parts[2:3] == ["demo"]:
        return _demo(middleware, request)
    if action == "overview" and method == "GET":
        return _overview(middleware, request)
    if action == "table" and method == "GET":
        return _table(middleware, request)
    if action == "query" and method == "POST":
        return _query(middleware, request)
    if action == "databases" and method == "POST":
        return _create_database(middleware, request)
    if action == "tables" and method == "POST":
        return _create_table(middleware, request)
    if parts[2:3] == ["users"]:
        if len(parts) == 3 and method == "GET":
            return _list_users(middleware)
        if len(parts) == 3 and method == "POST":
            return _create_user(middleware, request)
        if len(parts) == 5 and parts[4] == "password" and method == "GET":
            return _reveal_user_password(middleware, unquote(parts[3]))
        if len(parts) == 4 and method == "PUT":
            return _update_user(middleware, request, unquote(parts[3]))
        if len(parts) == 4 and method == "DELETE":
            return _delete_user(middleware, unquote(parts[3]))
    raise ApiError("未知 pgwire 接口", status=404, code="NotFound")


# ---------------------------------------------------------------- 多库目录发现


def _parse_db_names(raw: object) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple)):
        items = [str(part).strip() for part in raw if str(part or "").strip()]
    else:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for name in items:
        if _DB_NAME_RE.fullmatch(name) and name not in seen:
            seen.add(name)
            result.append(name)
    return result


def _parse_users_summary(raw_users: object, raw_auth: object,
                         all_dbs: list[str]) -> list[dict]:
    """提取允许连接的用户与库列表（严禁返回密码）。"""
    if isinstance(raw_users, dict) and raw_users:
        result: list[dict] = []
        for raw_user, entry in raw_users.items():
            user = str(raw_user or "").strip()
            if not user:
                continue
            allowed: list[str] | None = None
            if isinstance(entry, dict):
                raw_dbs = entry.get("databases")
                if raw_dbs is not None:
                    allowed = _parse_db_names(raw_dbs)
            result.append({
                "name": user,
                "databases": allowed if allowed is not None else list(all_dbs),
            })
        return result
    if isinstance(raw_auth, str) and ":" in raw_auth:
        user = raw_auth.split(":", 1)[0].strip()
        if user:
            return [{"name": user, "databases": list(all_dbs)}]
    return []


def _service_config(middleware) -> tuple[str, dict, int | None]:
    """返回 ``(data_dir, pgwire_options, port)``。"""
    supervisor = getattr(middleware, "supervisor", None)
    if supervisor is not None:
        try:
            project = supervisor.active_project()
            data_dir = os.path.abspath(project.data)
            service = project.service("pgwire")
            options = dict(service.options) if service is not None else {}
            port = int(service.port) if service is not None else None
            # 若服务正在运行，以实际监听端口为准
            try:
                for item in supervisor.snapshot().get("services") or []:
                    if item.get("name") == "pgwire" and item.get("port") is not None:
                        port = int(item["port"])
                        break
            except Exception:  # noqa: BLE001
                pass
            return data_dir, options, port
        except Exception:  # noqa: BLE001 - 回退到 middleware 属性
            pass
    data_dir = os.path.abspath(middleware.data_dir)
    options: dict = {}
    if getattr(middleware, "databases", None):
        options["databases"] = list(middleware.databases)
    if getattr(middleware, "database", None):
        options["database"] = middleware.database
    if getattr(middleware, "users", None):
        options["users"] = middleware.users
    if getattr(middleware, "auth", None):
        auth = middleware.auth
        if isinstance(auth, tuple) and len(auth) == 2:
            options["auth"] = f"{auth[0]}:{auth[1]}"
        elif isinstance(auth, str):
            options["auth"] = auth
    port = getattr(middleware, "port", None)
    return data_dir, options, int(port) if port else None


def _catalog(middleware) -> dict:
    """构建当前项目的 pgwire 数据库目录。"""
    data_dir, options, port = _service_config(middleware)
    configured_dbs = _parse_db_names(options.get("databases"))
    explicit_path = getattr(middleware, "path", None)

    if configured_dbs:
        db_dir = os.path.join(data_dir, "pgwire")
        entries: dict[str, dict] = {}
        for name in configured_dbs:
            path = os.path.join(db_dir, f"{name}.db")
            entries[name] = {
                "name": name,
                "path": path,
                "file": f"pgwire/{name}.db",
                "configured": True,
            }
        # 发现 pgwire/ 目录下未写入配置的额外 .db 文件（仅合法名称）
        if os.path.isdir(db_dir):
            try:
                for filename in sorted(os.listdir(db_dir)):
                    if not filename.endswith(".db"):
                        continue
                    name = filename[:-3]
                    if name in entries or not _DB_NAME_RE.fullmatch(name):
                        continue
                    full_path = os.path.join(db_dir, filename)
                    if os.path.isfile(full_path):
                        entries[name] = {
                            "name": name,
                            "path": full_path,
                            "file": f"pgwire/{filename}",
                            "configured": False,
                        }
            except OSError:
                pass
        configured_default = str(options.get("database") or "").strip()
        default_db = (configured_default
                      if configured_default in entries
                      else configured_dbs[0])
        all_names = list(entries.keys())
        users = _parse_users_summary(options.get("users"), options.get("auth"), all_names)
        return {
            "multiDb": True,
            "dataDir": data_dir,
            "dbDir": db_dir,
            "defaultDatabase": default_db,
            "port": port or 5432,
            "entries": entries,
            "users": users,
        }

    # 单库兼容模式（未配置 databases）
    path = os.fspath(explicit_path) if explicit_path else os.path.join(data_dir, "pgwire.db")
    db_name = str(options.get("database") or "postgres").strip() or "postgres"
    entries = {
        db_name: {
            "name": db_name,
            "path": path,
            "file": os.path.basename(path),
            "configured": True,
        }
    }
    users = _parse_users_summary(options.get("users"), options.get("auth"), [db_name])
    return {
        "multiDb": False,
        "dataDir": data_dir,
        "dbDir": os.path.dirname(path),
        "defaultDatabase": db_name,
        "port": port or 5432,
        "entries": entries,
        "users": users,
    }


def _select_db(catalog: dict, requested: str | None) -> dict:
    name = str(requested or "").strip()
    if not name:
        return catalog["entries"][catalog["defaultDatabase"]]
    entry = catalog["entries"].get(name)
    if entry is None:
        raise ApiError(f"数据库不存在：{name}", status=404, code="NotFound")
    return entry


# ---------------------------------------------------------------- 文件与 SQLite


def _file_stats(path: str) -> tuple[bool, int, int, float]:
    """返回 ``(exists, db_size, wal_size, mtime)``。"""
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


def _open_readonly(path: str) -> sqlite3.Connection:
    if not os.path.exists(path):
        raise ApiError(
            f"pgwire 数据文件不存在：{os.path.basename(path)}",
            status=404, code="NotFound")
    try:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5.0)
        conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA query_only=ON")
        return conn
    except sqlite3.Error as exc:
        raise ApiError(f"打开 pgwire 数据文件失败：{exc}", status=500,
                       code="DatabaseError") from None


def _open_writable(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        conn = sqlite3.connect(path, isolation_level=None, timeout=5.0)
        conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        return conn
    except sqlite3.Error as exc:
        raise ApiError(f"打开 pgwire 数据文件失败：{exc}", status=500,
                       code="DatabaseError") from None


def _quote(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _with_deadline(conn: sqlite3.Connection, timeout_seconds: float):
    deadline = time.monotonic() + timeout_seconds

    def _check():
        return 1 if time.monotonic() > deadline else 0

    conn.set_progress_handler(_check, 5_000)


def _schemas(conn: sqlite3.Connection) -> set[str]:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='_pgwire_schemas'"
        ).fetchone()
        if not row:
            return set()
        rows = conn.execute("SELECT name FROM _pgwire_schemas ORDER BY name").fetchall()
        return {str(item[0]) for item in rows if item and item[0]}
    except sqlite3.Error:
        return set()


def _table_names(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' "
        "AND substr(name, 1, 8) <> '_pgwire_' ORDER BY name").fetchall()
    return [str(row[0]) for row in rows]


def _split_schema(name: str, known_schemas: set[str]) -> tuple[str, str]:
    if "." in name:
        prefix, short = name.split(".", 1)
        if prefix in known_schemas and short:
            return prefix, short
    return "public", name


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
                deadline: float | None = None) -> int | None:
    if deadline is not None:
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
        if deadline is not None:
            conn.set_progress_handler(None, 0)


def _cell(value):
    """把 SQLite 值变成 JSON 可序列化的形态；BLOB 显示成 ``\\x`` 十六进制。"""
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "\\x" + bytes(value).hex()
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, str)):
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


def _inspect_db_summary(entry: dict, default_db: str, users: list[dict]) -> dict:
    exists, size, wal_size, mtime = _file_stats(entry["path"])
    table_count = 0
    schema_count = 0
    if exists:
        conn = None
        try:
            conn = _open_readonly(entry["path"])
            table_names = _table_names(conn)
            table_count = len(table_names)
            schema_count = len(_schemas(conn))
        except ApiError:
            pass
        except sqlite3.Error:
            pass
        finally:
            if conn is not None:
                conn.close()
    allowed_users = [
        item["name"] for item in users
        if entry["name"] in item["databases"]
    ]
    return {
        "name": entry["name"],
        "file": entry["file"],
        "exists": exists,
        "size": size,
        "walSize": wal_size,
        "totalSize": size + wal_size,
        "mtime": mtime,
        "tableCount": table_count,
        "schemaCount": schema_count,
        "isDefault": entry["name"] == default_db,
        "configured": entry["configured"],
        "users": allowed_users,
    }


# ---------------------------------------------------------------- 接口


def _overview(middleware, request: Request) -> HttpResponse:
    catalog = _catalog(middleware)
    selected = _select_db(catalog, query(request, "database", ""))
    default_db = catalog["defaultDatabase"]
    users = catalog["users"]

    databases = [
        _inspect_db_summary(entry, default_db, users)
        for entry in catalog["entries"].values()
    ]
    selected_summary = next(
        item for item in databases if item["name"] == selected["name"])

    exists, size, wal_size, mtime = _file_stats(selected["path"])
    total_size = size + wal_size
    counts_skipped = total_size > _AUTO_COUNT_MAX_BYTES
    tables: list[dict] = []
    schemas: list[str] = ["public"]
    total_rows: int | None = 0
    if exists:
        conn = _open_readonly(selected["path"])
        try:
            known_schemas = _schemas(conn)
            seen_schemas = {"public"}
            deadline = time.monotonic() + _COUNT_TIMEOUT_SECONDS
            for name in _table_names(conn):
                schema, short_name = _split_schema(name, known_schemas)
                seen_schemas.add(schema)
                columns = _columns(conn, name)
                if counts_skipped:
                    row_count = None
                else:
                    row_count = _count_rows(conn, name, deadline=deadline)
                    if row_count is None:
                        counts_skipped = True
                if row_count is None or total_rows is None:
                    total_rows = None
                else:
                    total_rows += row_count
                tables.append({
                    "name": name,
                    "schema": schema,
                    "shortName": short_name,
                    "rows": row_count,
                    "columns": len(columns),
                })
            schemas = sorted(seen_schemas | known_schemas,
                             key=lambda s: (0 if s == "public" else 1, s))
        finally:
            conn.close()

    return ok({
        "version": VERSION_TEXT,
        "serverVersion": "16.2",
        "multiDb": catalog["multiDb"],
        "port": catalog["port"],
        "defaultDatabase": default_db,
        "database": selected["name"],
        "file": selected["file"],
        "configured": selected["configured"],
        "size": size,
        "walSize": wal_size,
        "totalSize": total_size,
        "mtime": mtime,
        "tableCount": len(tables),
        "schemaCount": len(schemas),
        "schemas": schemas,
        "totalRows": total_rows,
        "countsSkipped": counts_skipped,
        "tables": tables,
        "databases": databases,
        "allowedUsers": selected_summary["users"],
        "allUsers": [item["name"] for item in users],
    })


def _table(middleware, request: Request) -> HttpResponse:
    catalog = _catalog(middleware)
    selected = _select_db(catalog, query(request, "database", ""))
    name = query(request, "name", "").strip()
    if not name:
        raise ApiError("缺少参数 name（表名）")
    conn = _open_readonly(selected["path"])
    try:
        if name not in _table_names(conn):
            raise ApiError(f"表不存在：{name}", status=404, code="NotFound")
        known_schemas = _schemas(conn)
        schema, short_name = _split_schema(name, known_schemas)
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
            "database": selected["name"],
            "name": name,
            "schema": schema,
            "shortName": short_name,
            "columns": columns,
            "columnNames": names,
            "rows": [[_cell(value) for value in row] for row in rows],
            "rowCount": len(rows),
            "totalRows": total,
            "limit": _MAX_PREVIEW_ROWS,
        }, _MAX_QUERY_BYTES)
    finally:
        conn.close()


def _query(middleware, request: Request) -> HttpResponse:
    data = read_json(request)
    catalog = _catalog(middleware)
    requested_db = data.get("database") or query(request, "database", "")
    selected = _select_db(catalog, requested_db)
    sql = str(data.get("sql") or "").strip()
    if not sql:
        raise ApiError("sql 不能为空")
    if len(sql) > _MAX_QUERY_LENGTH:
        raise ApiError(f"sql 长度超过限制（最多 {_MAX_QUERY_LENGTH} 字符）",
                       status=400, code="QueryTooLarge")
    statements = split_statements(sql)
    if not statements:
        raise ApiError("sql 里没有可执行的语句")
    if len(statements) > 1:
        raise ApiError("只允许执行一条只读语句（不要带多个分号）")
    statement = statements[0]
    head = first_keyword(statement)
    if head not in _READONLY_HEADS:
        raise ApiError(
            f"只允许只读语句（SELECT / PRAGMA / EXPLAIN），收到 {head or '空'}",
            status=400, code="ReadOnly")
    conn = _open_readonly(selected["path"])
    try:
        started = time.perf_counter()
        _with_deadline(conn, _QUERY_TIMEOUT_SECONDS)
        try:
            cursor = conn.execute(statement)
            if cursor.description is None:
                columns: list[str] = []
                rows: list[tuple] = []
            else:
                columns = [item[0] for item in cursor.description]
                rows = cursor.fetchmany(_MAX_QUERY_ROWS + 1)
        except sqlite3.OperationalError as exc:
            message = str(exc)
            if "interrupted" in message.lower():
                raise ApiError(
                    f"SQL 执行超时（超过 {_QUERY_TIMEOUT_SECONDS:g} 秒）",
                    status=408, code="QueryTimeout") from None
            raise ApiError(f"SQL 执行失败：{exc}", status=400,
                           code="QueryError") from None
        except sqlite3.Error as exc:
            raise ApiError(f"SQL 执行失败：{exc}", status=400,
                           code="QueryError") from None
        finally:
            conn.set_progress_handler(None, 0)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        truncated = len(rows) > _MAX_QUERY_ROWS
        rows = rows[:_MAX_QUERY_ROWS]
        return _bounded_ok({
            "database": selected["name"],
            "columns": columns,
            "rows": [[_cell(value) for value in row] for row in rows],
            "rowCount": len(rows),
            "truncated": truncated,
            "elapsedMs": elapsed_ms,
        }, _MAX_QUERY_BYTES)
    finally:
        conn.close()


def _live_pgwire(middleware):
    supervisor = getattr(middleware, "supervisor", None)
    if supervisor is not None and hasattr(supervisor, "get_middleware"):
        try:
            return supervisor.get_middleware("pgwire")
        except Exception:  # noqa: BLE001
            return None
    return None


def _normalize_type(raw: object) -> str:
    text = " ".join(str(raw or "TEXT").strip().split())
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


def _build_create_table_sql(schema: str, table: str, columns: list[dict]) -> tuple[str, str]:
    physical_name = table if schema == "public" else f"{schema}.{table}"
    pk_cols = [col["name"] for col in columns if col["primaryKey"]]
    defs: list[str] = []
    for col in columns:
        parts = [_quote(col["name"]), col["type"]]
        if col["primaryKey"] and len(pk_cols) == 1:
            parts.append("PRIMARY KEY")
        if col["notNull"]:
            parts.append("NOT NULL")
        if col["default"] is not None:
            parts.append(f"DEFAULT {col['default']}")
        defs.append(" ".join(parts))
    if len(pk_cols) > 1:
        quoted_pks = ", ".join(_quote(col_name) for col_name in pk_cols)
        defs.append(f"PRIMARY KEY ({quoted_pks})")
    ddl = f"CREATE TABLE {_quote(physical_name)} (\n  " + ",\n  ".join(defs) + "\n)"
    return physical_name, ddl


def _create_database(middleware, request: Request) -> HttpResponse:
    catalog = _catalog(middleware)
    if not catalog["multiDb"]:
        raise ApiError(
            "当前为单库兼容模式（未配置 services.pgwire.databases），不能新建独立数据库",
            status=400, code="SingleDbMode")
    data = read_json(request)
    name = str(data.get("name") or "").strip()
    if not _DB_NAME_RE.fullmatch(name):
        raise ApiError(
            "数据库名仅支持字母、数字、下划线和连字符（1-63 位）",
            status=400, code="InvalidName")
    if name in catalog["entries"]:
        raise ApiError(f"数据库已存在：{name}", status=409, code="AlreadyExists")

    all_user_names = [item["name"] for item in catalog["users"]]
    raw_users = data.get("users")
    if raw_users is None:
        if "postgres" in all_user_names:
            granted_users = ["postgres"]
        elif all_user_names:
            granted_users = [all_user_names[0]]
        else:
            granted_users = []
    else:
        if not isinstance(raw_users, list):
            raise ApiError("users 必须是数组", status=400, code="InvalidUsers")
        granted_users = []
        for raw_user in raw_users:
            user = str(raw_user or "").strip()
            if not user:
                continue
            if user not in all_user_names:
                raise ApiError(f"未知用户：{user}", status=400, code="UnknownUser")
            if user not in granted_users:
                granted_users.append(user)

    db_dir = catalog["dbDir"]
    path = os.path.join(db_dir, f"{name}.db")
    if os.path.exists(path):
        raise ApiError(f"数据文件已存在：{os.path.basename(path)}",
                       status=409, code="AlreadyExists")

    live_mw = _live_pgwire(middleware)
    registered_live = False
    created_file = False
    if live_mw is not None and hasattr(live_mw, "add_database"):
        try:
            path = live_mw.add_database(name, granted_users)
            registered_live = True
            created_file = True
        except Exception as exc:
            raise ApiError(f"创建数据库失败：{exc}", status=500,
                           code="DatabaseError") from None
    else:
        os.makedirs(db_dir, exist_ok=True)
        conn = _open_writable(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS _pgwire_schemas("
                "name TEXT PRIMARY KEY, created TEXT)")
            created_file = True
        finally:
            conn.close()

    # 持久化到 config.jsonc（如果挂载了 supervisor）
    supervisor = getattr(middleware, "supervisor", None)
    if supervisor is not None and hasattr(supervisor, "save_config"):
        project = supervisor.active_project()
        service = project.service("pgwire")
        if service is not None:
            old_options = copy.deepcopy(service.options)
            try:
                raw_dbs = service.options.get("databases")
                new_dbs = _parse_db_names(raw_dbs)
                if name not in new_dbs:
                    new_dbs.append(name)
                service.options["databases"] = new_dbs
                raw_cfg_users = service.options.get("users")
                if isinstance(raw_cfg_users, dict) and granted_users:
                    for user in granted_users:
                        entry = raw_cfg_users.get(user)
                        if isinstance(entry, dict) and entry.get("databases") is not None:
                            user_dbs = _parse_db_names(entry.get("databases"))
                            if name not in user_dbs:
                                user_dbs.append(name)
                            entry["databases"] = user_dbs
                supervisor.save_config()
            except Exception as exc:
                service.options.clear()
                service.options.update(old_options)
                if registered_live and hasattr(live_mw, "remove_database_registration"):
                    live_mw.remove_database_registration(name)
                if created_file:
                    for suffix in ("", "-wal", "-shm"):
                        try:
                            if os.path.exists(path + suffix):
                                os.remove(path + suffix)
                        except OSError:
                            pass
                raise ApiError(f"保存 config.jsonc 失败：{exc}", status=500,
                               code="ConfigSaveError") from None

    return ok({
        "database": name,
        "file": f"pgwire/{name}.db",
        "users": granted_users,
        "hotReloaded": registered_live,
    })


def _create_table(middleware, request: Request) -> HttpResponse:
    catalog = _catalog(middleware)
    data = read_json(request)
    selected = _select_db(catalog, data.get("database") or query(request, "database", ""))
    if catalog["multiDb"] and not selected["configured"]:
        raise ApiError(
            f"数据库 {selected['name']} 未在配置中声明，拒绝建表",
            status=400, code="UnconfiguredDatabase")

    schema = str(data.get("schema") or "public").strip() or "public"
    if not _IDENT_RE.fullmatch(schema):
        raise ApiError(
            "模式名必须以字母或下划线开头，仅支持字母、数字、下划线和连字符（1-63 位）",
            status=400, code="InvalidSchema")
    lower_schema = schema.lower()
    if lower_schema == "pg_catalog" or lower_schema.startswith(("sqlite_", "_pgwire_")):
        raise ApiError(f"不允许使用保留模式名：{schema}", status=400, code="InvalidSchema")

    table_name = str(data.get("name") or "").strip()
    if not _IDENT_RE.fullmatch(table_name):
        raise ApiError(
            "表名必须以字母或下划线开头，仅支持字母、数字、下划线和连字符（1-63 位）",
            status=400, code="InvalidTableName")
    lower_table = table_name.lower()
    if (lower_table in _RESERVED_TABLES
            or lower_table.startswith(("sqlite_", "_pgwire_"))):
        raise ApiError(f"不允许使用保留表名：{table_name}", status=400, code="InvalidTableName")

    raw_columns = data.get("columns")
    if not isinstance(raw_columns, list) or not raw_columns:
        raise ApiError("至少需要定义一列", status=400, code="InvalidColumns")
    if len(raw_columns) > _MAX_CREATE_COLUMNS:
        raise ApiError(f"列数不能超过 {_MAX_CREATE_COLUMNS}", status=400, code="InvalidColumns")

    columns: list[dict] = []
    seen_cols: set[str] = set()
    for idx, raw_col in enumerate(raw_columns):
        if not isinstance(raw_col, dict):
            raise ApiError(f"第 {idx + 1} 列格式非法", status=400, code="InvalidColumns")
        col_name = str(raw_col.get("name") or "").strip()
        if not _IDENT_RE.fullmatch(col_name):
            raise ApiError(
                f"第 {idx + 1} 列名非法：{col_name or '空'}",
                status=400, code="InvalidColumnName")
        key = col_name.lower()
        if key in seen_cols:
            raise ApiError(f"列名重复：{col_name}", status=400, code="DuplicateColumn")
        seen_cols.add(key)
        col_type = _normalize_type(raw_col.get("type"))
        default_val = _normalize_default(raw_col.get("default"))
        columns.append({
            "name": col_name,
            "type": col_type,
            "primaryKey": bool(raw_col.get("primaryKey")),
            "notNull": bool(raw_col.get("notNull")),
            "default": default_val,
        })

    physical_name, ddl = _build_create_table_sql(schema, table_name, columns)
    live_mw = _live_pgwire(middleware)
    lock_ctx = (live_mw._write_lock_for(selected["path"])
                if live_mw is not None and hasattr(live_mw, "_write_lock_for")
                else nullcontext())
    with lock_ctx:
        conn = _open_writable(selected["path"])
        try:
            if physical_name in _table_names(conn):
                raise ApiError(f"表已存在：{physical_name}",
                               status=409, code="AlreadyExists")
            try:
                conn.execute("BEGIN IMMEDIATE")
                if schema != "public":
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS _pgwire_schemas("
                        "name TEXT PRIMARY KEY, created TEXT)")
                    conn.execute(
                        "INSERT OR IGNORE INTO _pgwire_schemas(name, created) "
                        "VALUES(?, datetime('now'))",
                        (schema,))
                conn.execute(ddl)
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise ApiError(f"建表失败：{exc}", status=400,
                               code="QueryError") from None
        finally:
            conn.close()

    return ok({
        "database": selected["name"],
        "schema": schema,
        "name": physical_name,
        "shortName": table_name,
        "sql": ddl,
    })


# ---------------------------------------------------------------- 用户管理


def _auth_state(middleware) -> tuple[str, dict, str | None]:
    """返回 ``(auth_mode, raw_users_copy, raw_auth)``。

    ``auth_mode`` 为 ``"users"`` / ``"auth"`` / ``"trust"``。
    """
    _data_dir, options, _port = _service_config(middleware)
    raw_users = options.get("users")
    raw_auth = options.get("auth")
    if isinstance(raw_users, dict) and raw_users:
        return "users", copy.deepcopy(raw_users), (str(raw_auth) if raw_auth else None)
    if isinstance(raw_auth, str) and ":" in raw_auth:
        user, password = raw_auth.split(":", 1)
        user = user.strip()
        if user and password:
            return "auth", {}, raw_auth
    return "trust", {}, None


def _user_entry_info(name: str, entry, all_dbs: list[str],
                     *, legacy: bool = False) -> dict:
    if isinstance(entry, str):
        return {
            "name": name,
            "allDatabases": True,
            "databases": list(all_dbs),
            "legacy": legacy,
        }
    if isinstance(entry, dict):
        raw_dbs = entry.get("databases")
        if raw_dbs is None:
            return {
                "name": name,
                "allDatabases": True,
                "databases": list(all_dbs),
                "legacy": legacy,
            }
        dbs = _parse_db_names(raw_dbs)
        return {
            "name": name,
            "allDatabases": False,
            "databases": dbs,
            "legacy": legacy,
        }
    return {"name": name, "allDatabases": False, "databases": [], "legacy": legacy}


def _user_password(entry) -> str:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        return str(entry.get("password") or "")
    return ""


def _validate_user_access(data: dict, catalog: dict) -> tuple[bool, list[str]]:
    all_dbs_flag = bool(data.get("allDatabases"))
    if all_dbs_flag:
        return True, []
    raw_dbs = data.get("databases")
    if not isinstance(raw_dbs, list):
        raise ApiError("请选择至少一个数据库，或开启「全部数据库」",
                       status=400, code="InvalidDatabases")
    valid_dbs = set(catalog["entries"].keys())
    selected: list[str] = []
    for raw_db in raw_dbs:
        db = str(raw_db or "").strip()
        if not db:
            continue
        if db not in valid_dbs:
            raise ApiError(f"未知数据库：{db}", status=400, code="UnknownDatabase")
        if db not in selected:
            selected.append(db)
    if not selected:
        raise ApiError("至少选择一个可访问的数据库，或开启「全部数据库」",
                       status=400, code="InvalidDatabases")
    return False, selected


def _build_user_entry(password: str, all_databases: bool,
                      databases: list[str]):
    if all_databases:
        return password
    return {"password": password, "databases": databases}


def _persist_users(middleware, new_users: dict, new_auth: str | None) -> bool:
    """持久化用户配置并热同步到运行中的 PgWireMiddleware；失败时回滚。"""
    supervisor = getattr(middleware, "supervisor", None)
    if supervisor is None:
        raise ApiError("当前运行模式不支持在线修改用户配置",
                       status=400, code="UnsupportedMode")
    project = supervisor.active_project()
    service = project.service("pgwire")
    if service is None:
        raise ApiError("未找到 pgwire 服务配置", status=404, code="NotFound")

    old_options = copy.deepcopy(service.options)
    live_mw = _live_pgwire(middleware)
    synced_live = False
    try:
        service.options["users"] = copy.deepcopy(new_users)
        service.options["auth"] = new_auth
        if live_mw is not None and hasattr(live_mw, "sync_users"):
            live_mw.sync_users(new_users, new_auth)
            synced_live = True
        if hasattr(supervisor, "save_config"):
            supervisor.save_config()
    except Exception as exc:
        service.options.clear()
        service.options.update(old_options)
        if synced_live and live_mw is not None and hasattr(live_mw, "sync_users"):
            try:
                live_mw.sync_users(old_options.get("users"), old_options.get("auth"))
            except Exception:  # noqa: BLE001
                pass
        raise ApiError(f"保存用户配置失败：{exc}", status=500,
                       code="ConfigSaveError") from None
    return synced_live


def _list_users(middleware) -> HttpResponse:
    catalog = _catalog(middleware)
    all_dbs = list(catalog["entries"].keys())
    configured_dbs = [
        name for name, entry in catalog["entries"].items() if entry["configured"]
    ]
    auth_mode, raw_users, raw_auth = _auth_state(middleware)
    items: list[dict] = []
    if auth_mode == "users":
        for name, entry in raw_users.items():
            items.append(_user_entry_info(name, entry, all_dbs))
    elif auth_mode == "auth" and raw_auth:
        user, password = raw_auth.split(":", 1)
        items.append(_user_entry_info(user.strip(), password, all_dbs, legacy=True))
    return ok({
        "authMode": auth_mode,
        "users": items,
        "databases": configured_dbs or all_dbs,
    })


def _reveal_user_password(middleware, name: str) -> HttpResponse:
    username = str(name or "").strip()
    if not username:
        raise ApiError("缺少用户名", status=400, code="InvalidUser")
    auth_mode, raw_users, raw_auth = _auth_state(middleware)
    if auth_mode == "users":
        if username not in raw_users:
            raise ApiError(f"用户不存在：{username}", status=404, code="NotFound")
        password = _user_password(raw_users[username])
        return ok({"name": username, "password": password})
    if auth_mode == "auth" and raw_auth:
        user, password = raw_auth.split(":", 1)
        if user.strip() == username:
            return ok({"name": username, "password": password})
    raise ApiError(f"用户不存在：{username}", status=404, code="NotFound")


def _create_user(middleware, request: Request) -> HttpResponse:
    catalog = _catalog(middleware)
    data = read_json(request)
    username = str(data.get("name") or "").strip()
    if not _IDENT_RE.fullmatch(username):
        raise ApiError(
            "用户名必须以字母或下划线开头，仅支持字母、数字、下划线和连字符（1-63 位）",
            status=400, code="InvalidUser")
    password = str(data.get("password") or "")
    if not password:
        raise ApiError("密码不能为空", status=400, code="InvalidPassword")
    all_dbs_flag, selected_dbs = _validate_user_access(data, catalog)

    auth_mode, raw_users, raw_auth = _auth_state(middleware)
    migrated = False
    notice = ""
    if auth_mode == "auth" and raw_auth:
        legacy_user, legacy_pass = raw_auth.split(":", 1)
        legacy_user = legacy_user.strip()
        raw_users = {legacy_user: legacy_pass}
        migrated = True
        notice = f"已自动从单用户 auth 迁移到 users 多用户模式，并保留原有账号 {legacy_user}（全部数据库权限）"
    elif auth_mode == "trust":
        raw_users = {}
        migrated = True
        notice = "已从 Trust（无认证）模式切换为多用户认证模式"

    if username in raw_users:
        raise ApiError(f"用户已存在：{username}", status=409, code="AlreadyExists")

    raw_users[username] = _build_user_entry(password, all_dbs_flag, selected_dbs)
    hot_reloaded = _persist_users(middleware, raw_users, None)
    all_dbs = list(catalog["entries"].keys())
    return ok({
        "user": _user_entry_info(username, raw_users[username], all_dbs),
        "authMode": "users",
        "migrated": migrated,
        "notice": notice,
        "hotReloaded": hot_reloaded,
    })


def _update_user(middleware, request: Request, name: str) -> HttpResponse:
    username = str(name or "").strip()
    catalog = _catalog(middleware)
    auth_mode, raw_users, raw_auth = _auth_state(middleware)
    if auth_mode == "auth" and raw_auth:
        legacy_user, legacy_pass = raw_auth.split(":", 1)
        legacy_user = legacy_user.strip()
        if username != legacy_user:
            raise ApiError(f"用户不存在：{username}", status=404, code="NotFound")
        raw_users = {legacy_user: legacy_pass}
    elif auth_mode != "users" or username not in raw_users:
        raise ApiError(f"用户不存在：{username}", status=404, code="NotFound")

    data = read_json(request)
    new_password = data.get("password")
    if new_password is None or str(new_password) == "":
        password = _user_password(raw_users[username])
    else:
        password = str(new_password)
    if not password:
        raise ApiError("密码不能为空", status=400, code="InvalidPassword")

    all_dbs_flag, selected_dbs = _validate_user_access(data, catalog)
    raw_users[username] = _build_user_entry(password, all_dbs_flag, selected_dbs)
    hot_reloaded = _persist_users(middleware, raw_users, None)
    all_dbs = list(catalog["entries"].keys())
    return ok({
        "user": _user_entry_info(username, raw_users[username], all_dbs),
        "hotReloaded": hot_reloaded,
    })


def _delete_user(middleware, name: str) -> HttpResponse:
    username = str(name or "").strip()
    auth_mode, raw_users, _raw_auth = _auth_state(middleware)
    if auth_mode == "auth":
        raise ApiError("至少保留一个用户，避免意外切换为无认证（Trust）模式",
                       status=400, code="LastUser")
    if auth_mode != "users" or username not in raw_users:
        raise ApiError(f"用户不存在：{username}", status=404, code="NotFound")
    if len(raw_users) <= 1:
        raise ApiError("至少保留一个用户，避免意外切换为无认证（Trust）模式",
                       status=400, code="LastUser")
    del raw_users[username]
    hot_reloaded = _persist_users(middleware, raw_users, None)
    return ok({"deleted": username, "hotReloaded": hot_reloaded})


def _demo(middleware, request: Request) -> HttpResponse:
    catalog = _catalog(middleware)
    if not catalog["multiDb"]:
        return demo_api.handle(middleware, request, "pgwire")
    selected = _select_db(catalog, query(request, "database", ""))
    if not selected["configured"]:
        raise ApiError(
            f"数据库 {selected['name']} 未在配置中声明，拒绝写入示例数据",
            status=400, code="UnconfiguredDatabase")
    method = (request.method or "GET").upper()
    if method == "POST":
        summary, count = _seed_file(selected["path"])
        return ok({"middleware": "pgwire", "database": selected["name"],
                   "action": "seed", "summary": summary, "count": count})
    if method == "DELETE":
        summary, count = _clear_file(selected["path"])
        return ok({"middleware": "pgwire", "database": selected["name"],
                   "action": "clear", "summary": summary, "count": count})
    raise ApiError(f"示例数据接口只支持 POST / DELETE，收到 {method}",
                   status=405, code="MethodNotAllowed")


def _seed_file(path: str) -> tuple[str, int]:
    _clear_file(path)
    conn = _open_writable(path)
    try:
        conn.execute(
            "CREATE TABLE demo_particles ("
            "id INTEGER PRIMARY KEY, name TEXT NOT NULL, symbol TEXT, kind TEXT, "
            "mass_MeV REAL, charge REAL)")
        conn.executemany(
            "INSERT INTO demo_particles(id, name, symbol, kind, mass_MeV, charge) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            [(1, "电子", "e-", "lepton", 0.511, -1),
             (2, "μ 子", "μ-", "lepton", 105.66, -1),
             (3, "质子", "p+", "baryon", 938.272, 1)])
        return "表 demo_particles：3 行", 3
    finally:
        conn.close()


def _clear_file(path: str) -> tuple[str, int]:
    if not os.path.exists(path):
        return f"没有 {os.path.basename(path)}，无需清理", 0
    conn = _open_writable(path)
    try:
        dropped = []
        for table in (demo_api.PG_TABLE, *demo_api.LEGACY_PG_TABLES):
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,)).fetchone()
            if exists:
                conn.execute(f'DROP TABLE IF EXISTS "{table}"')
                dropped.append(table)
        if not dropped:
            return "没有示例表，无需清理", 0
        return f"删除表 {', '.join(dropped)}", len(dropped)
    finally:
        conn.close()
