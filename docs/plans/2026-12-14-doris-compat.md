# DorisCompat v1 Implementation Plan

> **For the implementation agent:** Execute this plan task-by-task in the current Kiro session. Use TDD and review each milestone before continuing.

**Goal:** Add a project-scoped Doris-compatible local service using the MySQL protocol and SQLite, with the approved SQL subset, console integration, documentation, and optional real-Doris comparison.

**Architecture:** Add a separate `server/doris/` middleware, session, catalog, and SQL layer. Reuse only low-level MySQL packet/auth/result encoding from `server/mysql/`; keep logical databases namespaced in one `doris.db` per project. Register the service with the existing supervisor and console.

**Tech Stack:** Python standard library, `sqlite3`, existing `server/daemon.py`, MySQL wire helpers, vanilla JavaScript.

---

## Agreed Scope

- Default port 9030; optional authentication; loopback bind by default; no runtime dependencies.
- PyMySQL and `mysql` CLI text-query clients; no `COM_STMT_*` support.
- Multiple logical databases in one per-project `data/<project>/doris.db`; connections start without a selected database unless the client supplies one.
- Duplicate Key tables only; key columns are catalog metadata, never a uniqueness constraint.
- Database create/show/use/drop; table create/drop/truncate and basic add/drop/rename-column ALTER operations; accept supported distribution/partition DDL but do not simulate their physical behavior.
- Multi-row `INSERT`; `SELECT` with WHERE, common JOIN, GROUP BY/HAVING, ORDER BY/LIMIT; COUNT, SUM, AVG, MIN, MAX and COUNT DISTINCT.
- Common scalar types; ARRAY/MAP/STRUCT/JSON stored as JSON text with basic access operations. No Bitmap/HLL, Stream Load, windows, CTEs, or explicit transactions.
- Common SHOW/DESC/SHOW CREATE and basic `information_schema`; unsupported syntax returns protocol errors.
- Console lifecycle/API/page, table preview, read-only query, and demo data; docs/completeness updates; optional Docker Doris comparison; report-only benchmark at roughly 10k rows.

## Implementation Tasks

### 1. Add service configuration tests, then register Doris

**Files:** `tests/server/test_config.py`, `tests/server/test_supervisor.py`, `server/config.py`, `server/__init__.py`, new `server/doris/__init__.py`.

1. Add failing tests for Doris in `PROJECT_SERVICES`, port 9030, auth option parsing, default disabled state, and `middleware_config()` output.
2. Run `python -m unittest tests.server.test_config tests.server.test_supervisor` and confirm the new assertions fail.
3. Add Doris defaults/option and lazy registry entry. Preserve unknown fields and existing service behavior.
4. Run the same tests and confirm they pass.

### 2. Build the catalog namespace before SQL execution

**Files:** new `server/doris/catalog.py`, new `tests/doris/test_catalog.py`.

1. Add failing tests for database create/list/drop and same-named tables in separate logical databases within one file. Cover duplicate names, invalid names, and repeated `IF [NOT] EXISTS` operations.
2. Run `python -m unittest tests.doris.test_catalog` and confirm failure.
3. Implement internal Doris catalog tables and generated physical SQLite table names. Keep internal catalog data hidden from user metadata and avoid interpolating logical names as raw SQLite identifiers.
4. Make catalog/table DDL changes atomic where SQLite permits; test rollback on failures.
5. Re-run catalog tests.

### 3. Implement the first SQL vertical slice with tests first

**Files:** new `server/doris/sql.py`, `session.py`, `engine.py`; new `tests/doris/test_sql.py`.

1. Add failing SQL tests for CREATE DATABASE, SHOW DATABASES, USE, unselected-database errors, Duplicate Key CREATE TABLE, multi-row INSERT, SELECT, and duplicate-key row retention.
2. Run the targeted test module and confirm failure.
3. Add a Doris-specific tokenizer/statement dispatcher and logical-to-physical table resolution. Do not import `server.mysql.sql`.
4. Support the vertical slice, then add tests for DDL options, DROP/TRUNCATE, basic ALTER, qualified tables, common SELECT clauses, and aggregate functions in separate test cases before implementing each.
5. Explicitly reject unsupported table models, CTE/window SQL, explicit transaction commands, and unknown DDL rather than passing them blindly to SQLite.
6. Run `python -m unittest tests.doris` after each SQL milestone.

### 4. Implement MySQL-protocol handshake and command handling

**Files:** new `server/doris/core.py`, `auth.py`; new `tests/doris/helper.py`, `tests/doris/test_protocol.py`; reuse `tests/mysql/helper.py` `MyClient` and `server/mysql/wire.py` low-level primitives.

1. Add failing raw-socket tests for handshake/version/plugin, configured auth success/failure, no database, initial database selection, COM_QUERY, COM_INIT_DB, PING, QUIT, and explicit COM_STMT_PREPARE error while keeping the connection usable.
2. Run `python -m unittest tests.doris.test_protocol` and confirm failure.
3. Implement a Doris handler and connection session. Advertise only implemented capabilities; handle malformed packets and unsupported commands with protocol ERR responses.
4. Add a PyMySQL E2E test that creates a database, reconnects/selects it, creates a Duplicate Key table, performs multi-row insert and reads exact values. Skip only when PyMySQL is absent. Test `mysql` CLI when present; do not install it as a requirement.
5. Run `python -m unittest tests.doris tests.e2e.test_doris`.

### 5. Finish SQL types and metadata

**Files:** `server/doris/sql.py`, `catalog.py`, `session.py`; new `tests/doris/test_ddl.py`, `test_select.py`, `test_types.py`, `test_metadata.py`, `test_errors.py`.

- Add tests first for common type declarations, JSON-text ARRAY/MAP/STRUCT/JSON round-trip, agreed basic access functions, SHOW TABLES/COLUMNS, DESC, SHOW CREATE TABLE and basic `information_schema`.
- Implement only the agreed subset. Ensure Duplicate Key columns remain metadata only; distribution/partition clauses are accepted only in supported CREATE TABLE positions and have no physical effect.
- Map SQLite errors to stable MySQL-protocol errors. Assert errors for Bitmap/HLL, Stream Load, COM_STMT, windows, CTEs, explicit transactions, malformed/unsupported DDL.
- Run targeted Doris tests and the full `python run_tests.py` regression suite.

### 6. Integrate lifecycle, service status, and safe console APIs

**Files:** `server/supervisor.py`, `server/console/api.py`, new `server/console/doris.py`, `server/console/demo.py`; tests in `tests/server/test_supervisor.py`, `tests/console/test_middleware_apis.py`, new `tests/console/test_doris.py`.

1. Add `doris.db` and the Doris service spec; test start/stop/restart, project isolation, configured port, and default port.
2. Route `/api/doris/*` and add the service-running guard. Test 503 when stopped.
3. Add overview, database/table listing, bounded table preview, and read-only SQL query API using the Doris engine; validate names and preview limits.
4. Add idempotent demo data and cleanup restricted to reserved Doris demo objects. Test cleanup leaves user tables and databases unchanged.
5. Run targeted console/supervisor tests and regressions.

### 7. Add the Doris console page and integration tests

**Files:** new `ui/doris/index.js`; `ui/assets/app.js`, `ui/settings/index.js`, `ui/index.html` only if required by existing routing/assets; tests in `tests/console/test_middleware_apis.py` and `tests/e2e/test_doris.py`.

- Follow existing vanilla-JS page patterns. Add relational navigation, database selector, table/schema preview, read-only query and results, errors, refresh, and demo buttons.
- Render SQL, metadata, and result values as escaped text; do not use untrusted strings as HTML.
- Add static-asset/API tests and a browser smoke check if the existing E2E setup supports one.
- Run the relevant console and E2E tests.

### 8. Document and register Doris capabilities

**Files:** new `docs/doris.md`; update `README.md`, `ui/README.md`, `docs/completeness.json`, `docs/completeness.md`, and `notebooks/README.md`; add a Doris notebook only if it follows the existing notebook pattern.

- Document connection examples, defaults, supported SQL/types, accepted-but-ignored physical clauses, transaction/auth boundaries, data paths, and explicit exclusions.
- State DorisCompat v1 is not a full Doris release or production cluster.
- Verify links, counts, and capability entries against tests.

### 9. Add optional real-Doris comparison and report-only benchmark

**Files:** `realenv/docker-compose.yml`, `realenv/endpoints.py`, `realenv/health.py`, `realenv/check_clean.py`, new `tests/realenv/test_doris.py`, `docs/realenv/doris.md`; new `scripts/bench_doris.py`, `docs/doris-benchmark.md`.

- Pin a Doris image only after checking host/memory requirements; keep it opt-in and outside default CI/startup.
- Compare equivalent supported SQL against the official service; skip cleanly when the container is absent.
- Benchmark an approximately 10k-row workload via the real protocol path; report command/environment/results, with no hard latency gate.

## Validation Gates

- Keep server runtime dependency-free; no changes to MCP configuration.
- Run test-first on each task: new assertion fails before implementation, then passes after the minimal change.
- After integration, run `python run_tests.py` and targeted PyMySQL E2E. `mysql` CLI validation is conditional on the binary being installed; it is currently absent in this environment.
- Run optional real-Doris tests only when Docker is available and the Doris container is healthy.
- Run code review and security review on the finished diff. Do not commit or push unless requested.
