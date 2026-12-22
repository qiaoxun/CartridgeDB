"""Per-client Doris session state and execution entry point."""
from __future__ import annotations

import json
import re
import sqlite3
import time
from decimal import Decimal, InvalidOperation, localcontext

from .catalog import Catalog, ColumnMetadata, TableMetadata
from .sql import DorisError, Result, _value_size, execute

INFORMATION_SCHEMA = "information_schema"
MAX_SQLITE_VALUE_BYTES = 8 * 1024 * 1024
MAX_INFORMATION_SCHEMA_ROWS = 100_000
MAX_INFORMATION_SCHEMA_BYTES = 64 * 1024 * 1024


def _system_column(name: str, type_name: str) -> ColumnMetadata:
    return {"name": name, "type": type_name, "nullable": True, "default": None}


_SYSTEM_TABLES: dict[str, TableMetadata] = {
    "tables": {
        "name": "TABLES",
        "physical": "_doris_info_tables",
        "columns": [
            _system_column("TABLE_SCHEMA", "VARCHAR(128)"),
            _system_column("TABLE_NAME", "VARCHAR(128)"),
            _system_column("TABLE_TYPE", "VARCHAR(32)"),
            _system_column("ENGINE", "VARCHAR(32)"),
            _system_column("TABLE_ROWS", "BIGINT"),
        ],
        "key_columns": [],
        "create_sql": "",
    },
    "columns": {
        "name": "COLUMNS",
        "physical": "_doris_info_columns",
        "columns": [
            _system_column("TABLE_SCHEMA", "VARCHAR(128)"),
            _system_column("TABLE_NAME", "VARCHAR(128)"),
            _system_column("COLUMN_NAME", "VARCHAR(128)"),
            _system_column("ORDINAL_POSITION", "INT"),
            _system_column("COLUMN_DEFAULT", "VARCHAR(1024)"),
            _system_column("IS_NULLABLE", "VARCHAR(3)"),
            _system_column("DATA_TYPE", "VARCHAR(32)"),
            _system_column("COLUMN_TYPE", "VARCHAR(256)"),
            _system_column("COLUMN_COMMENT", "VARCHAR(1024)"),
            _system_column("EXTRA", "VARCHAR(256)"),
        ],
        "key_columns": [],
        "create_sql": "",
    },
}


class DorisSession:
    """One MySQL-protocol connection backed by a SQLite connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_SQLITE_VALUE_BYTES)
        self.catalog = Catalog(conn)
        self.database: str | None = None
        self.autocommit = True
        self.last_insert_id = 0
        conn.create_function("DATABASE", 0, lambda: self.database)
        conn.create_function("LAST_INSERT_ID", 0, lambda: self.last_insert_id)
        conn.create_function("VERSION", 0, lambda: "DorisCompat v1 (SQLiteAnything)")
        conn.create_function("ARRAY_CONTAINS", 2, _array_contains)
        conn.create_function("ARRAY_LENGTH", 1, _array_length)
        conn.create_function("SIZE", 1, _size)
        conn.create_function("JSON_EXTRACT", 2, _json_extract)
        conn.create_function("GET_JSON_INT", 2, _get_json_int)
        conn.create_function("GET_JSON_STRING", 2, _get_json_string)
        conn.create_aggregate("DORIS_DECIMAL_SUM", 1, _DecimalSum)
        conn.create_aggregate("DORIS_DECIMAL_AVG", 1, _DecimalAverage)
        conn.create_collation("DORIS_DECIMAL", _decimal_compare)
        conn.execute(
            "CREATE TEMP TABLE IF NOT EXISTS _doris_info_tables ("
            "TABLE_SCHEMA TEXT, TABLE_NAME TEXT, TABLE_TYPE TEXT, ENGINE TEXT, TABLE_ROWS INTEGER)")
        conn.execute(
            "CREATE TEMP TABLE IF NOT EXISTS _doris_info_columns ("
            "TABLE_SCHEMA TEXT, TABLE_NAME TEXT, COLUMN_NAME TEXT, ORDINAL_POSITION INTEGER, "
            "COLUMN_DEFAULT TEXT, IS_NULLABLE TEXT, DATA_TYPE TEXT, COLUMN_TYPE TEXT, "
            "COLUMN_COMMENT TEXT, EXTRA TEXT)")

    def list_databases(self, limit: int | None = None) -> list[str]:
        if limit is not None:
            limit = max(0, limit)
            if limit == 0:
                return []
            return [INFORMATION_SCHEMA, *self.catalog.list_databases(limit - 1)]
        return [INFORMATION_SCHEMA, *self.catalog.list_databases()]

    def iter_databases(self):
        yield INFORMATION_SCHEMA
        yield from self.catalog.iter_databases()

    def list_tables(self, database: str,
                    limit: int | None = None) -> list[TableMetadata]:
        if database.casefold() == INFORMATION_SCHEMA:
            tables = list(_SYSTEM_TABLES.values())
            return tables if limit is None else tables[:max(0, limit)]
        return self.catalog.tables(database, limit)

    def list_table_names(self, database: str,
                         limit: int | None = None) -> list[str]:
        if database.casefold() == INFORMATION_SCHEMA:
            names = [table["name"] for table in _SYSTEM_TABLES.values()]
            return names if limit is None else names[:max(0, limit)]
        return self.catalog.table_names(database, limit)

    def iter_table_names(self, database: str):
        if database.casefold() == INFORMATION_SCHEMA:
            yield from (table["name"] for table in _SYSTEM_TABLES.values())
            return
        yield from self.catalog.iter_table_names(database)

    def table_summaries(self, database: str,
                        limit: int | None = None) -> list[tuple[str, int]]:
        if database.casefold() == INFORMATION_SCHEMA:
            summaries = [(table["name"], len(table["columns"]))
                         for table in _SYSTEM_TABLES.values()]
            return summaries if limit is None else summaries[:max(0, limit)]
        return self.catalog.table_summaries(database, limit)

    def table_record(self, database: str, name: str) -> TableMetadata | None:
        if database.casefold() == INFORMATION_SCHEMA:
            return _SYSTEM_TABLES.get(name.casefold())
        return self.catalog.table(database, name)

    def use_database(self, name: str) -> None:
        if name.casefold() == INFORMATION_SCHEMA:
            self.database = INFORMATION_SCHEMA
        elif not self.catalog.has_database(name):
            raise DorisError(f"未知数据库：{name}", code=1049, sqlstate="42000")
        else:
            self.database = name

    def refresh_information_schema(self) -> None:
        self.conn.execute("DELETE FROM temp._doris_info_tables")
        self.conn.execute("DELETE FROM temp._doris_info_columns")
        table_rows = []
        column_rows = []
        column_batch_bytes = 0
        total_rows = 0
        total_bytes = 0
        for database in self.catalog.iter_databases():
            for table in self.catalog.iter_tables(database):
                table_row = (database, table["name"], "BASE TABLE", "OLAP", None)
                table_rows.append(table_row)
                total_rows += 1
                total_bytes += sum(_value_size(value) for value in table_row)
                if total_rows > MAX_INFORMATION_SCHEMA_ROWS \
                        or total_bytes > MAX_INFORMATION_SCHEMA_BYTES:
                    raise DorisError("information_schema 超过 DorisCompat v1 元数据上限",
                                     code=1235, sqlstate="42000")
                if len(table_rows) >= 128:
                    self.conn.executemany(
                        "INSERT INTO temp._doris_info_tables VALUES (?, ?, ?, ?, ?)",
                        table_rows)
                    table_rows.clear()
                for ordinal, column in enumerate(table["columns"], 1):
                    type_name = column["type"]
                    data_type = re.split(r"[<(]", type_name, maxsplit=1)[0].strip()
                    column_row = (
                        database, table["name"], column["name"], ordinal,
                        column["default"], "YES" if column["nullable"] else "NO",
                        data_type, type_name, column.get("comment", ""),
                        "auto_increment" if column.get("auto_increment") else "")
                    column_rows.append(column_row)
                    column_bytes = sum(_value_size(value) for value in column_row)
                    column_batch_bytes += column_bytes
                    total_rows += 1
                    total_bytes += column_bytes
                    if total_rows > MAX_INFORMATION_SCHEMA_ROWS \
                            or total_bytes > MAX_INFORMATION_SCHEMA_BYTES:
                        raise DorisError(
                            "information_schema 超过 DorisCompat v1 元数据上限",
                            code=1235, sqlstate="42000")
                    if len(column_rows) >= 128 or column_batch_bytes >= 1024 * 1024:
                        self.conn.executemany(
                            "INSERT INTO temp._doris_info_columns "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", column_rows)
                        column_rows.clear()
                        column_batch_bytes = 0
        if table_rows:
            self.conn.executemany(
                "INSERT INTO temp._doris_info_tables VALUES (?, ?, ?, ?, ?)",
                table_rows)
        if column_rows:
            self.conn.executemany(
                "INSERT INTO temp._doris_info_columns "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", column_rows)

    @property
    def in_transaction(self) -> bool:
        return self.conn.in_transaction

    def begin_if_needed(self, *, immediate: bool = False) -> None:
        if not self.autocommit and not self.in_transaction:
            self._transaction_command("BEGIN IMMEDIATE" if immediate else "BEGIN")

    def begin(self) -> None:
        if self.in_transaction:
            self._transaction_command("COMMIT")
        self._transaction_command("BEGIN")

    def commit(self) -> None:
        if self.in_transaction:
            self._transaction_command("COMMIT")

    def rollback(self) -> None:
        if self.in_transaction:
            self._transaction_command("ROLLBACK")
        if (self.database is not None
                and self.database.casefold() != INFORMATION_SCHEMA
                and not self.catalog.has_database(self.database)):
            self.database = None

    def set_autocommit(self, enabled: bool) -> None:
        if enabled and not self.autocommit:
            self.commit()
        self.autocommit = enabled

    def reset(self) -> None:
        self.rollback()
        self.autocommit = True
        self.database = None
        self.last_insert_id = 0

    def _transaction_command(self, command: str) -> None:
        try:
            self.conn.execute(command)
        except sqlite3.Error as exc:
            raise DorisError(str(exc), code=1105) from None

    def execute(self, statement: str, *, max_rows: int | None = None,
                max_bytes: int | None = None, timeout: float | None = 30.0,
                parameters: tuple | list | None = None) -> Result:
        if timeout is not None:
            deadline = time.monotonic() + max(0.0, timeout)
            self.conn.set_progress_handler(
                lambda: int(time.monotonic() >= deadline), 1000)
        try:
            result = execute(self, statement, max_rows=max_rows, max_bytes=max_bytes,
                             parameters=parameters)
            return _bound_result(result, max_rows, max_bytes)
        finally:
            if timeout is not None:
                self.conn.set_progress_handler(None, 0)

    def close(self) -> None:
        try:
            self.rollback()
        finally:
            self.conn.close()


def _bound_result(result: Result, max_rows: int | None,
                  max_bytes: int | None) -> Result:
    if not result.columns or (max_rows is None and max_bytes is None):
        return result
    rows = []
    size = 0
    truncated = result.truncated
    for row in result.rows:
        row_size = sum(_value_size(value) for value in row)
        if ((max_rows is not None and len(rows) >= max_rows)
                or (max_bytes is not None and size + row_size > max_bytes)):
            truncated = True
            break
        rows.append(row)
        size += row_size
    return Result(result.columns, rows, affected_rows=result.affected_rows,
                  last_insert_id=result.last_insert_id, truncated=truncated,
                  column_types=result.column_types)


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


class _DecimalSum:
    def __init__(self) -> None:
        self.total = Decimal(0)
        self.count = 0

    def step(self, value) -> None:
        if value is None:
            return
        with localcontext() as context:
            context.prec = 100
            self.total += Decimal(str(value))
        self.count += 1

    def finalize(self) -> str | None:
        return format(self.total, "f") if self.count else None


class _DecimalAverage(_DecimalSum):
    def finalize(self) -> str | None:
        if not self.count:
            return None
        with localcontext() as context:
            context.prec = 100
            return format(self.total / self.count, "f")


def _decimal_compare(left: str, right: str) -> int:
    try:
        first, second = Decimal(left), Decimal(right)
        return (first > second) - (first < second)
    except (InvalidOperation, ValueError):
        return (left > right) - (left < right)


def _json_value(value, path: str):
    if value is None or not isinstance(path, str) or not path.startswith("$"):
        return None
    try:
        current = json.loads(value) if isinstance(value, (str, bytes, bytearray)) else value
    except (TypeError, ValueError):
        return None
    index = 1
    while index < len(path):
        if path[index] == ".":
            end = index + 1
            while end < len(path) and path[end] not in ".[":
                end += 1
            key = path[index + 1:end]
            if not key or not isinstance(current, dict):
                return None
            current = current.get(key)
            index = end
            continue
        if path[index] == "[":
            if index + 1 < len(path) and path[index + 1] in "'\"":
                quote = path[index + 1]
                end = index + 2
                key = []
                while end < len(path):
                    if path[end] == "\\" and end + 1 < len(path):
                        key.append(path[end + 1])
                        end += 2
                        continue
                    if (path[end] == quote and end + 1 < len(path)
                            and path[end + 1] == "]"):
                        break
                    key.append(path[end])
                    end += 1
                if end + 1 >= len(path) or path[end] != quote:
                    return None
                if not isinstance(current, dict):
                    return None
                current = current.get("".join(key))
                index = end + 2
                continue
            end = path.find("]", index + 1)
            if end < 0:
                return None
            key = path[index + 1:end]
            if key.isdigit():
                if not isinstance(current, list):
                    return None
                offset = int(key)
                if offset >= len(current):
                    return None
                current = current[offset]
            else:
                return None
            index = end + 1
            continue
        return None
    if isinstance(current, (dict, list)):
        return json.dumps(current, ensure_ascii=False, separators=(",", ":"))
    return current


def _json_extract(value, path):
    return _json_value(value, path)


def _get_json_int(value, path):
    result = _json_value(value, path)
    if result is None or isinstance(result, (dict, list)):
        return None
    try:
        return int(result)
    except (TypeError, ValueError, OverflowError):
        return None


def _get_json_string(value, path):
    result = _json_value(value, path)
    if result is None:
        return None
    if isinstance(result, str):
        return result
    return str(result)


def _array_value(value):
    if value is None:
        return None
    try:
        result = json.loads(value) if isinstance(value, (str, bytes, bytearray)) else value
    except (TypeError, ValueError):
        return None
    return result if isinstance(result, list) else None


def _array_contains(value, item):
    array = _array_value(value)
    if array is None:
        return None
    return int(item in array)


def _array_length(value):
    array = _array_value(value)
    return None if array is None else len(array)


def _size(value):
    if value is None:
        return None
    try:
        parsed = json.loads(value) if isinstance(value, (str, bytes, bytearray)) else value
    except (TypeError, ValueError):
        return None
    return len(parsed) if isinstance(parsed, (dict, list)) else None


__all__ = ["INFORMATION_SCHEMA", "DorisError", "DorisSession", "Result"]
