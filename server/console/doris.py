"""Doris management API: read-only catalog inspection, preview, query, and DDL management."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote

from ..config import DEFAULT_PORTS
from ..doris.external import ExternalCatalogSecrets, normalize_allowed_pg_hosts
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
MAX_CREATE_COLUMNS = 100
QUERY_TIMEOUT = 5.0
COUNT_TIMEOUT_SECONDS = 1.5
AUTO_COUNT_MAX_BYTES = 64 * 1024 * 1024
_BUSY_TIMEOUT_MS = 5_000
_READONLY_HEADS = {"SELECT", "SHOW", "DESC", "DESCRIBE"}
_SYSTEM_DB = "information_schema"
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,62}$")
_ALLOWED_TYPES = frozenset({
    "BOOLEAN", "TINYINT", "SMALLINT", "INT", "INTEGER", "BIGINT",
    "LARGEINT", "FLOAT", "DOUBLE", "STRING", "TEXT", "DATE",
    "DATETIME", "JSON", "JSONB",
})
_PARAM_TYPE_RE = re.compile(
    r"^(VARCHAR|CHAR)\s*\(\s*\d{1,5}\s*\)$|^DECIMAL\s*\(\s*\d{1,2}(?:\s*,\s*\d{1,2})?\s*\)$",
    re.IGNORECASE,
)
_DEFAULT_KEYWORDS = frozenset({"NULL", "TRUE", "FALSE", "CURRENT_TIMESTAMP"})
_NUMBER_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_KEY_MODELS = frozenset({"DUPLICATE", "UNIQUE"})


def handle(middleware, request: Request) -> HttpResponse:
    path = request.path or ""
    parts = [part for part in path.strip("/").split("/") if part]
    if len(parts) < 2 or parts[:2] != ["api", "doris"]:
        raise ApiError("未知 Doris 接口", status=404, code="NotFound")
    action = "/".join(parts[2:])
    method = request.method
    if parts[2:3] == ["demo"]:
        return demo_api.handle(middleware, request, "doris")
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
    if parts[2:3] == ["catalogs"]:
        if len(parts) == 3 and method == "GET":
            return _list_catalogs_api(middleware)
        if len(parts) == 3 and method == "POST":
            return _create_catalog(middleware, request)
        if len(parts) == 4 and method == "DELETE":
            return _drop_catalog(middleware, unquote(parts[3]))
    raise ApiError("未知 Doris 接口", status=404, code="NotFound")


# ---------------------------------------------------------------- 环境与连接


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


def _path(middleware) -> str:
    return os.path.join(_data_dir(middleware), "doris.db")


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


def _service_info(middleware) -> tuple[int, bool, str]:
    """返回 ``(port, auth_enabled, auth_user)``（绝不返回密码）。"""
    port = DEFAULT_PORTS["doris"]
    auth_raw = None
    supervisor = getattr(middleware, "supervisor", None)
    if supervisor is not None:
        try:
            for service in supervisor.snapshot().get("services") or []:
                if service.get("name") == "doris":
                    raw_port = service.get("port")
                    port = DEFAULT_PORTS["doris"] if raw_port is None else int(raw_port)
                    break
        except Exception:  # noqa: BLE001
            pass
        if hasattr(supervisor, "active_project"):
            try:
                svc = supervisor.active_project().service("doris")
                if svc is not None:
                    auth_raw = svc.options.get("auth")
            except Exception:  # noqa: BLE001
                pass
    if isinstance(auth_raw, str) and ":" in auth_raw:
        user = auth_raw.split(":", 1)[0].strip()
        if user:
            return port, True, user
    return port, False, "root"


def _live_doris(middleware):
    supervisor = getattr(middleware, "supervisor", None)
    if supervisor is not None and hasattr(supervisor, "get_middleware"):
        try:
            return supervisor.get_middleware("doris")
        except Exception:  # noqa: BLE001
            return None
    return None


@contextmanager
def _open_readonly(path: str):
    """只读打开 SQLite 文件；避免 overview/元数据接口建库或触发写入。"""
    if not os.path.exists(path):
        yield None
        return
    try:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5.0)
        conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA query_only=ON")
    except sqlite3.Error as exc:
        raise ApiError(f"打开 Doris 数据文件失败：{exc}", status=500,
                       code="DatabaseError") from None
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def _session(middleware, database: str | None = None):
    path = _path(middleware)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    live_mw = _live_doris(middleware)
    kwargs: dict = {}
    if live_mw is not None:
        if getattr(live_mw, "catalog_secrets", None) is not None:
            kwargs["catalog_secrets"] = live_mw.catalog_secrets
        if getattr(live_mw, "allowed_pg_hosts", None) is not None:
            kwargs["allowed_pg_hosts"] = live_mw.allowed_pg_hosts
    else:
        secrets_path = os.path.join(_data_dir(middleware), ".doris_catalog_secrets.json")
        kwargs["catalog_secrets"] = ExternalCatalogSecrets(path=secrets_path)
        kwargs["allowed_pg_hosts"] = normalize_allowed_pg_hosts(None)
    try:
        conn = sqlite3.connect(path, isolation_level=None, timeout=5.0)
        conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
    except sqlite3.Error as exc:
        raise ApiError(f"打开 Doris 数据文件失败：{exc}", status=500,
                       code="DatabaseError") from None
    session = None
    try:
        session = DorisSession(conn, **kwargs)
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
    if exc.code in (1007, 1050):
        status = 409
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


def _with_deadline(conn: sqlite3.Connection, timeout_seconds: float):
    deadline = time.monotonic() + timeout_seconds

    def _check():
        return 1 if time.monotonic() > deadline else 0

    conn.set_progress_handler(_check, 5_000)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _read_external_catalogs(conn: sqlite3.Connection | None) -> list[dict]:
    if conn is None or not _table_exists(conn, "_doris_catalog_external"):
        return []
    try:
        rows = conn.execute(
            "SELECT name, catalog_type, host, port, database_name, user_name, "
            "driver_class, properties_json, create_sql "
            "FROM _doris_catalog_external ORDER BY name"
        ).fetchall()
    except sqlite3.Error:
        return []
    result: list[dict] = []
    for row in rows:
        try:
            props = json.loads(row[7]) if row[7] else {}
        except ValueError:
            props = {}
        result.append({
            "name": str(row[0]),
            "catalogType": str(row[1]),
            "host": str(row[2]),
            "port": int(row[3]),
            "database": str(row[4]),
            "user": str(row[5]),
            "driverClass": str(row[6]) if row[6] is not None else None,
            "properties": props,
            "createSql": str(row[8]),
        })
    return result


def _count_physical_rows(conn: sqlite3.Connection, physical: str,
                         deadline: float) -> int | None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    _with_deadline(conn, remaining)
    try:
        quoted = '"' + str(physical).replace('"', '""') + '"'
        row = conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()
        return int(row[0] or 0) if row else 0
    except sqlite3.Error:
        return None
    finally:
        conn.set_progress_handler(None, 0)


def _system_table_list() -> list[dict]:
    from ..doris.session import _SYSTEM_TABLES
    return [
        {
            "name": table["name"].lower(),
            "columns": len(table["columns"]),
            "keyModel": "SYSTEM",
            "keyColumns": [],
            "rows": None,
        }
        for table in _SYSTEM_TABLES.values()
    ]


# ---------------------------------------------------------------- 查询接口


def _overview(middleware, request: Request) -> HttpResponse:
    requested_db = query(request, "database", "").strip() or None
    path = _path(middleware)
    port, auth_enabled, auth_user = _service_info(middleware)
    exists, size, wal_size, mtime = _file_stats(path)
    total_size = size + wal_size

    with _open_readonly(path) as conn:
        user_dbs: list[str] = []
        db_stats: dict[str, tuple[int, dict[str, int]]] = {}
        has_db_table = conn is not None and _table_exists(conn, "_doris_catalog_databases")
        has_tbl_table = conn is not None and _table_exists(conn, "_doris_catalog_tables")
        has_key_model = False
        if conn is not None and has_db_table:
            user_dbs = [
                str(r[0]) for r in conn.execute(
                    "SELECT name FROM _doris_catalog_databases ORDER BY name"
                ).fetchall()
            ]
        if conn is not None and has_tbl_table:
            cols = {
                str(r[1]) for r in conn.execute(
                    "PRAGMA table_info(_doris_catalog_tables)"
                ).fetchall()
            }
            has_key_model = "key_model" in cols
            km_expr = "key_model" if has_key_model else "'DUPLICATE'"
            for db_name, km, cnt in conn.execute(
                f"SELECT database_name, {km_expr}, COUNT(*) "
                "FROM _doris_catalog_tables GROUP BY database_name, " + km_expr
            ).fetchall():
                key = str(db_name)
                total, models = db_stats.get(key, (0, {}))
                count = int(cnt)
                model = str(km or "DUPLICATE").upper()
                models[model] = models.get(model, 0) + count
                db_stats[key] = (total + count, models)

        all_dbs = [_SYSTEM_DB, *user_dbs]
        databases_truncated = len(all_dbs) > MAX_OVERVIEW_ITEMS
        databases = all_dbs[:MAX_OVERVIEW_ITEMS]

        system_tables_meta = _system_table_list()
        database_summaries: list[dict] = []
        for db_name in databases:
            if db_name.casefold() == _SYSTEM_DB:
                database_summaries.append({
                    "name": db_name,
                    "system": True,
                    "tableCount": len(system_tables_meta),
                    "keyModels": {},
                })
            else:
                tbl_cnt, models = db_stats.get(db_name, (0, {}))
                database_summaries.append({
                    "name": db_name,
                    "system": False,
                    "tableCount": tbl_cnt,
                    "keyModels": models,
                })

        selected = requested_db
        tables: list[dict] = []
        tables_truncated = False
        counts_skipped = total_size > AUTO_COUNT_MAX_BYTES
        total_rows: int | None = 0
        key_model_counts: dict[str, int] = {}

        if selected:
            if selected.casefold() == _SYSTEM_DB:
                tables_truncated = len(system_tables_meta) > MAX_OVERVIEW_ITEMS
                tables = system_tables_meta[:MAX_OVERVIEW_ITEMS]
                total_rows = None
                counts_skipped = True
            else:
                # 验证数据库存在（大小写敏感匹配与 DorisSession 一致）
                if selected not in user_dbs:
                    raise ApiError(f"Unknown database '{selected}'",
                                   status=404, code="DorisError")
                if conn is not None and has_tbl_table:
                    km_expr = "key_model" if has_key_model else "'DUPLICATE'"
                    rows = conn.execute(
                        f"SELECT name, physical, columns_json, key_columns_json, {km_expr} "
                        "FROM _doris_catalog_tables WHERE database_name = ? "
                        "ORDER BY name LIMIT ?",
                        (selected, MAX_OVERVIEW_ITEMS + 1),
                    ).fetchall()
                    tables_truncated = len(rows) > MAX_OVERVIEW_ITEMS
                    deadline = time.monotonic() + COUNT_TIMEOUT_SECONDS
                    for row in rows[:MAX_OVERVIEW_ITEMS]:
                        tname = str(row[0])
                        physical = str(row[1])
                        try:
                            col_list = json.loads(row[2]) if row[2] else []
                        except ValueError:
                            col_list = []
                        try:
                            key_cols = json.loads(row[3]) if row[3] else []
                        except ValueError:
                            key_cols = []
                        key_model = str(row[4] or "DUPLICATE").upper()
                        key_model_counts[key_model] = key_model_counts.get(key_model, 0) + 1
                        if counts_skipped:
                            rc = None
                        else:
                            rc = _count_physical_rows(conn, physical, deadline)
                            if rc is None:
                                counts_skipped = True
                        if rc is None or total_rows is None:
                            total_rows = None
                        else:
                            total_rows += rc
                        tables.append({
                            "name": tname,
                            "rows": rc,
                            "columns": len(col_list),
                            "keyModel": key_model,
                            "keyColumns": key_cols,
                        })
        else:
            total_rows = None

        external_catalogs = _read_external_catalogs(conn)

    return ok({
        "version": "DorisCompat v1",
        "serverVersion": "DorisCompat v1",
        "database": selected,
        "port": port,
        "authEnabled": auth_enabled,
        "authUser": auth_user,
        "databases": databases,
        "databaseSummaries": database_summaries,
        "databasesTruncated": databases_truncated,
        "file": os.path.basename(path),
        "size": size,
        "walSize": wal_size,
        "totalSize": total_size,
        "mtime": mtime,
        "tableCount": len(tables),
        "tablesTruncated": tables_truncated,
        "totalRows": total_rows,
        "countsSkipped": counts_skipped,
        "keyModelCounts": key_model_counts,
        "tables": tables,
        "externalCatalogs": external_catalogs,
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
        is_system = database.casefold() == _SYSTEM_DB
        return _bounded_ok({
            "database": database,
            "name": name,
            "keyModel": "SYSTEM" if is_system else str(record.get("key_model") or "DUPLICATE").upper(),
            "keyColumns": [] if is_system else list(record.get("key_columns") or []),
            "createSql": "" if is_system else str(record.get("create_sql") or ""),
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
        started = time.perf_counter()
        try:
            result = session.execute(
                statement, max_rows=MAX_QUERY_ROWS, max_bytes=MAX_QUERY_BYTES,
                timeout=QUERY_TIMEOUT)
        except DorisError as exc:
            raise _api_error(exc) from None
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    return _bounded_ok({
        "database": database,
        "columns": result.columns,
        "rows": [[_cell(value) for value in row] for row in result.rows],
        "rowCount": len(result.rows),
        "affectedRows": result.affected_rows,
        "truncated": result.truncated,
        "elapsedMs": elapsed_ms,
    }, MAX_QUERY_BYTES)


# ---------------------------------------------------------------- 管理写接口


def _create_database(middleware, request: Request) -> HttpResponse:
    data = read_json(request)
    name = str(data.get("name") or "").strip()
    if not _IDENT_RE.fullmatch(name):
        raise ApiError(
            "数据库名必须以字母或下划线开头，仅支持字母、数字、下划线和连字符（1-63 位）",
            status=400, code="InvalidName")
    if name.casefold() == _SYSTEM_DB:
        raise ApiError("不能创建保留系统数据库 information_schema",
                       status=400, code="InvalidName")
    with _session(middleware) as session:
        try:
            session.execute(f"CREATE DATABASE {_quote(name)}")
        except DorisError as exc:
            raise _api_error(exc) from None
    return ok({"database": name})


def _normalize_type(raw: object) -> str:
    text = " ".join(str(raw or "STRING").strip().split())
    upper = text.upper()
    if upper in _ALLOWED_TYPES:
        return upper
    if _PARAM_TYPE_RE.fullmatch(text):
        return upper
    raise ApiError(f"不支持的 Doris 列类型：{text}", status=400, code="InvalidType")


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


def _create_table(middleware, request: Request) -> HttpResponse:
    data = read_json(request)
    database = str(data.get("database") or "").strip()
    if not database:
        raise ApiError("请选择目标数据库", status=400, code="InvalidDatabase")
    if database.casefold() == _SYSTEM_DB:
        raise ApiError("不能在系统数据库 information_schema 中建表",
                       status=400, code="InvalidDatabase")
    table_name = str(data.get("name") or "").strip()
    if not _IDENT_RE.fullmatch(table_name):
        raise ApiError(
            "表名必须以字母或下划线开头，仅支持字母、数字、下划线和连字符（1-63 位）",
            status=400, code="InvalidTableName")
    key_model = str(data.get("keyModel") or "DUPLICATE").strip().upper()
    if key_model not in _KEY_MODELS:
        raise ApiError("键模型仅支持 DUPLICATE 或 UNIQUE", status=400, code="InvalidKeyModel")

    raw_columns = data.get("columns")
    if not isinstance(raw_columns, list) or not raw_columns:
        raise ApiError("至少需要定义一列", status=400, code="InvalidColumns")
    if len(raw_columns) > MAX_CREATE_COLUMNS:
        raise ApiError(f"列数不能超过 {MAX_CREATE_COLUMNS}", status=400, code="InvalidColumns")

    seen: set[str] = set()
    col_defs: list[str] = []
    key_cols: list[str] = []
    for idx, raw_col in enumerate(raw_columns):
        if not isinstance(raw_col, dict):
            raise ApiError(f"第 {idx + 1} 列格式非法", status=400, code="InvalidColumns")
        col_name = str(raw_col.get("name") or "").strip()
        if not _IDENT_RE.fullmatch(col_name):
            raise ApiError(f"第 {idx + 1} 列名非法：{col_name or '空'}",
                           status=400, code="InvalidColumnName")
        lower = col_name.lower()
        if lower in seen:
            raise ApiError(f"列名重复：{col_name}", status=400, code="DuplicateColumn")
        seen.add(lower)
        col_type = _normalize_type(raw_col.get("type"))
        nullable = bool(raw_col.get("nullable", True))
        is_key = bool(raw_col.get("isKey"))
        auto_inc = bool(raw_col.get("autoIncrement"))
        default_val = _normalize_default(raw_col.get("default"))
        if is_key:
            key_cols.append(col_name)
        parts = [_quote(col_name), col_type]
        if not nullable or (is_key and key_model == "UNIQUE"):
            parts.append("NOT NULL")
        if auto_inc:
            parts.append("AUTO_INCREMENT")
        if default_val is not None:
            parts.append(f"DEFAULT {default_val}")
        col_defs.append(" ".join(parts))

    if not key_cols:
        raise ApiError("至少勾选一个键列（Key Column）", status=400, code="InvalidKeyColumns")
    quoted_keys = ", ".join(_quote(c) for c in key_cols)
    ddl = (
        f"CREATE TABLE {_quote(table_name)} (\n  "
        + ",\n  ".join(col_defs)
        + f"\n)\n{key_model} KEY({quoted_keys})\n"
        f"DISTRIBUTED BY HASH({_quote(key_cols[0])}) BUCKETS 1\n"
        'PROPERTIES ("replication_num" = "1")'
    )

    with _session(middleware, database) as session:
        try:
            session.execute(ddl)
        except DorisError as exc:
            raise _api_error(exc) from None
    return ok({
        "database": database,
        "name": table_name,
        "keyModel": key_model,
        "keyColumns": key_cols,
        "sql": ddl,
    })


def _list_catalogs_api(middleware) -> HttpResponse:
    with _open_readonly(_path(middleware)) as conn:
        catalogs = _read_external_catalogs(conn)
    return ok({"catalogs": catalogs})


def _sql_str(value: str) -> str:
    return "'" + str(value).replace("\\", "\\\\").replace("'", "''") + "'"


def _create_catalog(middleware, request: Request) -> HttpResponse:
    data = read_json(request)
    name = str(data.get("name") or "").strip()
    if not _IDENT_RE.fullmatch(name):
        raise ApiError(
            "目录名必须以字母或下划线开头，仅支持字母、数字、下划线和连字符（1-63 位）",
            status=400, code="InvalidName")
    jdbc_url = str(data.get("jdbcUrl") or "").strip()
    user = str(data.get("user") or "").strip()
    password = str(data.get("password") or "")
    driver_class = str(data.get("driverClass") or "org.postgresql.Driver").strip()
    if not jdbc_url or not user or not password:
        raise ApiError("jdbcUrl、user 和 password 均不能为空",
                       status=400, code="InvalidCatalog")
    ddl = (
        f"CREATE CATALOG {_quote(name)} PROPERTIES (\n"
        f"  'type' = 'jdbc',\n"
        f"  'jdbc_url' = {_sql_str(jdbc_url)},\n"
        f"  'user' = {_sql_str(user)},\n"
        f"  'password' = {_sql_str(password)},\n"
        f"  'driver_class' = {_sql_str(driver_class)}\n"
        ")"
    )
    with _session(middleware) as session:
        try:
            session.execute(ddl)
        except DorisError as exc:
            raise _api_error(exc) from None
    with _open_readonly(_path(middleware)) as conn:
        catalogs = _read_external_catalogs(conn)
    created = next((c for c in catalogs if c["name"].casefold() == name.casefold()), None)
    return ok({"catalog": created, "name": name})


def _drop_catalog(middleware, name: str) -> HttpResponse:
    catalog_name = str(name or "").strip()
    if not _IDENT_RE.fullmatch(catalog_name):
        raise ApiError(f"非法目录名：{catalog_name}", status=400, code="InvalidName")
    with _session(middleware) as session:
        try:
            session.execute(f"DROP CATALOG {_quote(catalog_name)}")
        except DorisError as exc:
            raise _api_error(exc) from None
    return ok({"deleted": catalog_name})


def _quote(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def _cell(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "\\x" + bytes(value).hex()
    return str(value)
