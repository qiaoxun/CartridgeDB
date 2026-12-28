"""Logical Doris databases and tables stored in one SQLite file."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TypedDict


class _RequiredColumnMetadata(TypedDict):
    name: str
    type: str
    nullable: bool
    default: str | None


class ColumnMetadata(_RequiredColumnMetadata, total=False):
    comment: str
    auto_increment: bool


class TableMetadata(TypedDict):
    name: str
    physical: str
    columns: list[ColumnMetadata]
    key_columns: list[str]
    key_model: str
    create_sql: str


class CatalogError(Exception):
    """A logical database or table catalog operation failed."""


class Catalog:
    """Map logical database/table names to private SQLite table names."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS _doris_catalog_databases ("
            "name TEXT PRIMARY KEY)")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS _doris_catalog_tables ("
            "database_name TEXT NOT NULL, name TEXT NOT NULL, physical TEXT NOT NULL UNIQUE, "
            "columns_json TEXT NOT NULL, key_columns_json TEXT NOT NULL, create_sql TEXT NOT NULL, "
            "key_model TEXT NOT NULL DEFAULT 'DUPLICATE', "
            "PRIMARY KEY(database_name, name))")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS _doris_catalog_autoincrement ("
            "physical TEXT PRIMARY KEY, high_watermark INTEGER NOT NULL DEFAULT 0)")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS _doris_external_tables ("
            "catalog_name TEXT NOT NULL, database_name TEXT NOT NULL, schema_name TEXT NOT NULL, "
            "name TEXT NOT NULL, physical TEXT NOT NULL UNIQUE, columns_json TEXT NOT NULL, "
            "source TEXT NOT NULL, PRIMARY KEY(catalog_name, schema_name, name))")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS _doris_catalog_external ("
            "name TEXT PRIMARY KEY, catalog_type TEXT NOT NULL, host TEXT NOT NULL, "
            "port INTEGER NOT NULL, database_name TEXT NOT NULL, user_name TEXT NOT NULL, "
            "driver_class TEXT, properties_json TEXT NOT NULL, create_sql TEXT NOT NULL)")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS _doris_catalog_constraints ("
            "database_name TEXT NOT NULL, table_name TEXT NOT NULL, name TEXT NOT NULL, "
            "constraint_type TEXT NOT NULL, columns_json TEXT NOT NULL, index_name TEXT, "
            "PRIMARY KEY(database_name, table_name, name))")
        if not self._has_key_model_column():
            try:
                self.conn.execute(
                    "ALTER TABLE _doris_catalog_tables "
                    "ADD COLUMN key_model TEXT NOT NULL DEFAULT 'DUPLICATE'")
            except sqlite3.OperationalError:
                if not self._has_key_model_column():
                    raise

    def _has_key_model_column(self) -> bool:
        columns = self.conn.execute(
            "PRAGMA table_info(_doris_catalog_tables)").fetchall()
        return any(str(column[1]) == "key_model" for column in columns)

    def has_database(self, name: str) -> bool:
        return self._database_exists(name)

    def iter_databases(self, limit: int | None = None) -> Iterator[str]:
        statement = "SELECT name FROM _doris_catalog_databases ORDER BY name"
        cursor = (self.conn.execute(statement) if limit is None else
                  self.conn.execute(statement + " LIMIT ?", (max(0, limit),)))
        for row in cursor:
            yield str(row[0])

    def list_databases(self, limit: int | None = None) -> list[str]:
        return list(self.iter_databases(limit))

    def create_database(self, name: str, *, if_not_exists: bool = False) -> bool:
        try:
            self.conn.execute(
                "INSERT INTO _doris_catalog_databases(name) VALUES (?)", (name,))
            return True
        except sqlite3.IntegrityError as exc:
            if self._database_exists(name):
                if if_not_exists:
                    return False
                raise CatalogError(f"数据库已存在：{name}") from exc
            raise CatalogError(f"创建数据库失败：{exc}") from None

    def drop_database(self, name: str, *, if_exists: bool = False,
                      drop_physical: Callable[[str], None] | None = None) -> list[str]:
        with self._savepoint("doris_drop_database"):
            if not self._database_exists(name):
                if if_exists:
                    return []
                raise CatalogError(f"数据库不存在：{name}")
            physical = []
            cursor = self.conn.execute(
                "SELECT physical FROM _doris_catalog_tables WHERE database_name = ? "
                "ORDER BY name", (name,))
            for row in cursor:
                table_name = str(row[0])
                if drop_physical is None:
                    physical.append(table_name)
                else:
                    drop_physical(table_name)
            self.conn.execute(
                "DELETE FROM _doris_catalog_autoincrement WHERE physical IN "
                "(SELECT physical FROM _doris_catalog_tables WHERE database_name = ?)",
                (name,))
            self.conn.execute(
                "DELETE FROM _doris_catalog_constraints WHERE database_name = ?",
                (name,))
            self.conn.execute(
                "DELETE FROM _doris_catalog_tables WHERE database_name = ?", (name,))
            self.conn.execute(
                "DELETE FROM _doris_catalog_databases WHERE name = ?", (name,))
            return physical

    def register_table(self, database: str, name: str,
                       columns: list[ColumnMetadata], key_columns: list[str],
                       create_sql: str, *, key_model: str = "DUPLICATE",
                       if_not_exists: bool = False) -> str | None:
        self._validate_key_model(key_model)
        physical = self._physical_name(database, name)
        try:
            with self._savepoint("doris_register_table"):
                if not self._database_exists(database):
                    raise CatalogError(f"数据库不存在：{database}")
                self.conn.execute(
                    "INSERT INTO _doris_catalog_tables"
                    "(database_name, name, physical, columns_json, key_columns_json, create_sql, "
                    "key_model) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (database, name, physical,
                     json.dumps(columns, ensure_ascii=False, separators=(",", ":")),
                     json.dumps(key_columns, ensure_ascii=False, separators=(",", ":")),
                     create_sql, key_model))
        except sqlite3.IntegrityError as exc:
            if not self._database_exists(database):
                raise CatalogError(f"数据库不存在：{database}") from exc
            if self.table(database, name) is not None:
                if if_not_exists:
                    return None
                raise CatalogError(f"表已存在：{database}.{name}") from exc
            raise CatalogError(f"创建表元数据失败：{exc}") from None
        return physical

    def table(self, database: str, name: str) -> TableMetadata | None:
        row = self.conn.execute(
            "SELECT name, physical, columns_json, key_columns_json, create_sql, key_model "
            "FROM _doris_catalog_tables WHERE database_name = ? AND name = ?",
            (database, name)).fetchone()
        return self._decode_table(row) if row is not None else None

    def physical_table(self, database: str, physical: str) -> TableMetadata | None:
        """按物理表名反查（D-b5 A）：仅供改写链内部（重入时列类型推断）
        使用——DDL 与元数据遍历共用的 table() 入口不做反查，用户语句里
        的 `_doris_t_` 标识符一律走正常不存在路径。"""
        row = self.conn.execute(
            "SELECT name, physical, columns_json, key_columns_json, create_sql, key_model "
            "FROM _doris_catalog_tables WHERE database_name = ? AND physical = ?",
            (database, physical)).fetchone()
        return self._decode_table(row) if row is not None else None

    def constraints(self, database: str, table: str) -> list[dict[str, object]]:
        return list(self.iter_constraints(database, table))

    def iter_constraints(self, database: str, table: str) -> Iterator[dict[str, object]]:
        cursor = self.conn.execute(
            "SELECT name, constraint_type, columns_json, index_name "
            "FROM _doris_catalog_constraints WHERE database_name = ? "
            "AND table_name = ? ORDER BY name", (database, table))
        for row in cursor:
            try:
                columns = json.loads(row[2])
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise CatalogError(f"约束目录元数据损坏：{exc}") from None
            if (not isinstance(columns, list)
                    or not all(isinstance(column, str) for column in columns)
                    or row[1] != "UNIQUE"
                    or (row[3] is not None and not isinstance(row[3], str))):
                raise CatalogError("约束目录元数据损坏：约束定义错误")
            yield {
                "name": str(row[0]),
                "constraint_type": str(row[1]),
                "columns": columns,
                "index_name": row[3],
            }

    def add_constraint(self, database: str, table: str, name: str,
                       constraint_type: str, columns: list[str],
                       index_name: str | None) -> bool:
        if constraint_type != "UNIQUE":
            raise CatalogError("不支持的约束类型")
        if not columns or any(not isinstance(column, str) or not column for column in columns):
            raise CatalogError("约束列不能为空")
        if len({column.casefold() for column in columns}) != len(columns):
            raise CatalogError("约束列不能重复")
        with self._savepoint("doris_add_constraint"):
            existing = self.constraints(database, table)
            match = next((item for item in existing
                          if str(item["name"]).casefold() == name.casefold()), None)
            if match is not None:
                same_definition = (
                    match["constraint_type"] == constraint_type
                    and [str(column).casefold() for column in match["columns"]]
                    == [column.casefold() for column in columns])
                if same_definition:
                    return False
                raise CatalogError(f"约束名称已存在：{name}")
            if self.table(database, table) is None:
                raise CatalogError(f"表不存在：{database}.{table}")
            self.conn.execute(
                "INSERT INTO _doris_catalog_constraints "
                "(database_name, table_name, name, constraint_type, columns_json, index_name) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (database, table, name, constraint_type,
                 json.dumps(columns, ensure_ascii=False, separators=(",", ":")),
                 index_name))
        return True

    def rename_constraint_column(self, database: str, table: str,
                                 old_name: str, new_name: str) -> None:
        for constraint in self.constraints(database, table):
            columns = [new_name if str(column).casefold() == old_name.casefold()
                       else str(column) for column in constraint["columns"]]
            if columns != constraint["columns"]:
                self.conn.execute(
                    "UPDATE _doris_catalog_constraints SET columns_json = ? "
                    "WHERE database_name = ? AND table_name = ? AND name = ?",
                    (json.dumps(columns, ensure_ascii=False, separators=(",", ":")),
                     database, table, constraint["name"]))

    def create_auto_increment(self, physical: str) -> None:
        self.conn.execute(
            "INSERT INTO _doris_catalog_autoincrement(physical, high_watermark) "
            "VALUES (?, 0)", (physical,))

    def auto_increment_high_watermark(self, physical: str) -> int:
        row = self.conn.execute(
            "SELECT high_watermark FROM _doris_catalog_autoincrement "
            "WHERE physical = ?", (physical,)).fetchone()
        if row is None:
            raise CatalogError("AUTO_INCREMENT 序列元数据不存在")
        return int(row[0])

    def set_auto_increment_high_watermark(self, physical: str, value: int) -> None:
        cursor = self.conn.execute(
            "UPDATE _doris_catalog_autoincrement SET high_watermark = ? "
            "WHERE physical = ?", (value, physical))
        if cursor.rowcount != 1:
            raise CatalogError("AUTO_INCREMENT 序列元数据不存在")

    def iter_tables(self, database: str,
                    limit: int | None = None) -> Iterator[TableMetadata]:
        statement = (
            "SELECT name, physical, columns_json, key_columns_json, create_sql, key_model "
            "FROM _doris_catalog_tables WHERE database_name = ? ORDER BY name")
        cursor = (self.conn.execute(statement, (database,)) if limit is None else
                  self.conn.execute(statement + " LIMIT ?", (database, max(0, limit))))
        for row in cursor:
            yield self._decode_table(row)

    def tables(self, database: str,
               limit: int | None = None) -> list[TableMetadata]:
        return list(self.iter_tables(database, limit))

    def iter_table_names(self, database: str) -> Iterator[str]:
        cursor = self.conn.execute(
            "SELECT name FROM _doris_catalog_tables "
            "WHERE database_name = ? ORDER BY name", (database,))
        for row in cursor:
            yield str(row[0])

    def table_names(self, database: str,
                    limit: int | None = None) -> list[str]:
        if limit is None:
            return list(self.iter_table_names(database))
        cursor = self.conn.execute(
            "SELECT name FROM _doris_catalog_tables "
            "WHERE database_name = ? ORDER BY name LIMIT ?",
            (database, max(0, limit)))
        return [str(row[0]) for row in cursor]

    def table_summaries(self, database: str,
                        limit: int | None = None) -> list[tuple[str, int]]:
        statement = (
            "SELECT name, columns_json FROM _doris_catalog_tables "
            "WHERE database_name = ? ORDER BY name")
        cursor = (self.conn.execute(statement, (database,)) if limit is None else
                  self.conn.execute(statement + " LIMIT ?", (database, max(0, limit))))
        return [(str(row[0]), len(json.loads(row[1]))) for row in cursor]

    def update_table(self, database: str, name: str,
                     columns: list[ColumnMetadata], key_columns: list[str],
                     create_sql: str, *, key_model: str | None = None) -> None:
        if key_model is not None:
            self._validate_key_model(key_model)
        with self._savepoint("doris_update_table"):
            statement = (
                "UPDATE _doris_catalog_tables SET columns_json = ?, key_columns_json = ?, "
                "create_sql = ?")
            parameters: tuple[object, ...] = (
                json.dumps(columns, ensure_ascii=False, separators=(",", ":")),
                json.dumps(key_columns, ensure_ascii=False, separators=(",", ":")),
                create_sql)
            if key_model is not None:
                statement += ", key_model = ?"
                parameters += (key_model,)
            cursor = self.conn.execute(
                statement + " WHERE database_name = ? AND name = ?",
                parameters + (database, name))
            if cursor.rowcount != 1:
                raise CatalogError(f"表不存在：{database}.{name}")

    def rename_table(self, database: str, old_name: str, new_name: str,
                     create_sql: str, *,
                     rename_physical: Callable[[str, str], None]) -> None:
        with self._savepoint("doris_rename_table"):
            table = self.table(database, old_name)
            if table is None:
                raise CatalogError(f"表不存在：{database}.{old_name}")
            if self.table(database, new_name) is not None:
                raise CatalogError(f"表已存在：{database}.{new_name}")
            new_physical = self._physical_name(database, new_name)
            rename_physical(table["physical"], new_physical)
            cursor = self.conn.execute(
                "UPDATE _doris_catalog_tables SET name = ?, physical = ?, create_sql = ? "
                "WHERE database_name = ? AND name = ?",
                (new_name, new_physical, create_sql, database, old_name))
            if cursor.rowcount != 1:
                raise CatalogError(f"表不存在：{database}.{old_name}")
            self.conn.execute(
                "UPDATE _doris_catalog_constraints SET table_name = ? "
                "WHERE database_name = ? AND table_name = ?",
                (new_name, database, old_name))
            self.conn.execute(
                "UPDATE _doris_catalog_autoincrement SET physical = ? WHERE physical = ?",
                (new_physical, table["physical"]))

    def replace_table(self, database: str, target_name: str, source_name: str,
                      create_sql: str, *,
                      replace_physical: Callable[[str, str, str], None]) -> None:
        """Atomically move a source table into a target's logical identity."""
        with self._savepoint("doris_replace_table"):
            target = self.table(database, target_name)
            if target is None:
                raise CatalogError(f"表不存在：{database}.{target_name}")
            source = self.table(database, source_name)
            if source is None:
                raise CatalogError(f"表不存在：{database}.{source_name}")
            if target_name.casefold() == source_name.casefold():
                raise CatalogError("source 与 target 必须是不同表")

            target_physical = self._physical_name(database, target_name)
            replace_physical(target["physical"], source["physical"], target_physical)
            columns_json = json.dumps(
                source["columns"], ensure_ascii=False, separators=(",", ":"))
            key_columns_json = json.dumps(
                source["key_columns"], ensure_ascii=False, separators=(",", ":"))
            cursor = self.conn.execute(
                "UPDATE _doris_catalog_tables SET physical = ?, columns_json = ?, "
                "key_columns_json = ?, create_sql = ?, key_model = ? "
                "WHERE database_name = ? AND name = ?",
                (target_physical, columns_json, key_columns_json, create_sql,
                 source["key_model"], database, target_name))
            if cursor.rowcount != 1:
                raise CatalogError(f"表不存在：{database}.{target_name}")
            self.conn.execute(
                "DELETE FROM _doris_catalog_constraints "
                "WHERE database_name = ? AND table_name = ?",
                (database, target_name))
            self.conn.execute(
                "UPDATE _doris_catalog_constraints SET table_name = ? "
                "WHERE database_name = ? AND table_name = ?",
                (target_name, database, source_name))
            self.conn.execute(
                "DELETE FROM _doris_catalog_autoincrement WHERE physical = ?",
                (target["physical"],))
            self.conn.execute(
                "UPDATE _doris_catalog_autoincrement SET physical = ? WHERE physical = ?",
                (target_physical, source["physical"]))
            self.conn.execute(
                "DELETE FROM _doris_catalog_tables WHERE database_name = ? AND name = ?",
                (database, source_name))

    def swap_tables(self, database: str, target_name: str, source_name: str,
                    target_create_sql: str, source_create_sql: str, *,
                    swap_physical: Callable[[str, str, str, str], None]) -> None:
        """Atomically swap two tables' physical data and metadata within a database."""
        with self._savepoint("doris_swap_tables"):
            target = self.table(database, target_name)
            if target is None:
                raise CatalogError(f"表不存在：{database}.{target_name}")
            source = self.table(database, source_name)
            if source is None:
                raise CatalogError(f"表不存在：{database}.{source_name}")
            if target_name.casefold() == source_name.casefold():
                raise CatalogError("source 与 target 必须是不同表")

            target_physical = self._physical_name(database, target_name)
            source_physical = self._physical_name(database, source_name)
            swap_physical(
                target["physical"], source["physical"],
                target_physical, source_physical)

            temp_physical = "_doris_swap_meta_" + uuid.uuid4().hex
            target_columns_json = json.dumps(
                source["columns"], ensure_ascii=False, separators=(",", ":"))
            target_key_columns_json = json.dumps(
                source["key_columns"], ensure_ascii=False, separators=(",", ":"))
            source_columns_json = json.dumps(
                target["columns"], ensure_ascii=False, separators=(",", ":"))
            source_key_columns_json = json.dumps(
                target["key_columns"], ensure_ascii=False, separators=(",", ":"))

            self.conn.execute(
                "UPDATE _doris_catalog_tables SET physical = ? "
                "WHERE database_name = ? AND name = ?",
                (temp_physical, database, target_name))
            cursor = self.conn.execute(
                "UPDATE _doris_catalog_tables SET physical = ?, columns_json = ?, "
                "key_columns_json = ?, create_sql = ?, key_model = ? "
                "WHERE database_name = ? AND name = ?",
                (source_physical, source_columns_json, source_key_columns_json,
                 source_create_sql, target["key_model"], database, source_name))
            if cursor.rowcount != 1:
                raise CatalogError(f"表不存在：{database}.{source_name}")
            cursor = self.conn.execute(
                "UPDATE _doris_catalog_tables SET physical = ?, columns_json = ?, "
                "key_columns_json = ?, create_sql = ?, key_model = ? "
                "WHERE database_name = ? AND name = ?",
                (target_physical, target_columns_json, target_key_columns_json,
                 target_create_sql, source["key_model"], database, target_name))
            if cursor.rowcount != 1:
                raise CatalogError(f"表不存在：{database}.{target_name}")

            temp_constraint_table = "__swap_" + uuid.uuid4().hex
            self.conn.execute(
                "UPDATE _doris_catalog_constraints SET table_name = ? "
                "WHERE database_name = ? AND table_name = ?",
                (temp_constraint_table, database, target_name))
            self.conn.execute(
                "UPDATE _doris_catalog_constraints SET table_name = ? "
                "WHERE database_name = ? AND table_name = ?",
                (target_name, database, source_name))
            self.conn.execute(
                "UPDATE _doris_catalog_constraints SET table_name = ? "
                "WHERE database_name = ? AND table_name = ?",
                (source_name, database, temp_constraint_table))

            target_auto = self.conn.execute(
                "SELECT high_watermark FROM _doris_catalog_autoincrement "
                "WHERE physical = ?", (target["physical"],)).fetchone()
            source_auto = self.conn.execute(
                "SELECT high_watermark FROM _doris_catalog_autoincrement "
                "WHERE physical = ?", (source["physical"],)).fetchone()
            self.conn.execute(
                "DELETE FROM _doris_catalog_autoincrement "
                "WHERE physical IN (?, ?)",
                (target["physical"], source["physical"]))
            if source_auto is not None:
                self.conn.execute(
                    "INSERT INTO _doris_catalog_autoincrement(physical, high_watermark) "
                    "VALUES (?, ?)", (target_physical, int(source_auto[0])))
            if target_auto is not None:
                self.conn.execute(
                    "INSERT INTO _doris_catalog_autoincrement(physical, high_watermark) "
                    "VALUES (?, ?)", (source_physical, int(target_auto[0])))

    def drop_table(self, database: str, name: str, *,
                   if_exists: bool = False) -> str | None:
        with self._savepoint("doris_drop_table"):
            table = self.table(database, name)
            if table is None:
                if if_exists:
                    return None
                raise CatalogError(f"表不存在：{database}.{name}")
            self.conn.execute(
                "DELETE FROM _doris_catalog_constraints "
                "WHERE database_name = ? AND table_name = ?", (database, name))
            self.conn.execute(
                "DELETE FROM _doris_catalog_tables WHERE database_name = ? AND name = ?",
                (database, name))
            self.conn.execute(
                "DELETE FROM _doris_catalog_autoincrement WHERE physical = ?",
                (table["physical"],))
            return table["physical"]

    def _database_exists(self, name: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM _doris_catalog_databases WHERE name = ?", (name,)
        ).fetchone() is not None

    @staticmethod
    def _validate_key_model(key_model: str) -> None:
        if key_model not in {"DUPLICATE", "UNIQUE"}:
            raise CatalogError("键模型错误")

    @staticmethod
    def _decode_table(row: tuple) -> TableMetadata:
        try:
            columns = json.loads(row[2])
            key_columns = json.loads(row[3])
            if not isinstance(columns, list) or not all(
                    isinstance(column, dict)
                    and isinstance(column.get("name"), str)
                    and isinstance(column.get("type"), str)
                    and isinstance(column.get("nullable"), bool)
                    and (column.get("default") is None
                         or isinstance(column.get("default"), str))
                    and ("comment" not in column
                         or isinstance(column["comment"], str))
                    and ("auto_increment" not in column
                         or isinstance(column["auto_increment"], bool))
                    for column in columns):
                raise ValueError("列元数据格式错误")
            if not isinstance(key_columns, list) or not all(
                    isinstance(name, str) for name in key_columns):
                raise ValueError("键列元数据格式错误")
            key_model = str(row[5])
            if key_model not in {"DUPLICATE", "UNIQUE"}:
                raise CatalogError("表目录元数据损坏：键模型错误")
            return {
                "name": str(row[0]),
                "physical": str(row[1]),
                "columns": columns,
                "key_columns": key_columns,
                "key_model": key_model,
                "create_sql": str(row[4]),
            }
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise CatalogError(f"表目录元数据损坏：{exc}") from None

    @contextmanager
    def _savepoint(self, name: str) -> Iterator[None]:
        self.conn.execute(f"SAVEPOINT {name}")
        try:
            yield
        except BaseException:
            self.conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
            self.conn.execute(f"RELEASE SAVEPOINT {name}")
            raise
        else:
            self.conn.execute(f"RELEASE SAVEPOINT {name}")

    @staticmethod
    def _physical_name(database: str, name: str) -> str:
        raw = f"{database}\0{name}".encode()
        return "_doris_t_" + hashlib.sha256(raw).hexdigest()
