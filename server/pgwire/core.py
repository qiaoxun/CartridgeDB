"""PostgreSQL wire 中间件：握手、认证、连接循环与扩展查询状态机。

一条 TCP 连接 = 一个 :class:`server.pgwire.sql.Session` = 一个 ``sqlite3`` 连接。
accept、每连接一线程、异常兜底由 ``server.daemon.Server`` 统一负责；这里实现
``serve_loop``（参考 Mongo/ES 的写法），协议细节拆在 ``wire.py``，SQL 在 ``sql.py``。
"""
from __future__ import annotations

import hmac
import itertools
import os
import re
import shlex
import sqlite3
import threading
import time
import traceback

from ..daemon import Handler, Middleware
from ..log import log
from . import types, wire
from .sql import (
    INVALID_PASSWORD,
    INVALID_PARAMETER_VALUE,
    INVALID_TEXT_REPRESENTATION,
    PROTOCOL_VIOLATION,
    INTERNAL_ERROR,
    Column,
    PgError,
    Session,
    first_keyword,
    infer_param_types,
    param_indexes,
    split_statements,
)

__all__ = ["PgWireMiddleware", "PgWireHandler"]

#: 缺省数据目录：项目根下的 data/
def _default_data_dir() -> str:
    return os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "data")


INVALID_CATALOG_NAME = "3D000"
INSUFFICIENT_PRIVILEGE = "42501"
_DB_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,63}$")


def _parse_auth(raw: str | None) -> tuple[str, str] | None:
    """``user:pass`` → (user, pass)；空表示 Trust 认证，格式不对直接报错。"""
    if not raw:
        return None
    if ":" not in raw:
        raise ValueError("pgwire 的 auth 需要 user:pass 形式")
    user, password = raw.split(":", 1)
    if not user or not password:
        raise ValueError("pgwire 的 auth 用户名和密码都不能为空")
    return user, password


def _validate_db_name(raw: object) -> str:
    name = str(raw or "").strip()
    if not _DB_NAME_RE.fullmatch(name):
        raise ValueError(f"pgwire 非法的数据库名：{name!r}")
    return name


def _parse_databases(raw: object) -> list[str] | None:
    """解析可选的多库列表；为空时保持单库 ``pgwire.db`` 兼容行为。"""
    if raw is None:
        return None
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple)):
        items = [part for part in raw if str(part or "").strip()]
    else:
        raise ValueError("pgwire 的 databases 需要字符串列表或逗号分隔字符串")
    if not items:
        return None
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        name = _validate_db_name(item)
        if name not in seen:
            seen.add(name)
            result.append(name)
    return result


def _parse_users(raw: object) -> dict[str, tuple[str, frozenset[str] | None]] | None:
    """解析可选的多用户认证映射：{user: pass} 或 {user: {password, databases}}。"""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("pgwire 的 users 需要字典")
    if not raw:
        return None
    users: dict[str, tuple[str, frozenset[str] | None]] = {}
    for raw_user, entry in raw.items():
        user = str(raw_user or "").strip()
        if not user:
            raise ValueError("pgwire 的 users 用户名不能为空")
        allowed_dbs: frozenset[str] | None = None
        if isinstance(entry, str):
            password = entry
        elif isinstance(entry, dict):
            password = str(entry.get("password") or "")
            raw_dbs = entry.get("databases")
            if raw_dbs is not None:
                parsed_dbs = _parse_databases(raw_dbs)
                if parsed_dbs is None:
                    raise ValueError(f"pgwire 用户 {user!r} 的 databases 不能为空")
                allowed_dbs = frozenset(parsed_dbs)
        else:
            raise ValueError(f"pgwire 用户 {user!r} 配置格式非法")
        if not password:
            raise ValueError(f"pgwire 用户 {user!r} 的密码不能为空")
        users[user] = (password, allowed_dbs)
    return users


def _parse_options(raw: str | None) -> dict[str, str]:
    """解析 StartupMessage 的 ``options``（``-c key=value`` / ``--key=value``）。"""
    result: dict[str, str] = {}
    if not raw:
        return result
    try:
        parts = shlex.split(raw)
    except ValueError:
        return result
    index = 0
    while index < len(parts):
        part = parts[index]
        item = ""
        if part in ("-c", "--config") and index + 1 < len(parts):
            item = parts[index + 1]
            index += 1
        elif part.startswith("-c") and len(part) > 2:
            item = part[2:]
        elif part.startswith("--") and "=" in part:
            item = part[2:]
        index += 1
        if "=" in item:
            key, value = item.split("=", 1)
            if key.strip():
                result[key.strip().lower()] = value
    return result


class PgWireMiddleware(Middleware):
    """一个端口一个实例：一个 ``pgwire.db``、WAL、单库映射。"""

    name = "pgwire"
    default_port = 5432

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        data_dir = config.get("data_dir") or _default_data_dir()
        #: 控制台 API（server/console/pgwire.py）直接用这个目录找数据文件
        self.data_dir = os.path.abspath(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self.path = config.get("path") or os.path.join(self.data_dir, "pgwire.db")
        self.port = int(config.get("port") or self.default_port)
        self.bind = config.get("bind") or "127.0.0.1"
        #: 可选多库与多用户（未配置时保持单库 pgwire.db 与单 auth 兼容）
        self.databases = _parse_databases(config.get("databases"))
        self.users = _parse_users(config.get("users"))
        self.multi_db = self.databases is not None
        if self.multi_db:
            assert self.databases is not None
            self.db_dir = os.path.join(self.data_dir, "pgwire")
            os.makedirs(self.db_dir, exist_ok=True)
            self.db_paths = {
                name: os.path.join(self.db_dir, f"{name}.db")
                for name in self.databases
            }
            configured_default = str(config.get("database") or "").strip()
            if configured_default and configured_default in self.db_paths:
                self.database = configured_default
            else:
                self.database = self.databases[0]
            self.path = self.db_paths[self.database]
        else:
            self.db_dir = self.data_dir
            #: 默认数据库名；客户端 StartupMessage 里的任意库名都落到同一个文件
            self.database = str(config.get("database") or "postgres")
            self.db_paths = {self.database: self.path}
        #: ``(user, password)``，``None`` 表示 Trust（仅在未配置 ``users`` 时生效）
        self.auth = _parse_auth(config.get("auth") or config.get("pgwireauth"))
        if self.users is not None:
            self.auth_user = next(iter(self.users))
        else:
            self.auth_user = self.auth[0] if self.auth else ""
        self.max_message_size = int(
            config.get("max_message_size") or wire.DEFAULT_MAX_MESSAGE_SIZE)
        raw_busy_timeout = config.get("busy_timeout_ms")
        if raw_busy_timeout is None:
            raw_busy_timeout = 30_000
        self.busy_timeout_ms = max(1, min(300_000, int(raw_busy_timeout)))
        raw_wait_timeout = config.get("writer_wait_timeout_seconds")
        if raw_wait_timeout is None:
            raw_wait_timeout = max(30.0, self.busy_timeout_ms / 1000.0)
        self.writer_wait_timeout_seconds = max(0.05, min(300.0, float(raw_wait_timeout)))
        self.started = time.time()
        self.accepted = 0
        self.connections = 0
        self.stopping = threading.Event()
        self._lock = threading.Lock()
        self._db_write_locks: dict[str, threading.Lock] = {}
        self._handlers: set[PgWireHandler] = set()
        self._ids = itertools.count(101)
        # 建库（顺便验证路径可写）并装最小 pg_catalog 视图
        if self.multi_db:
            for path in self.db_paths.values():
                self._db_write_locks[path] = threading.Lock()
                self._init_db(path)
        else:
            self._db_write_locks[self.path] = threading.Lock()
            self._init_db(self.path)

    def _write_lock_for(self, db_path: str) -> threading.Lock:
        with self._lock:
            lock = self._db_write_locks.get(db_path)
            if lock is None:
                lock = threading.Lock()
                self._db_write_locks[db_path] = lock
            return lock

    def resolve_database(self, name: str) -> str:
        """返回逻辑库对应的 SQLite 文件路径；多库模式下拒绝未配置的库名。"""
        if not self.multi_db:
            return self.path
        path = self.db_paths.get(name)
        if path is None:
            raise PgError(INVALID_CATALOG_NAME, f'数据库不存在："{name}"')
        return path

    def add_database(self, name: str, users: list[str] | None = None) -> str:
        """运行期注册并初始化一个新的多库 SQLite 文件。"""
        if not self.multi_db or self.databases is None:
            raise PgError(INVALID_PARAMETER_VALUE, "当前不是多库模式，不能创建新数据库")
        db_name = _validate_db_name(name)
        with self._lock:
            if db_name in self.db_paths:
                raise PgError(INVALID_PARAMETER_VALUE, f'数据库已存在："{db_name}"')
            os.makedirs(self.db_dir, exist_ok=True)
            path = os.path.join(self.db_dir, f"{db_name}.db")
            self.databases.append(db_name)
            try:
                self._init_db(path)
            except Exception:
                self.databases.remove(db_name)
                raise
            self.db_paths[db_name] = path
            self._db_write_locks[path] = threading.Lock()
            if self.users is not None and users:
                for user in users:
                    entry = self.users.get(user)
                    if entry is not None:
                        password, allowed = entry
                        if allowed is not None:
                            self.users[user] = (password, allowed | {db_name})
        return path

    def remove_database_registration(self, name: str) -> None:
        """回滚运行期注册（用于配置文件写入失败时恢复内存状态）。"""
        with self._lock:
            if self.databases is not None and name in self.databases:
                self.databases.remove(name)
            path = self.db_paths.pop(name, None)
            if path is not None:
                self._db_write_locks.pop(path, None)
            if self.users is not None:
                for user, (password, allowed) in list(self.users.items()):
                    if allowed is not None and name in allowed:
                        self.users[user] = (password, allowed - {name})

    def sync_users(self, raw_users: dict | None,
                   raw_auth: str | None = None) -> None:
        """运行期原子替换内存中的多用户认证配置（仅影响新连接）。"""
        parsed_users = _parse_users(raw_users)
        parsed_auth = _parse_auth(raw_auth)
        with self._lock:
            self.users = parsed_users
            self.auth = parsed_auth
            if self.users is not None:
                self.auth_user = next(iter(self.users))
            else:
                self.auth_user = self.auth[0] if self.auth else ""

    # ------------------------------------------------------------ 初始化

    def _init_db(self, path: str | None = None) -> None:
        conn = sqlite3.connect(path or self.path, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            # 用户模式元数据：表/视图物理名是 ``schema.table``
            conn.execute(
                "CREATE TABLE IF NOT EXISTS _pgwire_schemas("
                "name TEXT PRIMARY KEY, created TEXT)")
            # 旧数据目录里的 pg_catalog 视图是静态的，启动时重建以包含模式
            for view in ("pg_tables", "pg_class", "pg_namespace",
                         "pg_database", "pg_type", "_pgwire_info_columns",
                         "_pgwire_info_schemata", "_pgwire_info_tables",
                         "_pgwire_info_table_constraints",
                         "_pgwire_info_key_column_usage",
                         "_pgwire_info_constraint_column_usage"):
                conn.execute(f"DROP VIEW IF EXISTS {view}")
            conn.execute(
                "CREATE VIEW _pgwire_info_schemata AS "
                "SELECT CAST('pg_catalog' AS TEXT) AS catalog_name, "
                "CAST('public' AS TEXT) AS schema_name, "
                "CAST('postgres' AS TEXT) AS schema_owner "
                "UNION ALL SELECT CAST('pg_catalog' AS TEXT), "
                "CAST('pg_catalog' AS TEXT), CAST('postgres' AS TEXT) "
                "UNION ALL SELECT CAST('pg_catalog' AS TEXT), "
                "CAST(name AS TEXT), CAST('postgres' AS TEXT) FROM _pgwire_schemas")
            conn.execute(
                "CREATE VIEW _pgwire_info_tables AS "
                "SELECT "
                "CAST(CASE WHEN instr(m.name, '.') > 0 "
                "THEN substr(m.name, 1, instr(m.name, '.') - 1) ELSE 'public' END AS TEXT) "
                "AS table_schema, "
                "CAST(CASE WHEN instr(m.name, '.') > 0 "
                "THEN substr(m.name, instr(m.name, '.') + 1) ELSE m.name END AS TEXT) "
                "AS table_name, "
                "CAST(CASE m.type WHEN 'table' THEN 'BASE TABLE' ELSE 'VIEW' END AS TEXT) "
                "AS table_type "
                "FROM sqlite_master AS m "
                "WHERE m.type IN ('table', 'view') "
                "AND m.name NOT LIKE 'sqlite_%' "
                "AND substr(m.name, 1, 8) <> '_pgwire_' "
                "AND m.name NOT IN ('pg_tables', 'pg_class', 'pg_namespace', 'pg_database', 'pg_type')")
            _tbl_filter = (
                "m.type = 'table' "
                "AND m.name NOT LIKE 'sqlite_%' "
                "AND substr(m.name, 1, 8) <> '_pgwire_' "
                "AND m.name NOT IN ('pg_tables', 'pg_class', 'pg_namespace', 'pg_database', 'pg_type')"
            )
            _sch_expr = (
                "CAST(CASE WHEN instr(m.name, '.') > 0 "
                "THEN substr(m.name, 1, instr(m.name, '.') - 1) ELSE 'public' END AS TEXT)"
            )
            _tbl_expr = (
                "CAST(CASE WHEN instr(m.name, '.') > 0 "
                "THEN substr(m.name, instr(m.name, '.') + 1) ELSE m.name END AS TEXT)"
            )
            _fk_sch_expr = (
                "CAST(CASE WHEN instr(fk.\"table\", '.') > 0 "
                "THEN substr(fk.\"table\", 1, instr(fk.\"table\", '.') - 1) ELSE 'public' END AS TEXT)"
            )
            _fk_tbl_expr = (
                "CAST(CASE WHEN instr(fk.\"table\", '.') > 0 "
                "THEN substr(fk.\"table\", instr(fk.\"table\", '.') + 1) ELSE fk.\"table\" END AS TEXT)"
            )
            conn.execute(
                "CREATE VIEW _pgwire_info_table_constraints AS "
                f"SELECT DISTINCT CAST('pg_catalog' AS TEXT) AS constraint_catalog, "
                f"{_sch_expr} AS constraint_schema, "
                f"CAST({_tbl_expr} || '_pkey' AS TEXT) AS constraint_name, "
                f"CAST('pg_catalog' AS TEXT) AS table_catalog, "
                f"{_sch_expr} AS table_schema, {_tbl_expr} AS table_name, "
                f"CAST('PRIMARY KEY' AS TEXT) AS constraint_type "
                f"FROM sqlite_master AS m JOIN pragma_table_info(m.name) AS p "
                f"WHERE {_tbl_filter} AND p.pk > 0 "
                "UNION ALL "
                f"SELECT DISTINCT CAST('pg_catalog' AS TEXT), {_sch_expr}, "
                f"CAST(il.name AS TEXT), CAST('pg_catalog' AS TEXT), "
                f"{_sch_expr}, {_tbl_expr}, CAST('UNIQUE' AS TEXT) "
                f"FROM sqlite_master AS m JOIN pragma_index_list(m.name) AS il "
                f"WHERE {_tbl_filter} AND il.\"unique\" = 1 AND il.origin = 'u' "
                "UNION ALL "
                f"SELECT DISTINCT CAST('pg_catalog' AS TEXT), {_sch_expr}, "
                f"CAST({_tbl_expr} || '_fkey_' || fk.id AS TEXT), CAST('pg_catalog' AS TEXT), "
                f"{_sch_expr}, {_tbl_expr}, CAST('FOREIGN KEY' AS TEXT) "
                f"FROM sqlite_master AS m JOIN pragma_foreign_key_list(m.name) AS fk "
                f"WHERE {_tbl_filter}"
            )
            conn.execute(
                "CREATE VIEW _pgwire_info_key_column_usage AS "
                f"SELECT CAST('pg_catalog' AS TEXT) AS constraint_catalog, "
                f"{_sch_expr} AS constraint_schema, "
                f"CAST({_tbl_expr} || '_pkey' AS TEXT) AS constraint_name, "
                f"CAST('pg_catalog' AS TEXT) AS table_catalog, "
                f"{_sch_expr} AS table_schema, {_tbl_expr} AS table_name, "
                f"CAST(p.name AS TEXT) AS column_name, "
                f"CAST(p.pk AS INTEGER) AS ordinal_position "
                f"FROM sqlite_master AS m JOIN pragma_table_info(m.name) AS p "
                f"WHERE {_tbl_filter} AND p.pk > 0 "
                "UNION ALL "
                f"SELECT CAST('pg_catalog' AS TEXT), {_sch_expr}, "
                f"CAST(il.name AS TEXT), CAST('pg_catalog' AS TEXT), "
                f"{_sch_expr}, {_tbl_expr}, CAST(ii.name AS TEXT), "
                f"CAST(ii.seqno + 1 AS INTEGER) "
                f"FROM sqlite_master AS m "
                f"JOIN pragma_index_list(m.name) AS il "
                f"JOIN pragma_index_info(il.name) AS ii "
                f"WHERE {_tbl_filter} AND il.\"unique\" = 1 AND il.origin = 'u' "
                "UNION ALL "
                f"SELECT CAST('pg_catalog' AS TEXT), {_sch_expr}, "
                f"CAST({_tbl_expr} || '_fkey_' || fk.id AS TEXT), CAST('pg_catalog' AS TEXT), "
                f"{_sch_expr}, {_tbl_expr}, CAST(fk.\"from\" AS TEXT), "
                f"CAST(fk.seq + 1 AS INTEGER) "
                f"FROM sqlite_master AS m JOIN pragma_foreign_key_list(m.name) AS fk "
                f"WHERE {_tbl_filter}"
            )
            conn.execute(
                "CREATE VIEW _pgwire_info_constraint_column_usage AS "
                f"SELECT CAST('pg_catalog' AS TEXT) AS table_catalog, "
                f"{_sch_expr} AS table_schema, {_tbl_expr} AS table_name, "
                f"CAST(p.name AS TEXT) AS column_name, "
                f"CAST('pg_catalog' AS TEXT) AS constraint_catalog, "
                f"{_sch_expr} AS constraint_schema, "
                f"CAST({_tbl_expr} || '_pkey' AS TEXT) AS constraint_name "
                f"FROM sqlite_master AS m JOIN pragma_table_info(m.name) AS p "
                f"WHERE {_tbl_filter} AND p.pk > 0 "
                "UNION ALL "
                f"SELECT CAST('pg_catalog' AS TEXT), {_sch_expr}, {_tbl_expr}, "
                f"CAST(ii.name AS TEXT), CAST('pg_catalog' AS TEXT), "
                f"{_sch_expr}, CAST(il.name AS TEXT) "
                f"FROM sqlite_master AS m "
                f"JOIN pragma_index_list(m.name) AS il "
                f"JOIN pragma_index_info(il.name) AS ii "
                f"WHERE {_tbl_filter} AND il.\"unique\" = 1 AND il.origin = 'u' "
                "UNION ALL "
                f"SELECT CAST('pg_catalog' AS TEXT), {_fk_sch_expr}, {_fk_tbl_expr}, "
                f"CAST(fk.\"to\" AS TEXT), CAST('pg_catalog' AS TEXT), "
                f"{_sch_expr}, CAST({_tbl_expr} || '_fkey_' || fk.id AS TEXT) "
                f"FROM sqlite_master AS m JOIN pragma_foreign_key_list(m.name) AS fk "
                f"WHERE {_tbl_filter}"
            )
            type_selects = " UNION ALL ".join(
                f"SELECT {oid} AS oid, '{tname}' AS typname, 11 AS typnamespace, "
                f"{types.size_of(oid)} AS typlen, 'b' AS typtype, ',' AS typdelim, "
                f"0 AS typarray, 0 AS typbasetype, 0 AS typnotnull, -1 AS typtypmod"
                for oid, tname in sorted(types.NAMES.items())
            )
            conn.execute(f"CREATE VIEW pg_type AS {type_selects}")
            db_names = (
                list(self.databases) if self.databases is not None else [self.database]
            )
            db_selects = " UNION ALL ".join(
                "SELECT "
                + str(16384 + idx) + " AS oid, '"
                + name.replace("'", "''") + "' AS datname, "
                + "10 AS datdba, 6 AS encoding, 'en_US.UTF-8' AS datcollate, "
                + "'en_US.UTF-8' AS datctype, 0 AS datistemplate, 1 AS datallowconn"
                for idx, name in enumerate(db_names)
            )
            conn.execute(f"CREATE VIEW pg_database AS {db_selects}")
            conn.execute(
                "CREATE VIEW _pgwire_info_columns AS "
                "SELECT "
                "CAST(CASE WHEN instr(m.name, '.') > 0 "
                "THEN substr(m.name, 1, instr(m.name, '.') - 1) ELSE 'public' END AS TEXT) "
                "AS table_schema, "
                "CAST(CASE WHEN instr(m.name, '.') > 0 "
                "THEN substr(m.name, instr(m.name, '.') + 1) ELSE m.name END AS TEXT) "
                "AS table_name, "
                "CAST(p.name AS TEXT) AS column_name, "
                "CAST(p.cid + 1 AS INTEGER) AS ordinal_position, "
                "CAST(CASE upper(p.type) "
                "WHEN 'INT' THEN 'integer' "
                "WHEN 'INTEGER' THEN 'integer' "
                "WHEN 'BIGINT' THEN 'bigint' "
                "WHEN 'SMALLINT' THEN 'smallint' "
                "WHEN 'REAL' THEN 'double precision' "
                "WHEN 'DOUBLE' THEN 'double precision' "
                "WHEN 'DOUBLE PRECISION' THEN 'double precision' "
                "WHEN 'FLOAT' THEN 'real' "
                "WHEN 'BOOLEAN' THEN 'boolean' "
                "WHEN 'TEXT' THEN 'text' "
                "WHEN 'DATE' THEN 'date' "
                "WHEN 'TIMESTAMP' THEN 'timestamp without time zone' "
                "ELSE lower(COALESCE(NULLIF(p.type, ''), 'text')) END AS TEXT) AS data_type, "
                "CAST(CASE WHEN p.\"notnull\" = 1 THEN 'NO' ELSE 'YES' END AS TEXT) AS is_nullable, "
                "CAST(p.dflt_value AS TEXT) AS column_default, "
                "CAST(NULL AS INTEGER) AS numeric_precision, "
                "CAST(NULL AS INTEGER) AS numeric_scale "
                "FROM sqlite_master AS m "
                "JOIN pragma_table_info(m.name) AS p "
                "WHERE m.type IN ('table', 'view') "
                "AND m.name NOT LIKE 'sqlite_%' "
                "AND substr(m.name, 1, 8) <> '_pgwire_' "
                "AND m.name NOT IN ('pg_tables', 'pg_class', 'pg_namespace', 'pg_database', 'pg_type')")
            conn.execute(
                "CREATE VIEW pg_tables AS "
                "SELECT CASE WHEN instr(name, '.') > 0 "
                "THEN substr(name, 1, instr(name, '.') - 1) ELSE 'public' END "
                "AS schemaname, "
                "CASE WHEN instr(name, '.') > 0 "
                "THEN substr(name, instr(name, '.') + 1) ELSE name END "
                "AS tablename, "
                "'pgwire' AS tableowner, NULL AS tablespace, "
                "0 AS hasindexes, 0 AS hasrules, 0 AS hastriggers, "
                "0 AS rowsecurity "
                "FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' "
                "AND substr(name, 1, 8) <> '_pgwire_'")
            conn.execute(
                "CREATE VIEW pg_class AS "
                "SELECT m.rowid AS oid, "
                "CASE WHEN instr(m.name, '.') > 0 "
                "THEN substr(m.name, instr(m.name, '.') + 1) ELSE m.name END "
                "AS relname, "
                "CASE WHEN instr(m.name, '.') > 0 THEN COALESCE(("
                "SELECT 2200 + rowid FROM _pgwire_schemas WHERE name = "
                "substr(m.name, 1, instr(m.name, '.') - 1)), 0) "
                "ELSE 2200 END AS relnamespace, "
                "CASE m.type WHEN 'table' THEN 'r' WHEN 'view' THEN 'v' "
                "ELSE 'i' END AS relkind, -1.0 AS reltuples, 0 AS relpages "
                "FROM sqlite_master AS m WHERE m.type IN ('table', 'view') "
                "AND m.name NOT LIKE 'sqlite_%' "
                "AND substr(m.name, 1, 8) <> '_pgwire_'")
            conn.execute(
                "CREATE VIEW pg_namespace AS "
                "SELECT 11 AS oid, 'pg_catalog' AS nspname "
                "UNION ALL SELECT 2200, 'public' "
                "UNION ALL SELECT 2200 + rowid, name FROM _pgwire_schemas")
        finally:
            conn.close()

    # ------------------------------------------------------------ 连接

    def create_handler(self, sock, addr) -> "PgWireHandler":
        handler = PgWireHandler(
            self, sock, addr, pid=next(self._ids), secret=_random_secret())
        with self._lock:
            self._handlers.add(handler)
            self.accepted += 1
            self.connections += 1
        return handler

    def handler_closed(self, handler: "PgWireHandler") -> None:
        with self._lock:
            if handler in self._handlers:
                self._handlers.discard(handler)
                self.connections -= 1

    def close(self) -> None:
        self.stopping.set()
        with self._lock:
            handlers = list(self._handlers)
        for handler in handlers:
            handler.close()

    # ------------------------------------------------------------ 运维信息

    def stats(self) -> dict:
        """控制台/测试用：连接数与文件大小。"""
        try:
            size = os.path.getsize(self.path)
        except OSError:
            size = 0
        with self._lock:
            return {"connections": self.connections, "accepted": self.accepted,
                    "size": size, "path": self.path,
                    "database": self.database}


def _random_secret() -> int:
    """BackendKeyData 的 secret：只用于回显，不做取消校验。"""
    return int.from_bytes(os.urandom(4), "big") & 0x7FFFFFFF


class _Statement:
    """Parse 存下来的预处理语句。"""

    __slots__ = ("name", "sql", "oids", "param_count")

    def __init__(self, name: str, sql: str, oids: list[int]) -> None:
        self.name = name
        self.sql = sql
        self.oids = oids
        self.param_count = max(len(oids), max(param_indexes(sql) or [0]))


class _Portal:
    """Bind 存下来的门户（语句 + 参数值 + 执行游标）。"""

    __slots__ = ("name", "statement", "values", "result_formats", "columns",
                 "formats", "result", "position", "done")

    def __init__(self, name: str, statement: _Statement, values: list,
                 result_formats: list[int]) -> None:
        self.name = name
        self.statement = statement
        self.values = values
        self.result_formats = result_formats
        self.columns = None
        self.formats = None
        self.result = None
        self.position = 0
        self.done = False


_COPY_STDIN_RE = re.compile(
    r'(?is)^\s*COPY\s+'
    r'(?:"(?:""|[^"])+"|[A-Za-z_][A-Za-z0-9_]*)(?:\.\s*'
    r'(?:"(?:""|[^"])+"|[A-Za-z_][A-Za-z0-9_]*))?'
    r'(?:\s*\(([^()]*)\))?\s+FROM\s+STDIN\s*;?\s*$'
)


def _sqlite_table_name(table_sql: str) -> str:
    """把 ``"a"."b"`` / ``a.b`` 形式的限定名换成 SQLite 实际表名 ``"a.b"``。

    sa 把带 schema 的表存成点号相连的单个表名；COPY 的行写入绕过
    _prepare 的限定名解析，需要自己换名。
    """
    m = re.fullmatch(
        r'(?is)\s*("(?:""|[^"])+"|[A-Za-z_][A-Za-z0-9_]*)\.\s*'
        r'("(?:""|[^"])+"|[A-Za-z_][A-Za-z0-9_]*)\s*',
        table_sql)
    if m is None:
        return table_sql.strip()

    def _unq(part: str) -> str:
        part = part.strip()
        if part.startswith('"') and part.endswith('"'):
            return part[1:-1].replace('""', '"')
        return part

    return '"' + _unq(m.group(1)) + "." + _unq(m.group(2)) + '"'


class _CopyInState:
    """COPY FROM STDIN 进行中的状态（目标表、目标列、已缓冲的文本数据）。

    simple=True 表示客户端走简单查询协议：CopyDone 之后由服务端补发
    ReadyForQuery（扩展协议则等客户端的 Sync）。
    """

    __slots__ = ("table_sql", "columns", "buffer", "simple")

    def __init__(self, table_sql: str, columns: list[str],
                 simple: bool = False) -> None:
        self.table_sql = table_sql
        self.columns = columns
        self.buffer = bytearray()
        self.simple = simple


def _parse_copy_text(data: bytes) -> list[list[str | None]]:
    r"""解析 PG COPY 文本格式：\t 分列，\n 分行，\N 为 NULL。

    转义：\\ → \，\b\f\n\r\t\v 为对应控制字符，\NNN 八进制。
    """
    rows: list[list[str | None]] = []
    fields: list[str | None] = []
    field = bytearray()
    is_null = False
    index = 0
    length = len(data)

    def close_field() -> None:
        nonlocal field, is_null
        if is_null and not field:
            fields.append(None)
        else:
            fields.append(field.decode("utf-8"))
        field = bytearray()
        is_null = False

    while index < length:
        char = data[index]
        if char == 0x5C:  # 反斜杠转义
            index += 1
            if index >= length:
                break
            esc = data[index]
            if esc == 0x4E and not field and not is_null:  # \N → NULL 字段
                is_null = True
                index += 1
                continue
            simple = {0x62: 8, 0x66: 12, 0x6E: 10, 0x72: 13,
                      0x74: 9, 0x76: 11, 0x5C: 0x5C}
            if esc in simple:
                field.append(simple[esc])
                index += 1
                continue
            if 0x30 <= esc <= 0x37:  # 八进制 \NNN
                value = esc - 0x30
                for _ in range(2):
                    if (index + 1 < length and 0x30 <= data[index + 1] <= 0x37):
                        index += 1
                        value = value * 8 + (data[index] - 0x30)
                    else:
                        break
                field.append(value)
                index += 1
                continue
            # 未知转义按字面量
            field.append(esc)
            index += 1
            continue
        if char == 0x09:  # \t 列分隔
            close_field()
            index += 1
            continue
        if char == 0x0A:  # \n 行分隔
            close_field()
            rows.append(fields)
            fields = []
            index += 1
            continue
        field.append(char)
        index += 1
    if fields or field or is_null:
        # 末尾没有换行的残行（客户端未按行发送）
        close_field()
        rows.append(fields)
    return rows


class PgWireHandler(Handler):
    """一条 PostgreSQL 客户端连接。"""

    def __init__(self, middleware: PgWireMiddleware, sock, addr, *, pid: int,
                 secret: int) -> None:
        super().__init__(sock, addr)
        self.mw = middleware
        self.reader = wire.WireReader(sock, middleware.max_message_size)
        self.pid = int(pid)
        self.secret = int(secret)
        self.session: Session | None = None
        self.user = ""
        self.database = middleware.database
        self.application_name = ""
        self.startup_options: dict[str, str] = {}
        self.statements: dict[str, _Statement] = {}
        self.portals: dict[str, _Portal] = {}
        self.skip_until_sync = False
        self.copy_in: _CopyInState | None = None
        self._out = bytearray()
        self._fatal_sent = False

    # ------------------------------------------------------------ 连接循环

    def execute(self, argv):  # pragma: no cover - PG 连接不走 RESP 命令接口
        raise NotImplementedError("pgwire 连接不走 RESP 命令接口")

    def serve_loop(self) -> None:
        """握手 → 消息循环；任何一步失败都先尽力回一条 ErrorResponse 再断开。"""
        try:
            if not self._handshake():
                return
            self._message_loop()
        except wire.WireError as exc:
            self._fatal(PROTOCOL_VIOLATION, f"协议错误：{exc}")
        except PgError as exc:
            self._send_error(exc)
        except (ConnectionError, OSError):
            pass
        except Exception:  # noqa: BLE001 - 连接线程不能被单条消息打死
            log("ERROR", f"[pgwire] 连接异常 {self.addr}: {traceback.format_exc()}")
            self._fatal(INTERNAL_ERROR, "内部错误：服务端异常")
        finally:
            self._flush_quietly()
            self.closed = True

    def close(self) -> None:
        if self.session is not None:
            self.session.close()
            self.session = None
        super().close()
        try:
            self.mw.handler_closed(self)
        finally:
            self.closed = True

    # ------------------------------------------------------------ 收发

    def _write(self, data: bytes) -> None:
        self._out += data
        if len(self._out) >= 64 * 1024:
            self._flush()

    def _flush(self) -> None:
        if not self._out:
            return
        data = bytes(self._out)
        self._out.clear()
        try:
            self.sock.sendall(data)
        except OSError:
            self.closed = True
            raise

    def _flush_quietly(self) -> None:
        try:
            self._flush()
        except OSError:
            pass

    def _send_error(self, exc: PgError) -> None:
        self._write(wire.error_response(
            exc.code, exc.message, severity=exc.severity, detail=exc.detail,
            hint=exc.hint, position=exc.position))

    def _fatal(self, code: str, message: str) -> None:
        """回一条 FATAL 错误并让连接结束（只发一次）。"""
        if self._fatal_sent:
            return
        self._fatal_sent = True
        self._write(wire.error_response(code, message, severity="FATAL"))
        self._flush_quietly()

    # ------------------------------------------------------------ 握手/认证

    def _handshake(self) -> bool:
        while True:
            payload = self.reader.read_startup()
            if payload is None:
                return False
            if len(payload) < 4:
                raise wire.WireError("启动报文太短，缺少协议号")
            code = int.from_bytes(payload[:4], "big", signed=True)
            if code in (wire.SSL_REQUEST, wire.GSSENC_REQUEST):
                # 不做真实 TLS/GSSAPI 加密：按协议回一个 N 表示不支持
                self._write(b"N")
                self._flush()
                continue
            if code == wire.CANCEL_REQUEST:
                # 单机单连接没有可取消的全局查询：直接关掉这条取消连接
                if self.mw.verbose:
                    log("INFO", f"[pgwire] 收到 CancelRequest {self.addr}（直接关闭）")
                return False
            if code != wire.PROTOCOL_3_0:
                self._fatal(PROTOCOL_VIOLATION,
                            f"不支持的 PostgreSQL 协议版本：{code}（只支持 3.0）")
                return False
            _code, params = wire.parse_startup(payload)
            break

        self._startup_params = params
        self.startup_options = _parse_options(params.get("options"))
        self.user = (params.get("user") or self.mw.auth_user or "postgres").strip() or "postgres"
        self.database = (params.get("database") or self.mw.database).strip() \
            or self.mw.database
        self.application_name = params.get("application_name", "")
        client_encoding = (self.startup_options.get("client_encoding")
                           or params.get("client_encoding") or "UTF8")

        if self.mw.users is not None or self.mw.auth is not None:
            if not self._authenticate():
                return False

        try:
            db_path = self.mw.resolve_database(self.database)
        except PgError as exc:
            self._fatal(exc.code, exc.message)
            return False

        if self.mw.users is not None:
            entry = self.mw.users.get(self.user)
            allowed_dbs = entry[1] if entry is not None else None
            if allowed_dbs is not None and self.database not in allowed_dbs:
                self._fatal(
                    INSUFFICIENT_PRIVILEGE,
                    f'用户 "{self.user}" 无权访问数据库 "{self.database}"')
                return False

        try:
            conn = sqlite3.connect(db_path, isolation_level=None,
                                   check_same_thread=False)
            conn.execute(f"PRAGMA busy_timeout={self.mw.busy_timeout_ms}")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
        except sqlite3.Error as exc:
            self._fatal(INTERNAL_ERROR, f"打开数据库失败：{exc}")
            return False

        self.session = Session(
            conn, user=self.user, database=self.database, backend_pid=self.pid,
            application_name=self.application_name,
            client_encoding=client_encoding, options=self.startup_options,
            writer_lock=self.mw._write_lock_for(db_path),
            writer_wait_timeout=self.mw.writer_wait_timeout_seconds)

        self._write(wire.authentication_ok())
        for name, value in self._parameter_statuses():
            self._write(wire.parameter_status(name, value))
        self._write(wire.backend_key_data(self.pid, self.secret))
        self._write(wire.ready_for_query("I"))
        self._flush()
        if self.mw.verbose:
            log("INFO", f"[pgwire] 会话已建立 {self.addr} "
                        f"user={self.user} database={self.database}")
        return True

    def _authenticate(self) -> bool:
        """明文口令认证：AuthenticationCleartextPassword → PasswordMessage。"""
        self._write(wire.authentication_cleartext_password())
        self._flush()
        message = self.reader.read_message()
        if message is None:
            return False
        mtype, payload = message
        if mtype != b"p":
            self._fatal(PROTOCOL_VIOLATION,
                        f"认证阶段期望口令消息（p），收到 {mtype!r}")
            return False
        try:
            password = wire.parse_password(payload)
        except wire.WireError as exc:
            self._fatal(PROTOCOL_VIOLATION, f"口令消息非法：{exc}")
            return False
        if self.mw.users is not None:
            entry = self.mw.users.get(self.user)
            if entry is None:
                self._fatal(INVALID_PASSWORD,
                            f'用户 "{self.user}" 口令认证失败')
                return False
            expected_password, _allowed_dbs = entry
            if not hmac.compare_digest(
                    password.encode("utf-8"), expected_password.encode("utf-8")):
                self._fatal(INVALID_PASSWORD,
                            f'用户 "{self.user}" 口令认证失败')
                return False
            return True
        assert self.mw.auth is not None
        expected_user, expected_password = self.mw.auth
        if self.user != expected_user or not hmac.compare_digest(
                password.encode("utf-8"), expected_password.encode("utf-8")):
            self._fatal(INVALID_PASSWORD,
                        f'用户 "{self.user}" 口令认证失败')
            return False
        return True

    def _parameter_statuses(self) -> list[tuple[str, str]]:
        """启动时下发的 ParameterStatus；值与会话设置保持一致。"""
        settings = self.session.settings if self.session else {}
        pairs = [
            ("server_version", wire.SERVER_VERSION),
            ("server_encoding", settings.get("server_encoding", "UTF8")),
            ("client_encoding", settings.get("client_encoding", "UTF8")),
            ("application_name", settings.get("application_name", "")),
            ("DateStyle", settings.get("datestyle", "ISO, MDY")),
            ("IntervalStyle", settings.get("intervalstyle", "postgres")),
            ("TimeZone", settings.get("timezone", "UTC")),
            ("integer_datetimes", settings.get("integer_datetimes", "on")),
            ("standard_conforming_strings",
             settings.get("standard_conforming_strings", "on")),
            ("is_superuser", settings.get("is_superuser", "on")),
            ("session_authorization", settings.get("session_authorization",
                                                  self.user)),
            ("default_transaction_read_only",
             settings.get("default_transaction_read_only", "off")),
            ("in_hot_standby", settings.get("in_hot_standby", "off")),
        ]
        return pairs

    # ------------------------------------------------------------ 消息循环

    def _message_loop(self) -> None:
        while not self.closed and not self.mw.stopping.is_set():
            try:
                message = self.reader.read_message()
            except wire.WireError as exc:
                self._fatal(PROTOCOL_VIOLATION, f"协议错误：{exc}")
                return
            if message is None:
                return
            self.mw.requests += 1
            mtype, payload = message
            if self.skip_until_sync and mtype not in (b"S", b"X", b"H"):
                # 扩展查询出错后，协议要求忽略到 Sync 为止
                continue
            try:
                keep_open = self._dispatch(mtype, payload)
            except PgError as exc:
                if self.session is not None:
                    self.session.record_error()
                self._send_error(exc)
                if exc.severity == "FATAL":
                    self._flush_quietly()
                    return
                if mtype != b"Q":
                    self.skip_until_sync = True
            except Exception:  # noqa: BLE001
                log("ERROR", f"[pgwire] 命令异常 {self.addr}: {traceback.format_exc()}")
                if self.session is not None:
                    self.session.record_error()
                self._send_error(PgError(INTERNAL_ERROR, "内部错误：服务端异常"))
                if mtype != b"Q":
                    self.skip_until_sync = True
            self._flush()
            if not keep_open:
                return

    def _dispatch(self, mtype: bytes, payload: bytes) -> bool:
        if mtype == b"Q":
            self._simple_query(payload)
            return True
        if mtype == b"P":
            self._handle_parse(payload)
            return True
        if mtype == b"B":
            self._handle_bind(payload)
            return True
        if mtype == b"D":
            self._handle_describe(payload)
            return True
        if mtype == b"E":
            self._handle_execute(payload)
            return True
        if mtype == b"C":
            self._handle_close(payload)
            return True
        if mtype == b"S":
            self._write(wire.ready_for_query(
                self.session.tx_status if self.session else "I"))
            self.skip_until_sync = False
            return True
        if mtype == b"H":
            self._flush()
            return True
        if mtype == b"X":
            return False
        if mtype == b"p":
            raise PgError(PROTOCOL_VIOLATION, "认证阶段之外收到口令消息",
                          severity="FATAL")
        if mtype == b"F":
            raise PgError("0A000", "不支持 FunctionCall（快速函数调用）",
                          severity="FATAL")
        if mtype in (b"d", b"c", b"f"):
            if self.copy_in is not None:
                return self._handle_copy_data(mtype, payload)
            raise PgError("0A000", "不支持 COPY 数据消息", severity="FATAL")
        raise PgError(PROTOCOL_VIOLATION,
                      f"未知的前端消息类型：{mtype!r}", severity="FATAL")

    # ------------------------------------------------------------ 简单查询

    def _simple_query(self, payload: bytes) -> None:
        raw = payload[:-1] if payload.endswith(b"\x00") else payload
        try:
            sql = raw.decode("utf-8")
        except UnicodeDecodeError:
            self._send_error(PgError(INVALID_TEXT_REPRESENTATION,
                                     "查询文本不是合法 UTF-8"))
            self._write(wire.ready_for_query(self._ready_status()))
            return
        statements = split_statements(sql)
        if self.mw.verbose and statements:
            log("INFO", f"[pgwire] Q {len(statements)} 条语句，首条 {first_keyword(statements[0])}")
        if not statements:
            self._write(wire.empty_query_response())
            self._write(wire.ready_for_query(self._ready_status()))
            return
        for statement in statements:
            try:
                if self.session is not None and _COPY_STDIN_RE.match(statement):
                    # 简单查询协议的 COPY FROM STDIN（psycopg copy 默认走这里）。
                    # CopyInResponse 之后立即交还循环：后续 d/c 报文由
                    # _dispatch 的 COPY 分支处理，末尾的 ReadyForQuery 不发。
                    self._begin_copy_in(statement, None, simple=True)
                    self._flush()
                    return
                result = self.session.execute(statement)
            except PgError as exc:
                self.session.record_error()
                self._send_error(exc)
                break
            except Exception:  # noqa: BLE001
                log("ERROR", f"[pgwire] SQL 异常 {self.addr}: {traceback.format_exc()}")
                self.session.record_error()
                self._send_error(PgError(INTERNAL_ERROR, "内部错误：服务端异常"))
                break
            self._write_result(result)
        self._write(wire.ready_for_query(self._ready_status()))

    def _ready_status(self) -> str:
        return self.session.tx_status if self.session is not None else "I"

    def _write_result(self, result) -> None:
        if result.notice:
            self._write(wire.notice_response(result.notice_code, result.notice))
        if result.columns is None:
            if result.tag:
                self._write(wire.command_complete(result.tag))
            else:
                self._write(wire.empty_query_response())
            return
        self._write(wire.row_description(result.columns))
        for row in result.rows:
            self._write(wire.data_row(self._encode_row(result.columns, row)))
        self._write(wire.command_complete(result.tag))

    def _encode_row(self, columns, row) -> list[bytes | None]:
        values: list[bytes | None] = []
        for index, column in enumerate(columns):
            value = row[index] if index < len(row) else None
            values.append(types.encode_value(value, column.oid, column.format))
        return values

    # ------------------------------------------------------------ 扩展查询

    def _handle_parse(self, payload: bytes) -> None:
        name, sql, oids = wire.parse_parse(payload)
        ordered = param_indexes(sql)
        count = max(len(oids), max(ordered) if ordered else 0)
        oids = list(oids) + [0] * (count - len(oids))
        if count and self.session is not None:
            # 客户端没给类型（OID 0）时按上下文猜：WHERE col = $1 / INSERT VALUES /
            # LIMIT / CAST 等；猜不出保持 0，Describe 时按文本（25）回报。
            inferred = infer_param_types(sql, self.session.conn, count)
            oids = [oid if oid > 0 else inferred[index]
                    for index, oid in enumerate(oids)]
        self.statements[name] = _Statement(name, sql, oids)
        if self.mw.verbose:
            log("INFO", f"[pgwire] Parse {name or '<unnamed>'}："
                        f"{first_keyword(sql)} 参数 {count}")
        self._write(wire.parse_complete())

    def _handle_bind(self, payload: bytes) -> None:
        data = wire.parse_bind(payload)
        statement = self.statements.get(data.statement)
        if statement is None:
            raise PgError("26000", f"预处理语句不存在：{data.statement!r}")
        if len(data.values) != statement.param_count:
            raise PgError(
                PROTOCOL_VIOLATION,
                f"Bind 提供了 {len(data.values)} 个参数，"
                f"但语句需要 {statement.param_count} 个")
        values = []
        for index, raw in enumerate(data.values):
            fmt = _format_at(data.param_formats, index)
            oid = statement.oids[index] if index < len(statement.oids) else 0
            try:
                values.append(types.decode_param(raw, oid, fmt))
            except (ValueError, UnicodeDecodeError) as exc:
                raise PgError(INVALID_TEXT_REPRESENTATION,
                              f"参数 ${index + 1} 无法解析：{exc}") from None
        if data.portal and data.portal in self.portals:
            raise PgError("42P03", f"门户已存在：{data.portal!r}")
        self.portals[data.portal] = _Portal(
            data.portal, statement, values, data.result_formats)
        if self.mw.verbose:
            log("INFO", f"[pgwire] Bind {data.portal or '<unnamed>'}："
                        f"{len(values)} 个参数")
        self._write(wire.bind_complete())

    def _handle_describe(self, payload: bytes) -> None:
        kind, name = wire.parse_describe(payload)
        if kind == b"S":
            statement = self.statements.get(name)
            if statement is None:
                raise PgError("26000", f"预处理语句不存在：{name!r}")
            oids = [oid if oid > 0 else types.TEXT for oid in statement.oids]
            self._write(wire.parameter_description(oids))
            if _COPY_STDIN_RE.match(statement.sql):
                # COPY FROM STDIN 没有结果集：回 NoData，让客户端继续 Bind/Execute
                # 进入 COPY IN 子协议（session.classify 会把 copy 判为不支持）
                self._write(wire.no_data())
                return
            columns = self.session.describe(statement.sql, statement.oids)
            if columns is None:
                self._write(wire.no_data())
            else:
                for column in columns:
                    column.format = 0
                self._write(wire.row_description(columns))
            return
        portal = self.portals.get(name)
        if portal is None:
            raise PgError("34000", f"门户不存在：{name!r}")
        if portal.columns is None:
            if _COPY_STDIN_RE.match(portal.statement.sql):
                self._write(wire.no_data())
                return
            portal.columns = self.session.describe(
                portal.statement.sql, portal.statement.oids)
        if portal.columns is None:
            self._write(wire.no_data())
            return
        formats = self._resolve_formats(portal.result_formats, len(portal.columns))
        portal.formats = formats
        described = [
            Column(name=column.name, oid=column.oid, size=column.size,
                   typmod=column.typmod, format=fmt)
            for column, fmt in zip(portal.columns, formats)
        ]
        self._write(wire.row_description(described))

    def _handle_execute(self, payload: bytes) -> None:
        name, max_rows = wire.parse_execute(payload)
        portal = self.portals.get(name)
        if portal is None:
            raise PgError("34000", f"门户不存在：{name!r}")
        if portal.result is None and not portal.done:
            copy_match = _COPY_STDIN_RE.match(portal.statement.sql)
            if copy_match is not None:
                if portal.values:
                    raise PgError("0A000",
                                  "COPY FROM STDIN 不支持参数（psycopg 文本 COPY 不带参数）")
                self._start_copy_in(portal, copy_match)
                return
            portal.result = self.session.execute(
                portal.statement.sql, portal.values, portal.statement.oids)
        result = portal.result
        if result is None:
            self._write(wire.command_complete("SELECT 0"))
            return
        if result.columns is None:
            if result.tag:
                self._write(wire.command_complete(result.tag))
            else:
                self._write(wire.empty_query_response())
            portal.done = True
            return
        columns = result.columns
        formats = portal.formats
        if portal.columns is not None:
            if len(portal.columns) != len(columns):
                raise PgError(PROTOCOL_VIOLATION,
                              "Describe 报告的列数与 Execute 实际返回的列数不一致")
            columns = portal.columns
            if formats is None:
                formats = [portal.formats[index] if portal.formats else 0
                           for index in range(len(columns))]
        if formats is None:
            formats = self._resolve_formats(portal.result_formats, len(columns))
        if len(formats) != len(columns):
            raise PgError(PROTOCOL_VIOLATION,
                          "结果格式码数量与返回列数不一致")
        total = len(result.rows)
        end = total if max_rows <= 0 else min(total, portal.position + max_rows)
        for row in result.rows[portal.position:end]:
            self._write(wire.data_row(self._encode_row_formats(columns, row, formats)))
        portal.position = end
        if max_rows > 0 and end < total:
            self._write(wire.portal_suspended())
            return
        self._write(wire.command_complete(result.tag))
        portal.done = True

    def _encode_row_formats(self, columns, row, formats) -> list[bytes | None]:
        values: list[bytes | None] = []
        for index, column in enumerate(columns):
            value = row[index] if index < len(row) else None
            fmt = formats[index] if index < len(formats) else 0
            values.append(types.encode_value(value, column.oid, fmt))
        return values

    def _resolve_formats(self, codes: list[int], count: int) -> list[int]:
        """Bind 的结果格式码：0 个=全文本，1 个=全用这个，N 个=逐列。"""
        if not codes:
            return [0] * count
        if len(codes) == 1:
            return [codes[0]] * count
        if len(codes) == count:
            return list(codes)
        raise PgError(PROTOCOL_VIOLATION,
                      f"结果格式码数量 {len(codes)} 与列数 {count} 不一致")

    # ------------------------------------------------------------ COPY IN

    def _start_copy_in(self, portal: _Portal, match: re.Match) -> None:
        """响应 ``COPY ... FROM STDIN``：回 CopyInResponse，切换到 COPY IN 模式。"""
        self._begin_copy_in(portal.statement.sql, match.group(1), simple=False)
        portal.done = True

    def _begin_copy_in(self, sql: str, columns_sql: str | None,
                       *, simple: bool) -> None:
        """解析 COPY 目标表/列，写 CopyInResponse，进入 COPY IN 子协议。"""
        name_match = re.match(
            r'(?is)^\s*COPY\s+'
            r'((?:"(?:""|[^"])+"|[A-Za-z_][A-Za-z0-9_]*)(?:\.\s*'
            r'(?:"(?:""|[^"])+"|[A-Za-z_][A-Za-z0-9_]*))?)',
            sql)
        if name_match is None:
            raise PgError(INTERNAL_ERROR, "COPY 语句解析失败")
        # 目标表名保留限定形式，只换成 SQLite 的点号实际表名
        table_sql = _sqlite_table_name(name_match.group(1))
        if columns_sql:
            columns = [
                part.strip().strip('"').replace('""', '"')
                for part in columns_sql.split(",") if part.strip()
            ]
        else:
            columns = [
                row[1]
                for row in self.session.conn.execute(
                    f"PRAGMA table_info({table_sql})").fetchall()
            ]
            if not columns:
                raise PgError("42P01", f"COPY 目标表不存在：{table_sql!r}")
        self.copy_in = _CopyInState(table_sql, columns, simple=simple)
        self._write(wire.copy_in_response(len(columns)))

    def _handle_copy_data(self, mtype: bytes, payload: bytes) -> bool:
        """COPY IN 子协议：d=数据块，c=CopyDone（灌库并回 CommandComplete），f=取消。

        行直接写入当前客户端事务（sqlite isolation_level=None，外层
        BEGIN/COMMIT 由会话/客户端管理），不在子协议里自行提交。
        """
        if mtype == b"d":
            self.copy_in.buffer.extend(payload)
            return True
        if mtype == b"f":
            message = payload[:-1].decode("utf-8", "replace") if payload else ""
            self.copy_in = None
            raise PgError("57014", f"COPY 被客户端取消：{message}")
        # b"c" — CopyDone
        state = self.copy_in
        self.copy_in = None
        rows = _parse_copy_text(bytes(state.buffer))
        columns = state.columns
        table = state.table_sql
        col_list = ", ".join(f'"{col.replace(chr(34), chr(34) * 2)}"'
                             for col in columns)
        placeholders = ", ".join("?" for _ in columns)
        insert_sql = (f"INSERT INTO {table} ({col_list}) "
                      f"VALUES ({placeholders})")
        for row in rows:
            if len(row) != len(columns):
                raise PgError("22P04",
                              f"COPY 行列数不符：期望 {len(columns)}，"
                              f"实际 {len(row)}")
        written = self.session.run_copy_in(insert_sql, rows)
        self._write(wire.command_complete(f"COPY {written}"))
        if state.simple:
            # 简单查询协议没有 Sync：CopyDone 之后由服务端收尾
            self._write(wire.ready_for_query(
                self.session.tx_status if self.session else "I"))
        return True

    def _handle_close(self, payload: bytes) -> None:
        kind, name = wire.parse_close(payload)
        if kind == b"S":
            self.statements.pop(name, None)
        else:
            self.portals.pop(name, None)
        self._write(wire.close_complete())


def _format_at(codes: list[int], index: int) -> int:
    """参数格式码：0 个=文本，1 个=全部，N 个=逐个。"""
    if not codes:
        return 0
    if len(codes) == 1:
        return codes[0]
    if index < len(codes):
        return codes[index]
    raise PgError(PROTOCOL_VIOLATION,
                  f"参数格式码数量 {len(codes)} 少于参数个数")
