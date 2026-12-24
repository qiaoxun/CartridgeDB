# Plan: Run USL (`docker-compose.single-postgres.deploy.yml`) on SQLiteAnything

Date: 2026-12-24
Source reference: `/Users/joeyqiao/bot/projects/universal-semantic-layer/docker-compose.single-postgres.deploy.yml` (strictly read-only)

## Goal

Run the 5 core USL application services from `docker-compose.single-postgres.deploy.yml` (`storage-api`, `ootb-api`, `etl-api`, `dw-api`, `web`) against a single containerized **SQLiteAnything** instance replacing `postgres`, `doris-fe`, and `doris-be`, while keeping:

- `/Users/joeyqiao/bot/projects/universal-semantic-layer` strictly **read-only / unchanged**
- SQLiteAnything server strictly **zero third-party dependencies** (Python stdlib + SQLite only)
- Honest local/single-node dev semantics (non-TLS, loopback-only host ports, fake secrets, no distributed Doris equivalence claims)

## Agreed Design Decisions

| Topic | Decision |
|---|---|
| Service scope | All 5 core services in `deploy.yml`: `storage-api`, `ootb-api`, `etl-api`, `dw-api`, `web` (the 3 undeployed backends `ot-extractor`, `parser`, `da-api` stay out of scope, matching `deploy.yml`). |
| Topology | Single SQLiteAnything container (`python:3.12-slim`, zero pip installs) replacing `postgres`, `doris-fe`, and `doris-be`. Uses already-local `universal-semantic-layer-*:latest` images. |
| Compose location | `realenv/usl/` (matches existing `realenv/` layout and TODO §0.1). |
| `pgwire` multi-DB / multi-user | **Opt-in** `databases` + `users` configuration in `config.jsonc` routing each logical database (`usl-web`, `etl_metadata`, `etl_data`, `ootb_catalog`, `dw`, plus `bi_semantic_dw`) to `<data_dir>/pgwire/<db>.db` on port `5432`. Default single-file `pgwire.db` behavior remains unchanged for existing configs/tests. |
| `pgwire` ↔ `doris` catalog | Both run inside the same SQLiteAnything container, so `pg_etl_data` connects to `127.0.0.1:5432/etl_data` over loopback with zero weakening of `allowed_pg_hosts`. |
| `memory_block` (port `8040`) | Kept loopback-only and disabled by default in Compose; enable only via an explicit dev-only forwarder when testing `linkedFactors` / `cross-verify`. |
| Bootstrap | Auto-provision configured `pgwire` databases/users from `config.jsonc`, plus a one-shot init step creating Doris `ontology` DB and `pg_etl_data` catalog (pointing at `127.0.0.1:5432/etl_data`). |
| `storage-api` PAT key | Generate a gitignored throwaway dev RSA key in `realenv/usl/` (via `openssl`) and mount read-only to `/run/secrets/pat_signing_key.pem` so PAT/JWKS endpoints work out of the box. |
| Bring-up order | Easiest-to-hardest: **(1)** Container + multi-DB `pgwire` + `storage-api` → **(2)** `ootb-api` → **(3)** `etl-api` → **(4)** `dw-api` + `pg_etl_data` → **(5)** `web` (Prisma 7). |
| Verification gate | After every phase: unit tests + live phase smoke check + existing `tests/usl/` suite (`run_dbt_debug.py`, `run_storage_api_smoke.py`, `run_dbt_ontology_smoke.py`) with USL git snapshot equality. |

## Architecture Overview

```text
Host (127.0.0.1 only)
  ├── :5433 → sqliteanything:5432  (pgwire: multi-DB SQLite files + multi-user auth)
  ├── :9030 → sqliteanything:9030  (doris: MySQL protocol)
  ├── :8030 → sqliteanything:8030  (doris FE HTTP /api/bootstrap)
  ├── :8080 → storage-api:8080     (Rust mysql_async → sqliteanything:9030)
  ├── :8002 → ootb-api:8002        (SQLAlchemy + asyncpg → sqliteanything:5432/ootb_catalog)
  ├── :8000 → etl-api:8000         (Alembic + SQLAlchemy + asyncpg/psycopg → etl_metadata & etl_data)
  ├── :8001 → dw-api:8001          (psycopg2 + dbt-postgres + DorisSync → etl_data, etl_metadata, dw, doris:9030)
  └── :3000 → web:3000             (Prisma 7 + @prisma/adapter-pg + pg → usl-web)

Inside sqliteanything container:
  doris (pg_etl_data catalog) ──127.0.0.1:5432──▶ pgwire (etl_data.db)
```

### Target Databases & Roles (from `deploy.yml` + `docker/postgres/init.sql`)

| Database | User(s) | Used by |
|---|---|---|
| `bi_semantic_dw` | `postgres` | Bootstrap default / healthcheck |
| `usl-web` | `postgres` | `web` (Prisma 7) |
| `etl_metadata` | `etl` | `etl-api`, `dw-api` |
| `etl_data` | `postgres` | `etl-api` (target), `dw-api` (source/target/ontology), Doris `pg_etl_data` catalog |
| `ootb_catalog` | `ootb` | `ootb-api` |
| `dw` | `postgres` | `dw-api` (logs/metadata) |

> **Security & naming note:** `usl-web` contains a hyphen, so database filename sanitization must map names deterministically without path traversal (e.g., strict allowlist `[A-Za-z0-9_-]{1,63}` and rejecting `.` / `..` / `/` / `\\`).

## Phased Implementation Plan

### Phase 1 — SQLiteAnything container, opt-in multi-DB `pgwire`, `realenv/usl/`, and `storage-api`

**Files to add/change:**
- `Dockerfile` (minimal `python:3.12-slim`, stdlib only, runs `python main.py serve --config ...`)
- `server/pgwire/core.py` (opt-in `databases` + `users` config: per-DB `sqlite3` path routing under `<data_dir>/pgwire/<db>.db`, safe DB name validation, auto-create configured DBs on startup, per-user cleartext password verification + optional `db` access check, backward-compatible single-DB default when unconfigured)
- `server/pgwire/sql.py` (ensure `current_database()` reports the routed DB and system views are initialized on every DB file)
- `realenv/usl/docker-compose.yml` (defines `sqliteanything`, one-shot `usl-init`, `storage-api`, and placeholder profiles/services for Phases 2–5)
- `realenv/usl/config.jsonc.template` (or generated config with env-substituted dev passwords, `SQLITEANY_NO_BROWSER=1`, loopback `fe_http_port: 8030`, `pgwire` `databases` & `users`, `doris` `auth: root:<pass>`)
- `realenv/usl/init.sh` (one-shot init script: wait for `pgwire` + `doris`, create Doris `ontology` DB and `pg_etl_data` catalog pointing to `127.0.0.1:5432/etl_data`, generate throwaway `pat_signing_key.pem` if absent)
- `realenv/usl/.gitignore` (ignore `.env`, generated `pat_signing_key.pem`, runtime `data/`, generated `config.jsonc`)
- `realenv/usl/README.md` (prerequisites, startup, ports, limits, non-goals)
- `tests/pgwire/` unit tests for multi-DB isolation, hyphenated DB names, traversal rejection, multi-user auth, and default single-DB backward compatibility

**Phase 1 exit gate:**
- `tests/pgwire/` and `tests/doris/` pass
- `docker compose -f realenv/usl/docker-compose.yml up -d sqliteanything usl-init storage-api` reaches healthy state
- `storage-api` applies `init.sql` + migrations, serves `/.well-known/jwks.json` HTTP `200`, and passes object CRUD smoke check
- Doris `SHOW CATALOGS` shows `pg_etl_data`
- Existing `tests/usl/` suite passes with USL git snapshot unchanged

### Phase 2 — `ootb-api` (`sqlalchemy[asyncio]` + `asyncpg`)

**Expected compatibility work in `server/pgwire/`:**
- Capture every startup, DDL, and runtime query emitted by `asyncpg` + SQLAlchemy 2.0 async against `ootb_catalog`
- Likely gaps to close: `asyncpg` binary parameter/result formats, `pg_type` / `pg_catalog` introspection queries, `pg_settings` / `current_setting(...)`, `jsonb` / `ARRAY` / `TIMESTAMPTZ` / `UUID` / `RETURNING` / `ON CONFLICT`, prepared statement lifecycle (`P/B/D/E/C/S/H`)
- Add unit tests in `tests/pgwire/` for every gap fixed

**Phase 2 exit gate:**
- `ootb-api` starts healthy on `127.0.0.1:8002`
- `GET /api/v1/ootb/health` returns `200` and representative catalog read/write endpoints pass against `ootb_catalog.db`
- `tests/pgwire/`, `tests/doris/`, and `tests/usl/` pass

### Phase 3 — `etl-api` (`alembic` + `sqlalchemy[asyncio]` + `asyncpg` / `psycopg`)

**Expected compatibility work in `server/pgwire/`:**
- Run `alembic` migrations against `etl_metadata` and target writes against `etl_data`
- Likely gaps to close: `information_schema.tables`, `information_schema.columns`, `information_schema.table_constraints`, `information_schema.schemata`, `ALTER TABLE` shapes emitted by Alembic, `alembic_version` DDL/DML, `CREATE INDEX` / `DROP INDEX`, `SAVEPOINT` nesting, `psycopg` v3 extended query edge cases
- Note: external datasource connectors (Salesforce, SSH tunnels) are out of scope; test local DB/CSV/workflow metadata paths

**Phase 3 exit gate:**
- `etl-api` starts healthy on `127.0.0.1:8000`, completes Alembic startup migrations into `etl_metadata.db`
- Creating/listing a workflow definition persists in `etl_metadata.db` and survives container restart
- Sample load into `etl_data.db` is readable via `pgwire` **and** through Doris `SELECT * FROM pg_etl_data.public.<table>`
- `tests/pgwire/`, `tests/doris/`, and `tests/usl/` pass

### Phase 4 — `dw-api` (`psycopg2` + `dbt-postgres` + `DorisSync` + `pg_etl_data`)

**Expected compatibility work in `server/pgwire/` and `server/doris/`:**
- Verify `psycopg2` against `etl_data`, `etl_metadata`, and `dw`
- Verify `DorisSync` end-to-end inside Compose (reading `etl_data.db` via `pgwire`, writing Doris `ontology` via `doris:9030`)
- Verify live Doris `pg_etl_data` catalog reads against `pgwire` (`127.0.0.1:5432/etl_data`) using `server/doris/pg_client.py` (check any `pg_client.py` ↔ `pgwire` schema discovery or type-OID mismatches!)
- Verify `dbt-postgres` commands used by `dw-api` (keep `dblink` explicitly unsupported; USL uses Python `ods_sync.py` / `DorisSync` fallbacks)

**Phase 4 exit gate:**
- `dw-api` starts healthy on `127.0.0.1:8001` (`GET /api/v1/health/` returns `200`)
- `etl_data` → `DorisSync` → Doris `ontology` roundtrip and `pg_etl_data` live catalog read both return exact rows
- `tests/pgwire/`, `tests/doris/`, and `tests/usl/` pass

### Phase 5 — `web` (`@prisma/client` 7 + `@prisma/adapter-pg` + `pg` + Better Auth)

**Expected compatibility work in `server/pgwire/`:**
- Run `prisma migrate deploy` and `prisma db seed` against `usl-web.db`
- Likely gaps to close: Prisma migration locking (`pg_advisory_lock` — decide explicit bounded single-node emulation or safe no-op within single-writer SQLite), `_prisma_migrations` table/types, `CREATE TYPE ... AS ENUM`, `ALTER TABLE ... ADD CONSTRAINT ... FOREIGN KEY`, `information_schema` / `pg_catalog` queries from `@prisma/adapter-pg` and Better Auth, `RETURNING` on `INSERT`/`UPDATE`/`DELETE`, `TIMESTAMPTZ` & `JSONB` encoding with `node-postgres` (`pg`)
- Wire `web` to `etl-api`, `dw-api`, `ootb-api`, `storage-api`

**Phase 5 exit gate:**
- `web` starts healthy on `127.0.0.1:3000` (`GET /api/health` returns `200`)
- `prisma migrate deploy` + `seed.ts` succeed cleanly on a fresh `usl-web.db`
- Basic auth/session flow + API proxy calls to `storage-api`, `ootb-api`, `etl-api`, and `dw-api` succeed
- Full regression: `tests/pgwire/`, `tests/doris/`, `tests/usl/`, and `docs/completeness.{json,md}` + `docs/pgwire.md` + `docs/realenv/` updated honestly

## Explicit Non-Goals / Known Boundaries

- Not a production HA or multi-node deployment; single-writer SQLite semantics apply to both `pgwire` and `doris`.
- No TLS inside the private Compose network (ports bind `127.0.0.1` on the host only; fake dev credentials only).
- No `LISTEN`/`NOTIFY`, `COPY` protocol, `dblink`, `pg_catalog` ACL/roles enforcement, or SCRAM/MD5 server auth on `pgwire` unless a phase's unchanged USL client strictly requires one.
- `ot-extractor`, `parser`, and `da-api` remain undeployed (same as `docker-compose.single-postgres.deploy.yml`).
- `memory_block` (port `8040`) stays loopback-only and disabled by default in Compose; `linkedFactors`/`cross-verify` require an explicit dev-only forwarder.
- `/Users/joeyqiao/bot/projects/universal-semantic-layer` is never modified.
