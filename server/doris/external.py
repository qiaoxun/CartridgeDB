"""Bounded, local JSONL snapshot catalogs for Doris three-part reads."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import threading
from pathlib import Path
from urllib.parse import unquote, urlsplit

_IDENTIFIER = re.compile(r"(?:[A-Za-z_][A-Za-z0-9_-]{0,255}|[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12})\Z")
_TYPES = {"BOOLEAN", "TINYINT", "SMALLINT", "INT", "INTEGER", "BIGINT", "FLOAT", "DOUBLE", "VARCHAR", "STRING", "DATE", "DATETIME", "JSON"}
_INTEGER_RANGES = {
    "TINYINT": (-128, 127),
    "SMALLINT": (-32768, 32767),
    "INT": (-2147483648, 2147483647),
    "INTEGER": (-2147483648, 2147483647),
    "BIGINT": (-9223372036854775808, 9223372036854775807),
}
MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024
MAX_SNAPSHOT_ROWS = 100_000


class ExternalCatalogError(Exception):
    """A snapshot manifest or input file was unsafe or invalid."""


class SnapshotCatalogImporter:
    """Validate and atomically replace allowlisted JSONL snapshots in SQLite."""

    def __init__(self, conn: sqlite3.Connection, import_root: str | Path,
                 *, max_bytes: int = MAX_SNAPSHOT_BYTES, max_rows: int = MAX_SNAPSHOT_ROWS) -> None:
        self.conn = conn
        self._require_safe_openat()
        try:
            self.root = Path(import_root).resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ExternalCatalogError("snapshot import root 不存在或不可读取") from exc
        if not self.root.is_dir():
            raise ExternalCatalogError("snapshot import root 必须是目录")
        self.max_bytes = max_bytes
        self.max_rows = max_rows
        self._init_catalog()

    @staticmethod
    def _require_safe_openat() -> None:
        if (not getattr(os, "O_DIRECTORY", 0) or not getattr(os, "O_NOFOLLOW", 0)
                or os.open not in getattr(os, "supports_dir_fd", ())):
            raise ExternalCatalogError("当前平台不支持安全文件访问")

    def _init_catalog(self) -> None:
        self.conn.execute("CREATE TABLE IF NOT EXISTS _doris_external_tables (catalog_name TEXT NOT NULL, database_name TEXT NOT NULL, schema_name TEXT NOT NULL, name TEXT NOT NULL, physical TEXT NOT NULL UNIQUE, columns_json TEXT NOT NULL, source TEXT NOT NULL, PRIMARY KEY(catalog_name, schema_name, name))")

    def import_manifest(self, manifest: str | Path) -> None:
        manifest_path = self._safe_path(manifest)
        try:
            document = json.loads(
                self._read_text(manifest_path, "manifest"),
                parse_constant=self._reject_non_finite_json)
        except UnicodeDecodeError as exc:
            raise ExternalCatalogError("manifest 必须是 UTF-8 JSON") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise ExternalCatalogError(f"manifest JSON 无效：{exc}") from None
        if not isinstance(document, dict) or document.get("version") != 1 or not isinstance(document.get("catalogs"), list):
            raise ExternalCatalogError("manifest 必须包含 version: 1 和 catalogs 数组")
        tables = []
        seen = set()
        for catalog in document["catalogs"]:
            if not isinstance(catalog, dict):
                raise ExternalCatalogError("catalog 必须是对象")
            catalog_name = self._identifier(catalog.get("name"), "catalog").casefold()
            database_name = self._identifier(catalog.get("database"), "database")
            schemas = catalog.get("schemas")
            if not isinstance(schemas, list):
                raise ExternalCatalogError("catalog.schemas 必须是数组")
            for schema in schemas:
                if not isinstance(schema, dict):
                    raise ExternalCatalogError("schema 必须是对象")
                schema_name = self._identifier(schema.get("name"), "schema").casefold()
                raw_tables = schema.get("tables")
                if not isinstance(raw_tables, list):
                    raise ExternalCatalogError("schema.tables 必须是数组")
                for table in raw_tables:
                    if not isinstance(table, dict):
                        raise ExternalCatalogError("table 必须是对象")
                    name = self._identifier(table.get("name"), "table").casefold()
                    key = (catalog_name.casefold(), schema_name.casefold(), name.casefold())
                    if key in seen:
                        raise ExternalCatalogError("manifest 外部表不能重复")
                    seen.add(key)
                    if table.get("format") != "jsonl":
                        raise ExternalCatalogError("当前仅支持 format: jsonl")
                    columns = self._columns(table.get("columns"))
                    source = self._safe_path(table.get("snapshot"))
                    rows = self._read_jsonl(source, columns)
                    tables.append((catalog_name, database_name, schema_name, name, columns, source, rows))
        self._replace(tables)

    def _replace(self, tables) -> None:
        stage_names = []
        wanted = {(catalog.casefold(), schema.casefold(), name.casefold())
                  for catalog, _database, schema, name, _columns, _source, _rows in tables}
        self.conn.execute("SAVEPOINT doris_external_import")
        try:
            for catalog, database, schema, name, columns, source, rows in tables:
                digest = hashlib.sha256(f"{catalog}\0{schema}\0{name}".encode()).hexdigest()
                stage = f"_doris_ext_stage_{digest}"
                physical = f"_doris_ext_{digest}"
                stage_names.append(stage)
                self.conn.execute(f"DROP TABLE IF EXISTS {self._quote(stage)}")
                definitions = ", ".join(f"{self._quote(column['name'])} {self._sqlite_type(column['type'])}" for column in columns)
                self.conn.execute(f"CREATE TABLE {self._quote(stage)} ({definitions})")
                self.conn.executemany(f"INSERT INTO {self._quote(stage)} VALUES ({', '.join('?' for _ in columns)})", rows)
                existing = self.conn.execute("SELECT physical FROM _doris_external_tables WHERE catalog_name=? COLLATE NOCASE AND schema_name=? COLLATE NOCASE AND name=? COLLATE NOCASE", (catalog, schema, name)).fetchone()
                if existing:
                    self.conn.execute(f"DROP TABLE {self._quote(str(existing[0]))}")
                self.conn.execute(f"ALTER TABLE {self._quote(stage)} RENAME TO {self._quote(physical)}")
                self.conn.execute("INSERT INTO _doris_external_tables(catalog_name,database_name,schema_name,name,physical,columns_json,source) VALUES(?,?,?,?,?,?,?) ON CONFLICT(catalog_name,schema_name,name) DO UPDATE SET database_name=excluded.database_name,physical=excluded.physical,columns_json=excluded.columns_json,source=excluded.source", (catalog, database, schema, name, physical, json.dumps(columns, separators=(",", ":")), source.name))
            for current in self.conn.execute("SELECT catalog_name,schema_name,name,physical FROM _doris_external_tables").fetchall():
                identity = (str(current[0]).casefold(), str(current[1]).casefold(), str(current[2]).casefold())
                if identity not in wanted:
                    self.conn.execute(f"DROP TABLE {self._quote(str(current[3]))}")
                    self.conn.execute("DELETE FROM _doris_external_tables WHERE catalog_name=? AND schema_name=? AND name=?", tuple(current[:3]))
            self.conn.execute("RELEASE SAVEPOINT doris_external_import")
        except OverflowError as exc:
            self.conn.execute("ROLLBACK TO SAVEPOINT doris_external_import")
            self.conn.execute("RELEASE SAVEPOINT doris_external_import")
            raise ExternalCatalogError("snapshot 数据无法绑定到 SQLite") from exc
        except Exception:
            self.conn.execute("ROLLBACK TO SAVEPOINT doris_external_import")
            self.conn.execute("RELEASE SAVEPOINT doris_external_import")
            raise

    def _safe_path(self, value: object) -> Path:
        if not isinstance(value, str) or not value or Path(value).is_absolute():
            raise ExternalCatalogError("路径必须是 import root 下的相对路径")
        candidate = self.root / value
        if any(part == ".." for part in Path(value).parts) or candidate.is_symlink():
            raise ExternalCatalogError("路径不能穿越 import root 或使用 symlink")
        try:
            resolved = candidate.resolve(strict=True)
            resolved.relative_to(self.root)
        except (OSError, ValueError) as exc:
            raise ExternalCatalogError("路径必须位于 import root 内") from exc
        if resolved.is_symlink() or not resolved.is_file():
            raise ExternalCatalogError("snapshot 必须是普通文件，不能是 symlink")
        return Path(value)

    def _read_text(self, relative: Path, label: str) -> str:
        directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        directory = os.open(self.root, directory_flags)
        descriptor = -1
        try:
            parts = relative.parts
            for part in parts[:-1]:
                next_directory = os.open(part, directory_flags, dir_fd=directory)
                os.close(directory)
                directory = next_directory
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(parts[-1], flags, dir_fd=directory)
            details = os.fstat(descriptor)
            if not stat.S_ISREG(details.st_mode):
                raise ExternalCatalogError(f"{label} 必须是普通文件，不能是 symlink")
            if details.st_size > self.max_bytes:
                raise ExternalCatalogError(f"{label} 超过字节上限")
            with os.fdopen(descriptor, "r", encoding="utf-8", newline="") as stream:
                descriptor = -1
                return stream.read()
        finally:
            os.close(directory)
            if descriptor >= 0:
                os.close(descriptor)

    def _read_jsonl(self, path: Path, columns: list[dict]) -> list[tuple]:
        rows = []
        try:
            text = self._read_text(path, "snapshot")
            for line_no, line in enumerate(text.splitlines(), 1):
                if len(rows) >= self.max_rows:
                    raise ExternalCatalogError("snapshot 超过行数上限")
                try:
                    item = json.loads(line, parse_constant=self._reject_non_finite_json)
                except json.JSONDecodeError as exc:
                    raise ExternalCatalogError(f"JSONL 第 {line_no} 行无效") from exc
                if not isinstance(item, dict) or set(item) != {column['name'] for column in columns}:
                    raise ExternalCatalogError(f"JSONL 第 {line_no} 行字段必须与 columns 完全匹配")
                rows.append(tuple(self._value(item[column['name']], column['type'], line_no) for column in columns))
        except UnicodeDecodeError as exc:
            raise ExternalCatalogError("snapshot 必须是 UTF-8 JSONL") from exc
        return rows

    @staticmethod
    def _reject_non_finite_json(value: str) -> None:
        raise ExternalCatalogError(f"JSON 不支持非有限数值：{value}")

    @staticmethod
    def _identifier(value: object, kind: str) -> str:
        if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
            raise ExternalCatalogError(f"{kind} 标识符无效")
        return value

    def _columns(self, value: object) -> list[dict]:
        if not isinstance(value, list) or not value:
            raise ExternalCatalogError("columns 必须是非空数组")
        result = []
        names = set()
        for column in value:
            if not isinstance(column, dict):
                raise ExternalCatalogError("column 必须是对象")
            name = self._identifier(column.get("name"), "column")
            type_name = str(column.get("type") or "").upper()
            root = type_name.split("(", 1)[0]
            if root not in _TYPES:
                raise ExternalCatalogError(f"column type 不支持：{type_name}")
            if name.casefold() in names:
                raise ExternalCatalogError("column 不能重复")
            names.add(name.casefold())
            result.append({"name": name, "type": type_name, "nullable": True, "default": None})
        return result

    @staticmethod
    def _sqlite_type(type_name: str) -> str:
        root = type_name.split("(", 1)[0]
        return "INTEGER" if root in {"BOOLEAN", "TINYINT", "SMALLINT", "INT", "INTEGER", "BIGINT"} else "REAL" if root in {"FLOAT", "DOUBLE"} else "TEXT"

    @staticmethod
    def _quote(value: str) -> str:
        return '"' + value.replace('"', '""') + '"'

    def _value(self, value: object, type_name: str, line: int):
        root = type_name.split("(", 1)[0]
        if value is None:
            return None
        if root in {"BOOLEAN", "TINYINT", "SMALLINT", "INT", "INTEGER", "BIGINT"}:
            if isinstance(value, bool) or not isinstance(value, int):
                raise ExternalCatalogError(f"JSONL 第 {line} 行类型不匹配：{type_name}")
            bounds = _INTEGER_RANGES.get(root)
            if bounds is not None and not bounds[0] <= value <= bounds[1]:
                raise ExternalCatalogError(f"JSONL 第 {line} 行整数超出范围：{type_name}")
        elif root in {"FLOAT", "DOUBLE"}:
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value)):
                raise ExternalCatalogError(f"JSONL 第 {line} 行类型不匹配或非有限数值：{type_name}")
        elif not isinstance(value, str):
            raise ExternalCatalogError(f"JSONL 第 {line} 行类型不匹配：{type_name}")
        return value


def iter_external_tables(conn: sqlite3.Connection):
    for row in conn.execute("SELECT catalog_name,database_name,schema_name,name,physical,columns_json,source FROM _doris_external_tables ORDER BY catalog_name,schema_name,name"):
        yield {"catalog": str(row[0]), "database": str(row[1]), "schema": str(row[2]), "name": str(row[3]), "physical": str(row[4]), "columns": json.loads(row[5]), "source": str(row[6])}


def external_table(conn: sqlite3.Connection, catalog: str, schema: str, name: str):
    row = conn.execute("SELECT database_name,name,physical,columns_json FROM _doris_external_tables WHERE catalog_name=? COLLATE NOCASE AND schema_name=? COLLATE NOCASE AND name=? COLLATE NOCASE", (catalog, schema, name)).fetchone()
    if row is None:
        return None
    return {"database": str(row[0]), "name": str(row[1]), "physical": str(row[2]), "columns": json.loads(row[3]), "key_columns": [], "key_model": "EXTERNAL", "create_sql": "LOCAL SNAPSHOT"}


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_REDACTED_VALUE = "***"
_SECRET_PROP_KEYS = frozenset({
    "password", "jdbc_password", "passwd", "pwd", "secret", "token", "access_key", "secret_key",
})


class ExternalCatalogSecrets:
    """Thread-safe credential store; never written to SQLite.

    When ``path`` is configured, secrets are persisted to a dedicated ``0600``
    JSON sidecar file (atomic temp-file replace) so live external catalogs
    survive restarts without ever storing passwords inside ``doris.db``.
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self._lock = threading.Lock()
        self._path: Path | None = Path(path) if path is not None else None
        self._passwords: dict[str, str] = {}
        if self._path is not None:
            self._load_locked()

    def _load_locked(self) -> None:
        assert self._path is not None
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(str(self._path), flags)
        except FileNotFoundError:
            return
        except OSError:
            return
        try:
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                raw = handle.read()
            payload = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(payload, dict):
            return
        for key, value in payload.items():
            if isinstance(key, str) and isinstance(value, str):
                self._passwords[key.casefold()] = value

    def _save_locked(self) -> None:
        if self._path is None:
            return
        if not self._passwords:
            try:
                self._path.unlink()
            except FileNotFoundError:
                pass
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        encoded = json.dumps(
            self._passwords, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        tmp_path = self._path.parent / (
            f".{self._path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(tmp_path), flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(str(tmp_path), str(self._path))
        except Exception:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            raise

    def set(self, catalog_name: str, password: str) -> None:
        with self._lock:
            self._passwords[catalog_name.casefold()] = password
            self._save_locked()

    def get(self, catalog_name: str) -> str | None:
        with self._lock:
            return self._passwords.get(catalog_name.casefold())

    def delete(self, catalog_name: str) -> None:
        with self._lock:
            if self._passwords.pop(catalog_name.casefold(), None) is not None:
                self._save_locked()

    def clear(self) -> None:
        with self._lock:
            self._passwords.clear()
            self._save_locked()


def normalize_allowed_pg_hosts(raw) -> frozenset[str]:
    """Normalize allowed_pg_hosts config; defaults to loopback-only."""
    if raw is None:
        return _LOOPBACK_HOSTS
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = [str(part).strip() for part in raw if str(part).strip()]
    else:
        raise ValueError("doris allowed_pg_hosts 必须是主机名列表")
    if not items:
        return _LOOPBACK_HOSTS
    return frozenset(item.strip("[]").casefold() for item in items)


def is_pg_host_allowed(host: str, allowed_hosts: frozenset[str]) -> bool:
    normalized = host.strip().strip("[]").casefold()
    return normalized in allowed_hosts


def parse_jdbc_pg_url(jdbc_url: str) -> tuple[str, int, str, str]:
    """Parse jdbc:postgresql://host[:port]/database into (host, port, db, clean_url)."""
    if not isinstance(jdbc_url, str) or not jdbc_url.startswith("jdbc:postgresql://"):
        raise ExternalCatalogError("jdbc_url 必须是 jdbc:postgresql://host[:port]/database 格式")
    raw_url = jdbc_url[len("jdbc:"):]
    parsed = urlsplit(raw_url)
    if parsed.scheme != "postgresql":
        raise ExternalCatalogError("仅支持 PostgreSQL JDBC URL")
    if parsed.username is not None or parsed.password is not None:
        raise ExternalCatalogError("jdbc_url 不能包含内嵌用户名或密码，请使用 user/password 属性")
    if parsed.query or parsed.fragment:
        raise ExternalCatalogError("jdbc_url 暂不支持查询参数或片段")
    host = parsed.hostname
    if not host:
        raise ExternalCatalogError("jdbc_url 缺少主机名")
    try:
        port = 5432 if parsed.port is None else int(parsed.port)
    except ValueError as exc:
        raise ExternalCatalogError("jdbc_url 端口无效") from exc
    if not 1 <= port <= 65535:
        raise ExternalCatalogError("jdbc_url 端口必须在 1 到 65535 之间")
    database = unquote(parsed.path.lstrip("/"))
    if not database or "/" in database or "\x00" in database:
        raise ExternalCatalogError("jdbc_url 缺少合法数据库名")
    display_host = f"[{host}]" if ":" in host else host
    clean_url = f"jdbc:postgresql://{display_host}:{port}/{database}"
    return host, port, database, clean_url


def is_secret_property(key: str) -> bool:
    lowered = key.casefold()
    return lowered in _SECRET_PROP_KEYS or any(
        token in lowered for token in ("password", "secret", "token")
    )


def redact_properties(properties: dict[str, str]) -> dict[str, str]:
    """Return a copy of properties with all secret values replaced by '***'."""
    return {
        key: (_REDACTED_VALUE if is_secret_property(key) else value)
        for key, value in properties.items()
    }


def _sql_literal(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def format_redacted_create_catalog(name: str, properties: dict[str, str]) -> str:
    """Format SHOW CREATE CATALOG DDL with every secret property redacted."""
    redacted = redact_properties(properties)
    lines = ",\n".join(
        f"  {_sql_literal(key)} = {_sql_literal(value)}"
        for key, value in sorted(redacted.items())
    )
    quoted_name = "`" + name.replace("`", "``") + "`"
    return f"CREATE CATALOG {quoted_name} PROPERTIES (\n{lines}\n)"


def list_snapshot_catalog_names(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT catalog_name FROM _doris_external_tables ORDER BY catalog_name"
    ).fetchall()
    return [str(row[0]) for row in rows]


def has_snapshot_catalog(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM _doris_external_tables WHERE catalog_name = ? COLLATE NOCASE LIMIT 1",
        (name,),
    ).fetchone()
    return row is not None


def get_live_catalog(conn: sqlite3.Connection, name: str) -> dict | None:
    row = conn.execute(
        "SELECT name, catalog_type, host, port, database_name, user_name, "
        "driver_class, properties_json, create_sql "
        "FROM _doris_catalog_external WHERE name = ? COLLATE NOCASE",
        (name,),
    ).fetchone()
    if row is None:
        return None
    return {
        "name": str(row[0]),
        "catalog_type": str(row[1]),
        "host": str(row[2]),
        "port": int(row[3]),
        "database": str(row[4]),
        "user": str(row[5]),
        "driver_class": str(row[6]) if row[6] is not None else None,
        "properties": json.loads(row[7]),
        "create_sql": str(row[8]),
    }


def list_live_catalogs(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT name, catalog_type, host, port, database_name, user_name, "
        "driver_class, properties_json, create_sql "
        "FROM _doris_catalog_external ORDER BY name"
    ).fetchall()
    return [
        {
            "name": str(row[0]),
            "catalog_type": str(row[1]),
            "host": str(row[2]),
            "port": int(row[3]),
            "database": str(row[4]),
            "user": str(row[5]),
            "driver_class": str(row[6]) if row[6] is not None else None,
            "properties": json.loads(row[7]),
            "create_sql": str(row[8]),
        }
        for row in rows
    ]


def save_live_catalog(
    conn: sqlite3.Connection,
    *,
    name: str,
    catalog_type: str,
    host: str,
    port: int,
    database: str,
    user: str,
    driver_class: str | None,
    redacted_properties: dict[str, str],
    create_sql: str,
) -> None:
    """Persist only non-secret/redacted catalog metadata."""
    safe_props = redact_properties(redacted_properties)
    conn.execute(
        "INSERT INTO _doris_catalog_external "
        "(name, catalog_type, host, port, database_name, user_name, driver_class, properties_json, create_sql) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(name) DO UPDATE SET "
        "catalog_type=excluded.catalog_type, host=excluded.host, port=excluded.port, "
        "database_name=excluded.database_name, user_name=excluded.user_name, "
        "driver_class=excluded.driver_class, properties_json=excluded.properties_json, "
        "create_sql=excluded.create_sql",
        (
            name, catalog_type, host, port, database, user, driver_class,
            json.dumps(safe_props, ensure_ascii=False, separators=(",", ":")),
            create_sql,
        ),
    )


def delete_live_catalog(conn: sqlite3.Connection, name: str) -> bool:
    cursor = conn.execute(
        "DELETE FROM _doris_catalog_external WHERE name = ? COLLATE NOCASE",
        (name,),
    )
    return cursor.rowcount > 0
