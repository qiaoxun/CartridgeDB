"""One-shot bootstrap for Doris ontology database and pg_etl_data catalog."""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, "/app")
sys.path.insert(0, "/tests")
from mysql.helper import MyClient  # noqa: E402


def _escape_sql(value: str) -> str:
    return value.replace("'", "''")


def main() -> int:
    host = os.environ.get("DORIS_HOST", "sqliteanything")
    port = int(os.environ.get("DORIS_PORT", "9030"))
    user = os.environ.get("DORIS_USER", "root")
    password = os.environ["DORIS_PASSWORD"]
    pg_password = os.environ["POSTGRES_PASSWORD"]
    pg_db = os.environ.get("ETL_DATA_DB", "etl_data")
    catalog = os.environ.get("DORIS_JDBC_CATALOG", "pg_etl_data")

    deadline = time.monotonic() + 30.0
    last_err: Exception | None = None
    client: MyClient | None = None
    while time.monotonic() < deadline:
        try:
            c = MyClient(host, port, user=user, password=password)
            c.handshake()
            client = c
            break
        except Exception as exc:  # pragma: no cover - startup retry loop
            last_err = exc
            time.sleep(0.5)
    if client is None:
        print(f"Failed to connect to Doris at {host}:{port}: {last_err}", file=sys.stderr)
        return 1

    try:
        client.query("CREATE DATABASE IF NOT EXISTS ontology")
        client.query(
            f"CREATE CATALOG IF NOT EXISTS `{catalog}` PROPERTIES ("
            "'type' = 'jdbc', "
            "'user' = 'postgres', "
            f"'password' = '{_escape_sql(pg_password)}', "
            f"'jdbc_url' = 'jdbc:postgresql://127.0.0.1:5432/{pg_db}', "
            "'driver_class' = 'org.postgresql.Driver'"
            ")"
        )
        res = client.query("SHOW CATALOGS")
        print(f"Initialized Doris DB 'ontology' and catalog '{catalog}'.")
        print(f"SHOW CATALOGS -> {res.rows}")
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
