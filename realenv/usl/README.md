# USL on SQLiteAnything (Local Dev Stack)

Runs unchanged USL containers from the read-only checkout against a single **SQLiteAnything** container replacing `postgres`, `doris-fe`, and `doris-be`. See [2026-12-24-usl-full-stack-sqliteanything.md](../../docs/plans/2026-12-24-usl-full-stack-sqliteanything.md) for the phased plan.

## Current status
- **Phase 1–4 (active):** `sqliteanything` (multi-DB/multi-user `pgwire` + `doris`), `usl-init` (creates Doris `ontology` DB + `pg_etl_data` catalog), `storage-api` (with throwaway dev PAT/JWKS RSA key), `ootb-api` (3,420 services / 31 systems), `etl-api` (all 31 Alembic migrations, 15 workflow templates, 17 datasource types), and `dw-api` (`psycopg2` event log in `dw.db`, `DorisSync`, live `pg_etl_data`, `dbt-doris` & `dbt-postgres` connectivity).
- Phase 5 (`web` — Prisma 7) is next.

## Quick start

```sh
cd realenv/usl
./setup.sh
docker compose up -d --build
```

All generated files (`.env`, `config.jsonc`, `pat_signing_key.pem`, `data/`) are gitignored.

## Ports (all bound to `127.0.0.1` only)
- `5433` — `pgwire` (`bi_semantic_dw`, `usl-web`, `etl_metadata`, `etl_data`, `ootb_catalog`, `dw`)
- `9030` — `doris` MySQL protocol (`ontology`, `pg_etl_data` → `127.0.0.1:5432/etl_data`)
- `8080` — `storage-api`
- `8002` — `ootb-api`
- `8000` — `etl-api`
- `8001` — `dw-api`

## Limits & security boundaries
- Local dev/integration only: non-TLS inside the private Docker bridge, fake generated secrets, single-writer SQLite semantics.
- `fe_http_port` (`8030`) is not enabled because `server/doris/core.py` enforces loopback-only Doris bind when FE HTTP is active.
- `memory_block` (`8040`) stays loopback-only and disabled by default in Compose.
- `ot-extractor`, `parser`, and `da-api` are not deployed (matching `docker-compose.single-postgres.deploy.yml`).
- The external USL repository is mounted read-only and never modified.
