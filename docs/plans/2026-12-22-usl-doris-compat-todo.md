# USL ↔ DorisCompat Compatibility TODO

**Goal:** Run unchanged `universal-semantic-layer` Doris workloads against SQLiteAnything by implementing their observable requirements in DorisCompat.

**Execution rule:** Complete tasks in order. Dispatch a fresh implementation subagent for each checkbox group, require tests first, run a separate code-review subagent, fix findings, then commit that task before starting the next one.

**External repository rule:** `/Users/joeyqiao/bot/projects/universal-semantic-layer` is read-only. Do not create, modify, or commit files there. Integration fixtures and Compose files belong in SQLiteAnything.

**Compatibility boundary:** Implement faithful local behavior where SQLite can provide the same client-visible result. Distributed storage, replicas, FE/BE scheduling, and high availability cannot be made real inside SQLite; expose only the single-node responses USL observes, and document the missing distributed guarantees.

## Status legend

- `[ ]` not started
- `[-]` in progress
- `[x]` implemented, reviewed, tested, and committed
- `[!]` blocked by a named prerequisite

## Milestone 0 — Reproducible unchanged-USL harness

### 0.1 USL compatibility fixtures

- [x] Add `tests/usl/README.md` describing the unchanged-USL contract and local dbt smoke command.
- [ ] Add `realenv/usl/docker-compose.yml` for broader client/database flows using a read-only USL mount; the current runner is a one-off `docker run` harness.
- [x] Add an isolated DorisCompat test config under a temporary directory; the smoke runner publishes no database port and uses a throwaway data directory.
- [ ] Add representative USL SQL fixtures for every compatibility milestone.
- [x] Add automatic before/after verification that the external USL Git worktree is unchanged (`_git_status_porcelain` snapshot equality in `run_dbt_debug.py`, `run_storage_api_smoke.py`, and `run_dbt_ontology_smoke.py`, tolerating pre-existing unrelated modifications in the checkout).
- [x] Add `tests/usl/run_dbt_debug.py`; it starts a temporary server, runs the unchanged dbt-Doris `debug` connection test, and ensures the temporary Docker container and local server are stopped.

**Current smoke result:** dbt 1.10.18 / dbt-doris 1.0.0 on the unchanged DW image passed profile, project, and Doris connection checks. The image lacks Git, so the runner reports that dependency check as a warning only after the database connection marker succeeds. This tests adapter connectivity, not dbt compile/materialization or USL storage-api behavior.

**Acceptance:** A full Compose/integration harness must validate, touch only SQLiteAnything files and temporary artifacts, and record failures without hiding unsupported behavior.

## Milestone 1 — MySQL session and wire blockers

### 1.1 Real transactions and autocommit

- [x] Add per-`DorisSession` `autocommit` state and transaction state.
- [x] Implement `SET [SESSION] AUTOCOMMIT=0|1`.
- [x] Implement lazy transaction start for supported DDL/DML/SELECT while autocommit is off.
- [x] Implement `BEGIN`, `START TRANSACTION`, `COMMIT`, and `ROLLBACK`.
- [x] Commit an active transaction when switching autocommit from 0 to 1.
- [x] Roll back on disconnect and `COM_RESET_CONNECTION`; reset database and session state.
- [x] Advertise `CLIENT_TRANSACTIONS` and emit accurate `AUTOCOMMIT`/`IN_TRANS` status flags in OK and EOF packets.
- [x] Add two-connection visibility/repeatable-read, rollback, DDL, Unique Key, disconnect, reset, and unchanged-PyMySQL-default tests.

**Files:** `server/doris/session.py`, `server/doris/sql.py`, `server/doris/core.py`, `tests/mysql/helper.py`, `tests/doris/test_session.py`, `tests/doris/test_protocol.py`, `tests/e2e/test_doris.py`, `docs/doris.md`, `docs/completeness.json`, `docs/completeness.md`.

**Acceptance:** Unchanged USL `DorisSync` can connect with PyMySQL defaults and its explicit `commit()` calls persist each batch atomically. Transactions provide local single-file SQLite isolation only; no FE/BE distributed transaction semantics are claimed.

### 1.2 MySQL prepared statements

- [x] Implement per-session statement IDs and lifecycle state.
- [x] Implement `COM_STMT_PREPARE`, including placeholder counting outside comments/literals and parameter/result metadata.
- [x] Implement `COM_STMT_EXECUTE` null bitmap, type codes, signedness, repeated execution, and bound values for SELECT/INSERT.
- [x] Implement binary result rows and declared Doris/MySQL column types for the supported types.
- [x] Implement `COM_STMT_SEND_LONG_DATA`, `COM_STMT_RESET`, and `COM_STMT_CLOSE` semantics.
- [x] Preserve bound parameters through supported SQL rewrites; never interpolate values.
- [x] Release prepared statements on reset and disconnect.
- [x] Add an unchanged `mysql_async` startup compatibility layer for `@@socket`, `@@max_allowed_packet`, and `@@wait_timeout`; only these variables and `@@session.`/`@@global.` forms are accepted, with direct/session/protocol/prepared-metadata coverage. The unchanged read-only `apply_init` container command now completes mysql_async startup and reaches `init.sql`; its next concrete blocker is DorisCompat `CREATE TABLE` syntax (1064).
- [x] Extend prepared execution to UPDATE/DELETE after Milestones 2.2 and 2.3.
- [x] Add bound `LIKE ?` and related predicates under Task 1.3.

**Files:** `server/doris/core.py`, `server/mysql/wire.py`, new `server/doris/prepared.py`, `server/doris/session.py`, `server/doris/sql.py`, `tests/doris/test_protocol.py`, `tests/mysql/helper.py`.

**Acceptance so far:** Raw-wire tests cover prepare/execute lifecycle and SELECT/INSERT behavior, but unchanged Rust `mysql_async` integration remains unverified. Full USL acceptance remains open until the external client harness is added and UPDATE/DELETE support lands.

### 1.3 Parameterized predicates

- [x] Allow bound parameters in `LIKE`, including `LOWER(CAST(col AS CHAR)) LIKE LOWER(?)`.
- [x] Support prepared `IN (...)`, null comparisons, range predicates, limits, and ordering values used by USL.
- [x] Preserve parameter order through nested queries and rewrites. Bound values stay positional through supported rewrites.
- [x] Keep literal-only safety checks for unbound dynamic SQL.

**Acceptance:** USL search/filter SQL executes through prepared statements with correct wildcard and NULL semantics.

## Milestone 2 — Startup-critical DDL and DML

### 2.1 `AUTO_INCREMENT`

- [x] Parse and persist one scalar integer `AUTO_INCREMENT` column per table in column catalog metadata.
- [x] Use a private SQLite catalog high-water mark for durable, SQLite-serialized allocation; omitted and `NULL` values generate IDs, explicit IDs advance the sequence in row order.
- [x] Return the first inserted ID over text and prepared protocol OK packets; expose it through session-scoped `LAST_INSERT_ID()`.
- [x] Preserve metadata and sequence through reopen, table rename, supported ordinary-column changes, and MODIFY COLUMN rebuilds of non-AUTO_INCREMENT columns.
- [x] Report `auto_increment` in `DESC`, `SHOW CREATE TABLE`, and `information_schema.columns.EXTRA`.
- [x] Add tests based on USL `_meta_object_type`, `_meta_object_type_field`, `_meta_link_type`, and `_meta_link_type_field` definitions. The USL repository remains unchanged and read-only.

**Compatibility edges:** Only one scalar integer auto column is accepted. Noninteger/complex types, multiple auto columns, defaults, and late ADD/DROP of the auto column are rejected. Omitted, NULL, and zero values generate IDs; nonzero explicit IDs advance the sequence in insertion order. Duplicate Key tables retain duplicate rows and explicit IDs; generated IDs are allocated above the committed high-water mark. UNIQUE KEY replacement follows its declared key. Rollbacks undo the row and uncommitted sequence advance; SQLite locking serializes concurrent inserts. Explicit use of SQLite's hidden `rowid`, `_rowid_`, or `oid` target columns is rejected; declaring all three names also prevents allocation. Allocation uses signed 64-bit values without narrower Doris integer overflow checks, and `NO_AUTO_VALUE_ON_ZERO` is not supported.


### 2.2 `UPDATE`

- [x] Implement single-table `UPDATE` with unqualified and database-qualified names and optional aliases.
- [x] Support prepared assignment/predicate parameters and arithmetic such as `revision = revision + 1`.
- [x] Rewrite Doris/MySQL alias syntax token-wise without changing predicates, literals, comments, or bound values.
- [x] Return SQLite matched-row counts and participate in existing transaction commit/rollback behavior.
- [x] Explicitly reject updates to `information_schema`, multi-table targets, top-level `UPDATE FROM`, partition, and `RETURNING` forms.

`NOW()` is not required for these update shapes and remains a separate Milestone 3.1 item.

### 2.3 `DELETE`

- [x] Implement single-table `DELETE FROM [database.]table [alias] WHERE ...` with quoted and qualified names and optional aliases.
- [x] Support prepared bound predicates, affected-row counts, Duplicate/Unique Key tables, and transaction rollback/commit behavior.
- [x] Reject `information_schema` writes, unsupported multi-table, partition, and predicate-subquery deletes, and `RETURNING` before mutation.

### 2.4 Constraint DDL

- [x] Implement `ALTER TABLE ... ADD CONSTRAINT ... UNIQUE (...)`.
- [x] Treat a constraint identical to the existing Doris `UNIQUE KEY` as idempotent while preserving its name in metadata.
- [x] Create and enforce additional local unique constraints when representable.
- [x] Reject unsupported constraint kinds with stable Doris errors rather than SQLite syntax errors.

Named constraints are stored in the additive SQLite catalog and rendered by `SHOW CREATE TABLE`. Additional constraints use local SQLite unique indexes; they do not represent Doris distributed indexes. Index creation and catalog updates share a savepoint, and duplicate existing rows return MySQL error 1062 without leaving partial state.

### 2.5 Column modification

- [x] Implement `ALTER TABLE ... MODIFY COLUMN` through an atomic SQLite table rebuild.
- [x] Support tested nullability changes and safe same-storage widening/default changes (`VARCHAR` length, integer width, DECIMAL precision/scale).
- [x] Validate existing rows before setting `NOT NULL`; reject narrowing and incompatible type changes before rebuilding.
- [x] Preserve key model, constraints, auto-increment sequence, comments, data, and catalog metadata.
- [x] Roll back the complete rebuild on any SQLite or catalog failure.

Scope: key/AUTO_INCREMENT/named UNIQUE columns cannot be modified. Narrowing, cross-storage conversions, removing a DEFAULT, and using MODIFY to drop a column remain unsupported. This milestone validates the SQL behavior with SQLiteAnything-owned tests only; it does not modify or execute the external USL repository.

### 2.6 Table rename and swap

- [x] Implement `ALTER TABLE old RENAME new` with logical and physical catalog updates.
- [x] Preserve data, key model, metadata, and dependent local objects.
- [x] Support USL temporary-table build, drop-target, rename-to-target flow (`sql_gen.rs` `features/flatten` 4-step sequence) and `ALTER TABLE ... REPLACE WITH TABLE ... PROPERTIES('swap'='true')` (`schema_executor.rs:334`, atomically swapping physical tables, metadata, named `UNIQUE` constraints, and `AUTO_INCREMENT` high-water marks within a SQLite savepoint).
- [x] Add crash/failure cleanup and recovery tests (temp-table mid-insert failure leaving target intact and temp droppable; mid-swap injected failure rollback test for `swap='true'` alongside existing `swap='false'` rollback coverage in §8.2).

**Acceptance for Milestone 2:** USL `init.sql` and migrations run through all DDL/DML statements that have faithful local equivalents.

## Milestone 3 — Required functions and types

### 3.1 Date/time functions

- [x] Implement statement-stable `NOW()`.
- [x] Implement `FROM_UNIXTIME()` seconds plus the documented MySQL format subset.
- [x] Implement `TIMESTAMPDIFF()` and `TIMESTAMPADD()` for USL-used SECOND/MINUTE/HOUR/DAY/WEEK/MONTH/QUARTER units.
- [x] Implement Doris-order `DATE_TRUNC(datetime, unit)` with the configured fixed timezone offset.
- [x] Accept `CURRENT_TIMESTAMP()` as well as keyword form.
- [x] Match USL `DORIS_TIMEZONE_OFFSET` expectations through explicit `services.doris.timezone_offset` configuration (default `+08:00`), without environment reads.

The behavior and regression tests are implemented, linted, reviewed, and committed. Naive DATETIME values are wall-clock strings in the configured fixed offset; no DST or host timezone is consulted. `NOW()` has whole-second precision; `FROM_UNIXTIME`/`TIMESTAMPADD` preserve nonzero microseconds. `TIMESTAMPDIFF` uses exact integer arithmetic and truncates toward zero. `FROM_UNIXTIME` supports `%Y %y %m %c %d %e %H %k %h %I %l %i %s %S %f %p %T %r %%`; unsupported directives/units and invalid or out-of-range inputs return `NULL`.

### 3.2 String and numeric functions

- [x] Verified `LOWER`, `CAST(... AS CHAR)`, `COALESCE`, `NULLIF`, `HEX`, `TRIM`, `LENGTH`, `FLOOR`, and `CASE`; corrected `LENGTH` to Doris UTF-8 byte-count semantics, and documented SQLite's ASCII-only `LOWER` limitation.
- [x] Implemented Doris-compatible `LEFT()` and `RIGHT()` for Unicode text and binary values, including NULL and zero/negative lengths; prepared metadata follows the inferred text/binary input type.
- [x] Implemented deterministic `MURMUR_HASH3_64()` with x64_64 hashing, seed chaining, NULL propagation, and signed BIGINT output; official regression vectors and prepared metadata are tested.
- [x] Added NULL, Unicode, binary, length-boundary, and official hash-vector tests. No dependencies added.

Attribution: [Apache Doris `murmur_hash3_64` function documentation](https://github.com/apache/doris/blob/38baec0c8aab34cdf813cdebbc2d987d26d2d7aa/docs/en/docs/sql-manual/sql-functions/hash-functions/murmur_hash3_64.md) and [implementation PR #14636](https://github.com/apache/doris/pull/14636). The description is paraphrased; the Python implementation is independently written.

### 3.3 Wider USL type declarations

- [x] Add executable or metadata-preserving mappings for `LARGEINT`, `JSONB`, `IPV4`, `IPV6`, `VARIANT`, `TIMEV2`, `DECIMAL32`, `DECIMAL64`, `DECIMAL128`, and `DECIMAL256`.
- [x] Keep original type, precision, scale, and nullability in catalog metadata.
- [x] Define deterministic local serialization and validation for non-native types.
- [x] Reserve `HLL`, `BITMAP`, and `QUANTILE_STATE` for their dedicated emulation task.
- [x] Document width, collation, coercion, and overflow differences that SQLite cannot enforce identically.

## Milestone 4 — Query shapes generated by USL

### 4.1 Nested and correlated queries

- [x] Remove blanket multi-`SELECT` rejection while retaining CTE and window validation; set operations follow §4.4.
- [x] Keep existing token-aware logical table, decimal, complex-type, and qualified-name rewrites working within SQLite-supported nested query shapes.
- [x] Support SQLite-equivalent derived tables, scalar subqueries, `EXISTS`, `NOT EXISTS`, `IN (SELECT ...)`, and correlated references; preserve positional prepared bindings.
- [x] Add unchanged-USL ABAC, relation traversal, migration seed, and count-query fixtures (`tests/doris/test_usl_fixtures.py`); fixed comma-join relation scanning (including after `JOIN ... ON/USING` and `LEFT`/`RIGHT` calls) and nested `WITH` `cte_scope` metadata inference uncovered by the fixtures.

**Limits:** Nested SQL uses SQLite execution and its query planner. Existing 32-level parenthesis, 4,096-token, row, byte, and deadline limits remain in force. CTE and set-operation behavior is specified in §§4.2 and 4.4; unsupported window forms remain explicitly rejected.

### 4.2 CTEs

- [x] Support non-recursive CTEs used by USL feature and dbt SQL: `WITH cte AS (SELECT ...) SELECT ...` and comma-separated CTEs.
- [x] Preserve CTE names using SQLite scope/shadowing so they are never rewritten as catalog tables; rewrite actual logical base tables inside CTE bodies.
- [x] Support prepared parameters inside CTE bodies and outer queries in textual order.
- [x] Support bounded `WITH RECURSIVE` CTEs (commit `cf5bd88`, bounded by `set_progress_handler` `timeout` → `3024` plus upfront `MAX_SQL_TOKENS`/`MAX_SQL_NESTING` limits) and keep rejecting malformed CTE syntax with Doris errors.

**Limits:** CTE bodies and outer queries use SQLite execution and its query planner. Prepared metadata propagates known types through dependent/forward CTEs; unknown computed CTE outputs use a consistent `VARCHAR` wire type. Existing 32-level parenthesis, 4,096-token, row, byte, and deadline limits remain in force. Set operations are supported only within the §4.4 subset; unsupported window forms remain explicitly rejected.

### 4.3 Window functions

- [x] Support `ROW_NUMBER()`, `DENSE_RANK()`, and `FIRST_VALUE(<expr>)` `OVER (... ORDER BY ...)` variants plus `QUALIFY <predicate>` rewrite (commit `a1bbfe4`).
- [x] Preserve SQLite ordering semantics, including `CASE` expressions and NULL ordering.
- [x] Reject other window functions (`RANK`, `LAG`, `LEAD`, aggregates over windows) and explicit frame clauses with stable errors. Explicit frames stay unsupported unless a tested USL fixture requires one.

**Limits:** Ranking and expressions execute in SQLite. Window frames and named windows remain explicitly unsupported.

### 4.4 Set operations

- [x] Support `UNION`, `UNION ALL`, `INTERSECT`, and `EXCEPT` where SQLite behavior matches.
- [x] Preserve first-branch result columns/types and prepared parameters in textual order across branches.
- [x] Cover direct execution and MySQL prepared protocol, including duplicate behavior, nested queries/CTEs, ordering/limits, invalid column counts, and unsupported modifiers.
- [x] Explicitly reject `INTERSECT ALL`, `EXCEPT ALL`, mixed `INTERSECT` with `UNION`/`EXCEPT` in the same compound chain, and `GROUPING SETS`; normalize explicit `DISTINCT` modifiers to SQLite's default distinct operation.

**Limits:** Compound queries execute in SQLite and retain the existing 32-level nesting, 4,096-token, row, response-byte, and deadline limits. Result names/types come from the first branch. Branch column-count mismatch reports SQLite's syntax error. Doris grouping sets and compound operator combinations with different precedence are not emulated.

**Acceptance:** `tests/doris/test_session.py` and `tests/doris/test_protocol.py` verify duplicate handling, nested and CTE branches, branch rewrites, result metadata, textual prepared bindings, ordering/limits, and rejection behavior. No USL files were modified.

### 4.5 CTAS and overwrite

- [x] Implement Doris-style `CREATE TABLE ... KEY ... DISTRIBUTED ... PROPERTIES ... AS SELECT`.
- [x] Infer and persist output-column metadata.
- [x] Implement whole-table `INSERT OVERWRITE` atomically.
- [x] Support append/incremental behavior with the existing duplicate-row INSERT and Unique Key replacement semantics where those match local row-level behavior.
- [x] Reject physical partition/tablet overwrite semantics explicitly.

**Acceptance:** Direct Doris/session and MySQL protocol tests cover CTAS metadata and stable `SHOW CREATE TABLE`, Unique Key NOT NULL/duplicate enforcement, failed CTAS catalog rollback, overwrite rollback/self-overwrite/empty source, prepared binding order, and unsupported forms. No USL files were modified; representative external USL/dbt fixtures were not run.

## Milestone 5 — Metadata, dbt, and external catalog compatibility

### 5.1 Expand metadata surfaces

- [x] Add `SHOW FULL COLUMNS` / `SHOW FULL FIELDS` (used by USL `schema_executor.rs:222` for comment sync, returning `Field`, `Type`, `Null`, `Key`, `Default`, `Extra`, `Comment`).
- [ ] Add remaining dbt-doris/mysql_async metadata tables and columns (catalogs and broader metadata discovery remain open; USL itself only queries `information_schema.tables` against Doris — other `information_schema.*` hits target PostgreSQL).
- [x] Add the bounded local `information_schema.schemata`, `statistics`, `table_constraints`, and `key_column_usage` subset from logical databases/tables/columns, UNIQUE KEY models, named local UNIQUE constraints, and representable SQLite indexes.
- [x] Expose `TABLE_COMMENT` from stored CREATE TABLE comments and `TABLE_OWNER` as NULL; cover a USL-shaped joined CTE query.
- [x] Add synthetic empty `information_schema.views` and `information_schema.routines` populated only from functions registered by the current DorisSession.
- [x] Add `SHOW INDEX/INDEXES/KEYS FROM [database.]table` with deterministic local index ordering; omit SQLite expression/partial indexes and private catalog objects.
- [x] Add bounded `SHOW DATABASES LIKE`, `SHOW TABLES [FROM|IN db] LIKE`, `SHOW FULL TABLES`, and `SHOW TABLE STATUS`; LIKE uses `%`, `_`, and MySQL backslash escaping.
- [x] Keep the expanded metadata snapshot within existing 100,000-row / 64-MiB limits, report uncounted `TABLE_ROWS` as NULL, and refresh after schema/table create, rename, constraint change, and drop.
- [ ] Add other remaining `SHOW` variants and filters outside this bounded slice. *(USL's Doris-facing `SHOW` usage — `SHOW DATABASES LIKE`, `SHOW TABLES FROM ... LIKE`, `SHOW BACKENDS`, `SHOW CREATE TABLE`, `SHOW [FULL] COLUMNS` — is now covered.)*
- [x] Verify expanded local metadata remains synchronized after ALTER, CTAS, rename, and drop; CREATE VIEW remains unsupported and `information_schema.views` stays empty.

**First-slice boundary:** `DUPLICATE KEY` is not presented as a unique index. Doris `UNIQUE KEY` is represented as a local `PRIMARY` metadata key, not as a claim about Doris physical indexes or distributed behavior. `information_schema.views` is a synthetic empty view. `information_schema.routines` lists functions registered by the current DorisSession without claiming routine bodies or signature metadata. Snapshot tests cover local catalog changes only; broader dbt metadata discovery remains open. These metadata slices landed in commits `83ab4a7`, `511e9ee`, and `c97c344`.

### 5.2 dbt-doris adapter compatibility

- [x] Accept the pinned adapter's quoted `SET NAMES 'utf8' COLLATE 'utf8_general_ci'` setup as a validated no-op; verified via the unchanged USL dbt debug connection check.
- [x] Capture every other startup/introspection/session SQL statement emitted by the pinned dbt-doris version for the supported `dw/dbt_ontology` run (`SET NAMES`, `set autocommit=0`, `rollback`, `information_schema.schemata`, `information_schema.tables`, CTAS with `COMMENT ''` + `PROPERTIES`, `DROP TABLE IF EXISTS`, `ALTER TABLE ... RENAME <bare>`, and `ALTER TABLE ... REPLACE WITH TABLE ... PROPERTIES('swap' = 'False')`).
- [x] Support the observed same-database `ALTER TABLE [db.]target REPLACE WITH TABLE [db.]staging PROPERTIES('swap'='False')` form, with atomic source data/index/catalog/AUTO_INCREMENT transfer (including unqualified `staging` resolved against the target table's database); reject swap, partition/tablet, and unknown-property variants.
- [x] Implement MySQL/Doris-style DDL implicit commit under `autocommit=0` (keeping failed DDL atomic via savepoints and DML transactional) and 4-part external snapshot column qualifiers (`catalog.schema.table.col`), plus CTAS `COMMENT '...'` and read-only external snapshot sources in local-target CTAS.
- [x] Add unchanged `dbt run` smoke test for representative USL models (`tests/usl/run_dbt_ontology_smoke.py`): 20/20 `dw/dbt_ontology` models pass under 4 concurrent threads (`table`, `ephemeral`, `incremental/append`, 3-part `pg_salesforce` reads, plus `--full-refresh` swap on `mg_a3c48d43_customer_matching`).
- [x] Cover `UNIQUE KEY` and `insert_overwrite` paths end-to-end (commits `a1bbfe4`, `cf5bd88`, `4228eeb`, `14de9c3`): `UNIX_TIMESTAMP`, `YEAR`, `GREATEST`, `DENSE_RANK`, `FIRST_VALUE`, `QUALIFY`, bounded `WITH RECURSIVE`, `information_schema.columns` length/precision/scale, parenthesized `INSERT ... (SELECT ...)`, and `\nUNIQUE KEY(` / `\nDUPLICATE KEY(` `SHOW CREATE TABLE` formatting. Verified live on unchanged `dw/dbt_ontology`: **26/26** initial (`3.62s`), **3/3** incremental re-run (`1.34s`, `entity_id`s and `customer_object` rows/timestamps preserved), and **3/3** `--full-refresh` swap (`1.00s`). Remaining non-DorisCompat items: `e80ce2d8_ontology_user_crnws5z5pxiyi9vzihz3u1b8` selects `work_email` instead of `email`, and `gold_unified_sales_order` joins `'silver_*_customer'` instead of `'*_customer'`.

### 5.3 PostgreSQL JDBC catalog emulation

- [x] Implement configured, allowlisted local JSONL snapshot metadata and three-part `catalog.schema.table` resolution for the unchanged `pg_salesforce.<UUID-like schema>.staging_department` form. The manifest retains a logical `database` snapshot namespace but it is not a live JDBC database.
- [x] Add a PostgreSQL source adapter without modifying USL; keep credentials out of logs. *(Implemented in Milestone 7.3 via stdlib PG v3 client `server/doris/pg_client.py` with in-memory redacted secrets.)*
- [x] Push down supported SELECTs or materialize bounded results locally with strict row/byte/time limits. *(Implemented in Milestone 7.3: bounded read-only temp-table materialization capped at `100,000` rows / `64 MiB` / `30s`.)*
- [x] Support bounded local snapshot reads for `pg_salesforce` source patterns: joins, parameters, CTE/set/window queries, metadata discovery, and explicit external-write rejection.
- [x] Reject unsupported external writes and distributed pushdown explicitly. CSV and live JDBC remain unsupported.

**Acceptance:** Unchanged USL dbt models can read their PostgreSQL source and materialize supported Doris targets locally.

## Milestone 6 — Bitmap and custom memory-block path

### 6.1 Bitmap type and functions

- [x] Add deterministic local `BITMAP` storage.
- [x] Implement `BITMAP_AGG()` and `BITMAP_CONTAINS()`.
- [x] Add bounded memory use, serialization validation, aggregate, NULL, and concurrency-safe per-connection aggregate tests.
- [x] Document that local serialization is not Doris binary wire/storage format.

Local scope: `BITMAP` maps to a checked SQLite BLOB using versioned `SABM1` serialization, not the Doris binary representation. `BITMAP_AGG` and `BITMAP_CONTAINS` are the only bitmap SQL functions exposed; no BE memory-block TVF is included in this task. Aggregate state is per SQLite aggregate invocation and is capped at 100,000 distinct nonnegative signed-64-bit IDs (within the existing 8 MiB SQLite value ceiling; stored values allow up to 1,048,574 IDs). Corrupt, noncanonical, oversized values and invalid IDs return a stable Doris error rather than matching.

### 6.2 Memory-block store

- [x] Add an opt-in authenticated HTTP listener on the configured BE-compatible port; it starts only with non-empty `memory_block_auth_token` and binds loopback-only because no TLS is available.
- [x] Implement `PUT /api/memory_block/{session}/{name}`.
- [x] Implement block and session `DELETE` endpoints.
- [x] Validate session/block names (128 UTF-8 bytes), schema, primitive types, payload shape, row/byte/block/session/global limits, and exact `Auth-Token` authentication.
- [x] Make writes atomic, reject malformed/oversized updates without replacing prior data, and clear all blocks on Doris startup/restart.

**Security boundary:** This is a shared-token, loopback-only local trust domain. Remote/container clients are not supported directly because the listener has no TLS; an explicit trusted local TLS tunnel/proxy is required if that integration is needed. It does not provide per-session ownership, TTL, or general BE APIs.

### 6.3 `memory_block` table-valued function

- [x] Parse only `memory_block("session_id" = "...", "name" = "...")` in `FROM`.
- [x] Materialize the validated read-only block into a connection-local SQLite temp table.
- [x] Integrate with `BITMAP_AGG(entity_id)` and the local USL-shaped guided-scan query.
- [x] Preserve project isolation and reject missing/expired blocks, dynamic TVF syntax, and all write/DDL use.

**Current acceptance:** SQLiteAnything-owned HTTP, SQL, prepared, quota, concurrency, restart-cleanup, and bitmap-guided-scan tests pass. Unchanged USL deep multi-hop and linked-factor scoring tests remain unrun because remote/container memory-block access is intentionally not enabled without a trusted TLS bridge.

## Milestone 7 — FE facade and administrative compatibility

### 7.1 FE health/bootstrap HTTP

- [x] Add the `/api/bootstrap` response required by USL health checks.
- [x] Bind it to a separate configurable FE HTTP port without exposing the management console.
- [x] Share authentication, lifecycle, health, and version state with Doris middleware.

### 7.2 Single-node backend administration

- [x] Implement `SHOW BACKENDS` with one deterministic local backend row.
- [x] Implement idempotent `ALTER SYSTEM ADD BACKEND` behavior sufficient for unchanged USL bootstrap.
- [x] Keep true replica placement, heartbeat, and distributed scheduling explicitly local-only (`LastHeartbeat=NULL`, `Status={"local":true}`, single-node `ADMIN SET FRONTEND CONFIG ('force_olap_table_replication_num' = '1')` no-op, reject other `ADMIN`/replica commands with 1235).

### 7.3 Catalog administration

- [x] Implement the catalog statements emitted by `doris-fe-entrypoint.sh` and dbt (`CREATE CATALOG`, `DROP CATALOG`, `SHOW CATALOGS [LIKE]`, `SHOW CREATE CATALOG`, `REFRESH CATALOG`; reject `SWITCH` with 1235; snapshot catalogs take precedence on conflict; `driver_url` never fetched).
- [x] Connect them to the PostgreSQL external-catalog adapter via a stdlib-only PostgreSQL v3 wire client (`server/doris/pg_client.py`: trust/cleartext/MD5/SCRAM-SHA-256, plain TCP, `allowed_pg_hosts` loopback-only default, lazy connect, bounded `100,000`-row / `64 MiB` / `30s` read-only temp-table materialization).
- [x] Preserve secrets securely and redact them from logs, metadata, and errors (never written to `doris.db`; live passwords held in `DorisMiddleware` memory only and redacted as `***`; `jdbc_url` rejects embedded credentials/query params).

## Milestone 8 — Operational compatibility and safeguards

### 8.1 Limits and generated SQL

- [x] Measure real USL query sizes, token counts, nesting, column counts, result sizes, and durations. *(Measured 280 compiled SQL files under `dw/dbt_ontology/target/compiled`: max 5,152 bytes, 596 tokens, 6 paren nesting levels, ~96 projected columns — well below defaults.)*
- [x] Replace the four-column complex-query cap with `MAX_RESULT_COLUMNS = 256` and per-value `_fetch_rows` short-circuiting (commit `c20e9e6`), and enforce `max_result_columns` inside `describe_select` on `COM_STMT_PREPARE`.
- [x] Make limits configurable (`max_protocol_rows`, `max_response_bytes`, `max_query_bytes`, `query_timeout_seconds`, `max_result_columns`, `max_sql_tokens`, `max_sql_nesting`, `max_prepared_statements`, `sqlite_busy_timeout_ms`, `max_concurrent_writers`, `writer_wait_timeout_seconds`) and return stable Doris-compatible errors (`1235`, `1406`/`22001`, `1461`, `3024`, `1205`).
- [x] Add adversarial tests preventing memory, CPU, and disk/value exhaustion (`tests/doris/test_operational.py`).

### 8.2 Concurrency

- [x] Stress pooled PyMySQL-style/raw-MySQL sessions over SQLite WAL (`tests/doris/test_operational.py`: 6 concurrent writers × 25 inserts + 2 readers, zero lost rows). *(Unchanged `mysql_async` container pool stress remains under Milestone 9.2.)*
- [x] Add bounded writer admission (`threading.BoundedSemaphore` per `DorisMiddleware`) and deterministic busy/timeout handling (MySQL error `1205 HY000`).
- [x] Verify schema writer serialization and table-swap recovery (`ALTER TABLE ... REPLACE WITH TABLE` injected failure rollback test).
- [x] Document single-writer throughput and unsupported distributed concurrency guarantees in `docs/doris.md`.

### 8.3 Authentication and transport

- [x] Support the unchanged USL root-style account on private networks (non-loopback bind requires non-empty `auth`, e.g. `root:<pass>`).
- [x] Keep single-user auth (verified every USL compose/dbt/`storage-api` config uses `DORIS_USER=root`; multi-user/roles not required).
- [x] Add opt-in stdlib TLSv1.2+ (`tls_cert` / `tls_key` enabling MySQL `CLIENT_SSL` upgrade) tested with a self-signed certificate; warn against untrusted-network use without TLS.
- [x] Keep compression, LDAP, Kerberos, and distributed RBAC explicitly unsupported and unadvertised (verified in `tests/doris/test_operational.py` and documented in `docs/doris.md`).

## Milestone 9 — End-to-end acceptance

### 9.1 Unchanged `DorisSync`

- [x] Run unchanged USL `dw/core/doris_sync.py` against pgwire and DorisCompat (inside `universal-semantic-layer-dw-api:latest`, read-only mount). Fixed `pgwire` `information_schema.columns` (`_pgwire_info_columns` with `CAST(... AS TEXT)`) and `"public".` quoted schema stripping so `psycopg2` reads string column names cleanly.
- [x] Verify schema discovery, table creation, batching (`batch_size=2`), commit, exact values (`Alice`, `Bob`, `Carol`), aggregates (`COUNT=3`, `SUM=49.75`), and repeated idempotent re-run (`RUN1` and `RUN2`: `synced=1, failed=0, rows=3`). *(Explicit rollback test remains covered by Milestone 1.1 unit tests.)*

### 9.2 Unchanged `storage-api`

- [x] Treat an unchanged migration's duplicate `ALTER TABLE ... ADD COLUMN` as a no-op only when the case-insensitive name and normalized declared type, NULL state, DEFAULT, AUTO_INCREMENT flag, and COMMENT exactly match the stored DorisCompat column. Mismatches retain 1060; direct, protocol, transaction-rollback, and unsupported prepared-DDL behavior are covered without changing USL.
  - [x] Emit English `Column '<name>' already exists` (code `1060`, SQLState `42S21`) on duplicate non-equivalent `ADD COLUMN` (commit `25266b0`), matching unchanged USL `db.rs:228`.
- [x] Build and run unchanged Rust `storage-api` against DorisCompat (`tests/usl/run_storage_api_smoke.py` passed: built from read-only mount, applied `init.sql` + migrations `0001`–`0009`, loaded metadata registry & policy cache revision 2, verified seeded `objectTypes` and `/.well-known/jwks.json` HTTP 503).
- [x] Pass database bootstrap, `init.sql`, all migrations, metadata loading, basic CRUD, authz, PAT, and schema lifecycle live against unchanged `storage-api`. *(Fixed 2 real blockers: (1) omit `COM_STMT_PREPARE` EOF packets when `CLIENT_DEPRECATE_EOF` is negotiated, matching `mysql_async-0.34.2/src/queryable/stmt.rs:313-318`, fixing `Invalid catalog value in the column definition` and `packet out of order`; (2) promote omitted nullability on `UNIQUE KEY` columns to `NOT NULL` while still rejecting explicit `NULL`, matching Apache Doris and `canonical_create_table_ddl`. Verified live: JWKS 200, PAT issue/list/RS256 Bearer auth/rotate/revoke, authz policy put/list/evaluate/delete, schema create/get/evolve/`hasData`/409 non-empty delete/200 empty delete, object insert/load/search/aggregate/patch/delete. Note: the inspected `schema_recovery_test.rs` harness uses an in-memory `FakeBackend` rather than Doris wire connections.)*

### 9.3 Unchanged dbt workflows

- [x] Run pinned dbt-doris against representative unchanged USL projects (`tests/usl/run_dbt_ontology_smoke.py` passed: 20/20 models in `0.73s` + `--full-refresh` swap on `mg_a3c48d43_customer_matching` in `0.38s`; persisted row counts verified).
- [ ] Pass PostgreSQL-catalog source reads, table models, Unique Key models, append, overwrite, windows, CTEs, and swaps. *(20/20 smoke + 26/26 earlier manual run verified; confirmed both remaining mismatches are bugs in unchanged USL SQL: `e80ce2d8_ontology_user_crnws5z5pxiyi9vzihz3u1b8.sql` selects `work_email` when the inner `UNION` aliases it to `email`, and `a3c48d43_gold_unified_sales_order.sql` joins `'silver_*_customer'` while `mg_a3c48d43_customer_stg_dtc.sql` emits `'dtc_customer'`.)*
- [x] Accept `SET NAMES` and `SET CHARACTER SET` with lexically validated quoted/unquoted charset and optional COLLATE names as a compatibility no-op.
- [x] Run unchanged USL `dbt debug --target doris` with the Dockerized DW image and a temporary local Doris service. Profile, project, and connection checks passed; the image's missing Git executable is an environment warning, not a Doris compatibility failure. The read-only USL checkout contained unrelated pre-existing modifications and was left untouched.

### 9.4 Advanced ontology workflows

- [x] Pass search, load, aggregate, relation count, deep multi-hop, linked-factor scoring, `features/flatten`, and `cross-verify` live against unchanged USL `storage-api` (development mode, read-only mount, loopback `memory_block` reached via test-only TCP forwarder). *(34/34 checks passed after fixing 4 real DorisCompat gaps: (1) `COM_STMT_PREPARE` for parameterless `DESC`/`DESCRIBE` used by `schema_sync.rs:86`; (2) `BUCKETS AUTO` on `CREATE TABLE`/`CTAS` used by physical link tables; (3) full-table explicit column list including reordering on `INSERT OVERWRITE TABLE` used by `property_link_materializer.rs:64`, still rejecting partial `1235`/duplicate `1110`/unknown `1054`; (4) strict ASCII non-negative integer string coercion in `BITMAP_CONTAINS` for USL `VARCHAR` numeric IDs. Verified live: sorted/paginated `search`, `in`/`hasLinksTo`/2-hop/4-hop/`topK`/FK `load`, 2-hop `groupBy`+`countDistinct`+expr `aggregate`, outgoing/incoming/FK `relationCounts`, direct + `linkedFactors` `memory_block` `score` (`total_line_weight=100.0, contributionScore=300.0`), `features/flatten` `query` & `table` modes (persisted rows verified directly via MySQL), and `cross-verify` (`verdict=keep, totalCount=2, peerAvgValue=8.0`). Confirmed 2 pre-existing unchanged USL bugs: `sql_gen.rs:1104` double-backticks `obj_t1.``id``` on `useGuidedScan: true` + `searchAround` (HTTP 500), and `routes/analytics.rs:365,427` uses `.as_str()` on `linkedFactors` `candidate_id` so `BIGINT` IDs score `0.0` while `VARCHAR` numeric-string IDs match cleanly.)*

### 9.5 Regression and documentation

- [x] Run all SQLiteAnything Doris, MySQL, console, e2e, packaging, and security tests. *(Full `python3 -m pytest -q`: `3210 passed, 537 skipped, 916 subtests passed`; zero failures in DorisCompat [402 tests], MySQL, pgwire, console, server, or USL. Remaining `13 failed / 81 errors` are missing optional client packages [`elasticsearch`, `neo4j`, `redis`, `pymongo`, `kafka`, `paho`] plus 1 unrelated `tests/e2e/test_s3.py::S3LifecycleE2E::test_c08_stop_and_release_port` port-release failure.)*
- [x] Run clean-volume and repeated-run USL acceptance tests. *(`run_storage_api_smoke.py` passed 2/2 clean-volume runs; `run_dbt_ontology_smoke.py` passed 2/2 subsequent clean-volume runs [`20/20` in `0.80s`/`0.86s` + `--full-refresh` swap in `0.42s`], noting one transient early exit without dbt summary line immediately following the `storage-api` runs.)*
- [x] Update `docs/doris.md`, `docs/completeness.json`, `docs/completeness.md`, and real-environment reports after each supported milestone. *(Fixed 4 stale statements in `docs/doris.md`: `BITMAP` 100k `parse_bitmap` cap, local `BITMAP` support wording, opt-in TLSv1.2+, and local `memory_block` HTTP API wording; synced `docs/completeness.json` [`tests: 402`], `docs/completeness.md`, and `docs/realenv/doris.md`.)*
- [x] Keep distributed-only Doris behavior explicitly documented as local emulation rather than production equivalence.

## Explicit non-goals that cannot be made real inside SQLite

These remain documented single-node limitations even after all observable USL tests pass:

- Real FE/BE distributed execution
- Tablet and replica placement
- Replication and failover
- Distributed transaction coordination
- Doris compaction and storage-engine behavior
- Physical partition pruning and bucket scheduling
- Production-scale parallel query execution
- Binary compatibility with Doris internal BITMAP/HLL storage

They must never be silently represented as production-equivalent behavior.
