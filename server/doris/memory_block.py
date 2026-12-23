"""Bounded, project-local storage for the narrow Doris BE memory-block API."""
from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
from dataclasses import dataclass

MAX_REQUEST_BYTES = 1024 * 1024
MAX_ROWS_PER_BLOCK = 100_000
MAX_BLOCK_BYTES = 4 * 1024 * 1024
MAX_SESSION_BYTES = 16 * 1024 * 1024
MAX_GLOBAL_BYTES = 64 * 1024 * 1024
MAX_SESSION_BLOCKS = 64
MAX_GLOBAL_BLOCKS = 1024
MAX_SESSION_ID_BYTES = 128
MAX_BLOCK_NAME_BYTES = 128
# Reserve SQLite row/index bookkeeping so quotas remain conservative as records grow.
RECORD_OVERHEAD_BYTES = 128
_ALLOWED_TYPES = {"BIGINT", "DOUBLE", "STRING", "BOOLEAN"}
_SESSION = re.compile(r"[A-Za-z0-9_-]+\Z")
_BLOCK = re.compile(r"[A-Za-z0-9_]+\Z")
_COLUMN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


class MemoryBlockError(ValueError):
    """An untrusted memory-block payload or lookup was invalid."""


@dataclass(frozen=True)
class MemoryBlock:
    columns: list[str]
    types: list[str]
    rows: list[tuple]


def validate_session_id(value: str) -> str:
    if (not isinstance(value, str) or not _SESSION.fullmatch(value)
            or len(value.encode("utf-8")) > MAX_SESSION_ID_BYTES):
        raise MemoryBlockError("invalid session_id")
    return value


def validate_block_name(value: str) -> str:
    if (not isinstance(value, str) or not _BLOCK.fullmatch(value)
            or len(value.encode("utf-8")) > MAX_BLOCK_NAME_BYTES):
        raise MemoryBlockError("invalid memory block name")
    return value


def _validate_payload(columns, types, data) -> MemoryBlock:
    if (not isinstance(columns, list) or not isinstance(types, list) or not isinstance(data, list)
            or not columns or len(columns) != len(types) or len(columns) > 64):
        raise MemoryBlockError("columns, types, and data must be bounded arrays of matching width")
    if any(not isinstance(column, str) or not _COLUMN.fullmatch(column) for column in columns):
        raise MemoryBlockError("invalid column name")
    if len({column.casefold() for column in columns}) != len(columns):
        raise MemoryBlockError("duplicate column name")
    normalized_types = []
    for type_name in types:
        if not isinstance(type_name, str) or type_name.upper() not in _ALLOWED_TYPES:
            raise MemoryBlockError("unsupported memory block type")
        normalized_types.append(type_name.upper())
    if len(data) > MAX_ROWS_PER_BLOCK:
        raise MemoryBlockError("too many memory block rows")
    rows = []
    for row in data:
        if not isinstance(row, list) or len(row) != len(columns):
            raise MemoryBlockError("memory block row width does not match columns")
        checked = []
        for value, type_name in zip(row, normalized_types):
            if value is None:
                checked.append(None)
            elif type_name == "BIGINT" and isinstance(value, int) and not isinstance(value, bool) and -(1 << 63) <= value < (1 << 63):
                checked.append(value)
            elif (type_name == "DOUBLE" and isinstance(value, (int, float))
                  and not isinstance(value, bool) and math.isfinite(value)):
                checked.append(float(value))
            elif ((type_name == "STRING" and isinstance(value, str))
                  or (type_name == "BOOLEAN" and isinstance(value, bool))):
                checked.append(value)
            else:
                raise MemoryBlockError("memory block value does not match declared type")
        rows.append(tuple(checked))
    encoded = json.dumps({"columns": columns, "types": normalized_types, "data": rows},
                         ensure_ascii=False, separators=(",", ":")).encode()
    if len(encoded) > MAX_BLOCK_BYTES:
        raise MemoryBlockError("memory block exceeds byte limit")
    return MemoryBlock(list(columns), normalized_types, rows)


class MemoryBlockStore:
    """SQLite-backed blocks, cleared when its owning Doris middleware starts."""

    def __init__(self, path: str, *, reset: bool = False) -> None:
        self.path = path
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS _doris_memory_blocks (session_id TEXT NOT NULL, name TEXT NOT NULL, columns_json TEXT NOT NULL, types_json TEXT NOT NULL, rows_json TEXT NOT NULL, bytes INTEGER NOT NULL, PRIMARY KEY(session_id, name))")
            if reset:
                conn.execute("DELETE FROM _doris_memory_blocks")

    def _connect(self):
        conn = sqlite3.connect(self.path, isolation_level=None, timeout=5.0)
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def put(self, session_id: str, name: str, columns, types, data) -> None:
        session_id, name = validate_session_id(session_id), validate_block_name(name)
        block = _validate_payload(columns, types, data)
        rows_json = json.dumps(block.rows, ensure_ascii=False, separators=(",", ":"))
        columns_json = json.dumps(block.columns, ensure_ascii=False, separators=(",", ":"))
        types_json = json.dumps(block.types, separators=(",", ":"))
        byte_size = (RECORD_OVERHEAD_BYTES + len(session_id.encode("utf-8"))
                     + len(name.encode("utf-8"))
                     + sum(len(value.encode("utf-8"))
                           for value in (columns_json, types_json, rows_json)))
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                previous = conn.execute(
                    "SELECT bytes FROM _doris_memory_blocks WHERE session_id=? AND name=?",
                    (session_id, name)).fetchone()
                session_count, session_bytes = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM _doris_memory_blocks WHERE session_id=?",
                    (session_id,)).fetchone()
                global_count, global_bytes = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM _doris_memory_blocks").fetchone()
                previous_bytes = int(previous[0]) if previous else 0
                if (session_count >= MAX_SESSION_BLOCKS and not previous
                        or global_count >= MAX_GLOBAL_BLOCKS and not previous
                        or session_bytes - previous_bytes + byte_size > MAX_SESSION_BYTES
                        or global_bytes - previous_bytes + byte_size > MAX_GLOBAL_BYTES):
                    raise MemoryBlockError("memory block capacity exceeded")
                conn.execute("INSERT INTO _doris_memory_blocks VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(session_id, name) DO UPDATE SET columns_json=excluded.columns_json, types_json=excluded.types_json, rows_json=excluded.rows_json, bytes=excluded.bytes", (session_id, name, columns_json, types_json, rows_json, byte_size))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def get(self, session_id: str, name: str) -> MemoryBlock:
        validate_session_id(session_id); validate_block_name(name)
        with self._connect() as conn:
            row = conn.execute("SELECT columns_json, types_json, rows_json FROM _doris_memory_blocks WHERE session_id=? AND name=?", (session_id, name)).fetchone()
        if row is None:
            raise MemoryBlockError("memory block not found")
        return _validate_payload(json.loads(row[0]), json.loads(row[1]), json.loads(row[2]))

    def delete(self, session_id: str, name: str) -> bool:
        validate_session_id(session_id); validate_block_name(name)
        with self._lock, self._connect() as conn:
            return conn.execute("DELETE FROM _doris_memory_blocks WHERE session_id=? AND name=?", (session_id, name)).rowcount > 0

    def delete_session(self, session_id: str) -> int:
        validate_session_id(session_id)
        with self._lock, self._connect() as conn:
            return max(0, conn.execute("DELETE FROM _doris_memory_blocks WHERE session_id=?", (session_id,)).rowcount)
