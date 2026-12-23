"""Bounded, local JSONL snapshot catalogs for Doris three-part reads."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import stat
from pathlib import Path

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
