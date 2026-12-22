"""Report-only 10k-row benchmark for the DorisCompat MySQL protocol path."""
from __future__ import annotations

import argparse
import json
import platform
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timezone


def benchmark(host: str, port: int, user: str, password: str,
              rows: int, batch_size: int) -> dict:
    try:
        import pymysql
    except ImportError as exc:
        raise SystemExit("benchmark 需要客户端依赖 PyMySQL；服务端不需要安装") from exc

    database = "bench_doris_" + uuid.uuid4().hex[:12]
    connection = pymysql.connect(
        host=host, port=port, user=user, password=password,
        charset="utf8mb4", autocommit=True, connect_timeout=8, read_timeout=60)
    result = None
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"CREATE DATABASE `{database}`")
            cursor.execute(f"USE `{database}`")
            cursor.execute(
                "CREATE TABLE events (event_id BIGINT, category VARCHAR(32), amount DOUBLE) "
                "DUPLICATE KEY(event_id) DISTRIBUTED BY HASH(event_id) BUCKETS 4")
            started = time.perf_counter()
            for offset in range(0, rows, batch_size):
                stop = min(rows, offset + batch_size)
                values = [(value, f"group-{value % 100}", (value % 1000) / 10.0)
                          for value in range(offset, stop)]
                cursor.executemany(
                    "INSERT INTO events VALUES (%s, %s, %s)", values)
            insert_seconds = time.perf_counter() - started

            started = time.perf_counter()
            cursor.execute(
                "SELECT category, COUNT(*), SUM(amount) FROM events "
                "GROUP BY category ORDER BY category")
            aggregates = cursor.fetchall()
            query_seconds = time.perf_counter() - started
            cursor.execute("SELECT VERSION()")
            server_version = cursor.fetchone()[0]

        result = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "target": f"{host}:{port}",
            "server": server_version,
            "os": platform.platform(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "pymysql": pymysql.__version__,
            "rows": rows,
            "batch_size": batch_size,
            "groups": len(aggregates),
            "insert_seconds": round(insert_seconds, 4),
            "insert_rows_per_second": round(rows / insert_seconds, 1)
            if insert_seconds else None,
            "group_query_seconds": round(query_seconds, 4),
        }
        return result
    finally:
        try:
            with connection.cursor() as cursor:
                cursor.execute(f"DROP DATABASE IF EXISTS `{database}`")
        except Exception as exc:  # noqa: BLE001 - cleanup failure must not hide benchmark output
            print(f"benchmark cleanup warning: {type(exc).__name__}: {exc}", file=sys.stderr)
        connection.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9030)
    parser.add_argument("--user", default="root")
    parser.add_argument("--password", default="")
    parser.add_argument("--rows", type=int, default=10_000)
    parser.add_argument("--batch-size", type=int, default=500)
    args = parser.parse_args(argv)
    if args.rows < 1 or args.batch_size < 1:
        parser.error("--rows 和 --batch-size 必须为正整数")
    print(json.dumps(benchmark(args.host, args.port, args.user, args.password,
                               args.rows, args.batch_size),
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
