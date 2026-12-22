# Doris Unique Key Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Add local Apache Doris `UNIQUE KEY` table support with atomic full-row replacement on `INSERT`, while preserving existing `DUPLICATE KEY` behavior.

**Architecture:** Store the logical key model (`DUPLICATE` or `UNIQUE`) in the Doris catalog. Create SQLite physical tables for Unique Key models with a `UNIQUE` constraint over the key columns, then rewrite only the leading operation of inserts into those tables from `INSERT` to SQLite `INSERT OR REPLACE`. Existing catalog rows migrate additively to `DUPLICATE`, so old databases and existing duplicate rows remain unchanged.

**Tech Stack:** Python 3.11+, standard-library `sqlite3`, existing MySQL text-protocol adapter, `unittest`, Ruff.

---

## Scope and compatibility contract

A `UNIQUE KEY` table supports scalar, declared `NOT NULL` key columns and both single-column and composite keys. A normal `INSERT` replaces the entire existing row whose key matches. Omitting a non-key column in a later insert applies that column's SQLite default or `NULL`; it never preserves the previous value.

This plan deliberately does **not** implement Doris partial updates, sequence columns, delete signs, Aggregate Key, key-model changes after creation, `REPLACE INTO`, `INSERT IGNORE`, or `ON DUPLICATE KEY UPDATE`. `UPDATE` and `DELETE` statement support are separate work.

USL's `ontology-storage` service will still require later work for `UPDATE`/`DELETE` statements and its advanced `memory_block` HTTP API. This feature removes the earliest schema blocker: its metadata tables use `UNIQUE KEY`.

### Task 1: Add failing catalog-migration tests

**Files:**
- Modify: `tests/doris/test_catalog.py`
- Modify: `server/doris/catalog.py`

**Step 1: Write failing tests for new and existing catalog metadata**

Add `key_model` to the expected table metadata assertions. Add these tests to `CatalogTest`:

```python
def test_new_catalog_records_key_model(self) -> None:
    self.catalog.create_database("analytics")
    self.catalog.register_table(
        "analytics", "items",
        [{"name": "id", "type": "INT", "nullable": False, "default": None}],
        ["id"], "ddl", key_model="UNIQUE")

    record = self.catalog.table("analytics", "items")
    assert record is not None
    self.assertEqual(record["key_model"], "UNIQUE")


def test_existing_catalog_migrates_to_duplicate_key_model(self) -> None:
    self.conn.execute("DROP TABLE _doris_catalog_tables")
    self.conn.execute(
        "CREATE TABLE _doris_catalog_tables ("
        "database_name TEXT NOT NULL, name TEXT NOT NULL, physical TEXT NOT NULL UNIQUE, "
        "columns_json TEXT NOT NULL, key_columns_json TEXT NOT NULL, create_sql TEXT NOT NULL, "
        "PRIMARY KEY(database_name, name))")
    self.conn.execute("INSERT INTO _doris_catalog_databases(name) VALUES ('analytics')")
    self.conn.execute(
        "INSERT INTO _doris_catalog_tables "
        "(database_name, name, physical, columns_json, key_columns_json, create_sql) "
        "VALUES ('analytics', 'items', '_doris_t_old', '[]', '[\"id\"]', 'ddl')")

    migrated = Catalog(self.conn).table("analytics", "items")
    assert migrated is not None
    self.assertEqual(migrated["key_model"], "DUPLICATE")
```

Add a corruption test that directly changes `key_model` to an unknown value and asserts `CatalogError` when reading the table.

**Step 2: Run the tests to verify they fail**

Run:

```bash
python -m unittest tests.doris.test_catalog -v
```

Expected: failures because `register_table()` does not accept `key_model`, the schema lacks the column, and decoded metadata lacks `key_model`.

**Step 3: Extend catalog metadata and perform additive migration**

In `server/doris/catalog.py`:

1. Add `key_model: str` to `TableMetadata`.
2. Create `_doris_catalog_tables` with `key_model TEXT NOT NULL DEFAULT 'DUPLICATE'` for new databases.
3. Immediately after creation, use `PRAGMA table_info(_doris_catalog_tables)` to check whether `key_model` exists. If not, run exactly:

```python
self.conn.execute(
    "ALTER TABLE _doris_catalog_tables "
    "ADD COLUMN key_model TEXT NOT NULL DEFAULT 'DUPLICATE'")
```

4. Change `register_table()` to require `key_model: str` as a keyword-only argument. Insert it into the catalog row.
5. Add `key_model` to every catalog table `SELECT`, `update_table()` argument, and `UPDATE`.
6. In `_decode_table()`, accept only `"DUPLICATE"` and `"UNIQUE"`; otherwise raise `CatalogError("表目录元数据损坏：键模型错误")`.
7. Default existing call sites to `key_model="DUPLICATE"` only where they intentionally create an existing Duplicate Key table.

Do not infer the model from `create_sql`. The catalog becomes the authoritative value after migration.

**Step 4: Run catalog tests**

Run:

```bash
python -m unittest tests.doris.test_catalog -v
```

Expected: all catalog tests pass.

**Step 5: Commit**

```bash
git add server/doris/catalog.py tests/doris/test_catalog.py
git commit -m "feat: store Doris key models in catalog"
```

### Task 2: Parse and create Unique Key tables

**Files:**
- Modify: `tests/doris/test_ddl.py`
- Modify: `server/doris/sql.py`
- Modify: `server/doris/catalog.py`

**Step 1: Write failing DDL tests**

Add tests covering:

```python
def test_unique_key_creates_sqlite_unique_constraint(self) -> None:
    self.session.execute(
        "CREATE TABLE settings (tenant_id INT NOT NULL, name VARCHAR(20) NOT NULL, "
        "value VARCHAR(20)) UNIQUE KEY(tenant_id, name)")
    record = self.session.catalog.table("analytics", "settings")
    assert record is not None
    self.assertEqual(record["key_model"], "UNIQUE")
    indexes = self.conn.execute(
        f"PRAGMA index_list('{record['physical']}')").fetchall()
    self.assertTrue(any(index[2] for index in indexes))


def test_unique_key_rejects_nullable_and_complex_key_columns(self) -> None:
    for statement in (
        "CREATE TABLE nullable_key (id INT, value VARCHAR(20)) UNIQUE KEY(id)",
        "CREATE TABLE complex_key (id ARRAY<INT> NOT NULL) UNIQUE KEY(id)",
    ):
        with self.subTest(statement=statement):
            with self.assertRaises(DorisError) as raised:
                self.session.execute(statement)
            self.assertEqual(raised.exception.code, 1235)
```

Also add a test that repeated columns in `UNIQUE KEY(id, id)` are rejected and a test that `SHOW CREATE TABLE` preserves `UNIQUE KEY` after an `ALTER TABLE ... RENAME COLUMN`.

**Step 2: Run tests to verify they fail**

Run:

```bash
python -m unittest tests.doris.test_ddl -v
```

Expected: `UNIQUE KEY` table creation fails with the current unsupported-model error.

**Step 3: Return a key model from the CREATE-tail parser**

Change `_parse_create_tail()` to return `(key_model, key_columns, remaining_tail)`.

- Permit only `DUPLICATE` and `UNIQUE`.
- Keep `AGGREGATE` and `PRIMARY` unsupported with code `1235`.
- Reject an empty key list or repeated key column names with code `1064`.
- Update the error messages to refer to the actual selected model rather than always saying Duplicate Key.

Update `_create_table()` to:

1. Receive `key_model`.
2. Validate all declared key columns exist and are scalar.
3. For `UNIQUE`, reject every key column whose metadata has `nullable=True` with code `1235`.
4. Register the table with the model.
5. Build `definitions_sql` from parsed column definitions. For `UNIQUE`, append this SQLite table constraint:

```python
"UNIQUE (" + ", ".join(_quote(name) for name in key_columns) + ")"
```

Then execute one `CREATE TABLE` statement inside the existing savepoint.

Change `_render_create_sql()` to accept `key_model` and emit `f"{key_model} KEY (...)"`. Pass `record["key_model"]` from `_alter_table()` so column renames preserve the model.

**Step 4: Run the DDL tests**

Run:

```bash
python -m unittest tests.doris.test_ddl -v
```

Expected: all DDL tests pass.

**Step 5: Commit**

```bash
git add server/doris/sql.py server/doris/catalog.py tests/doris/test_ddl.py
git commit -m "feat: create Doris unique key tables"
```

### Task 3: Apply full-row replacement to Unique Key inserts

**Files:**
- Modify: `tests/doris/test_session.py`
- Modify: `server/doris/sql.py`

**Step 1: Write failing session tests**

Add a focused test for each supported write shape:

```python
def test_unique_key_insert_replaces_entire_row(self) -> None:
    self.session.execute("CREATE DATABASE analytics")
    self.session.execute("USE analytics")
    self.session.execute(
        "CREATE TABLE items (id INT NOT NULL, label VARCHAR(20), rank INT DEFAULT 7) "
        "UNIQUE KEY(id)")
    self.session.execute("INSERT INTO items VALUES (1, 'first', 3)")
    self.session.execute("INSERT INTO items (id, label) VALUES (1, 'second')")

    self.assertEqual(
        self.session.execute("SELECT id, label, rank FROM items").rows,
        [(1, "second", 7)])


def test_unique_key_composite_and_multirow_insert_last_row_wins(self) -> None:
    self.session.execute("CREATE DATABASE analytics")
    self.session.execute("USE analytics")
    self.session.execute(
        "CREATE TABLE items (tenant INT NOT NULL, name VARCHAR(20) NOT NULL, value INT) "
        "UNIQUE KEY(tenant, name)")
    self.session.execute(
        "INSERT INTO items VALUES (1, 'a', 1), (1, 'a', 2), (2, 'a', 3)")

    self.assertEqual(
        self.session.execute("SELECT tenant, name, value FROM items ORDER BY tenant").rows,
        [(1, "a", 2), (2, "a", 3)])
```

Add an `INSERT INTO destination SELECT ... FROM source` test using a Unique Key destination. Retain and run the existing Duplicate Key duplicate-row test as the non-regression control.

**Step 2: Run tests to verify they fail**

Run:

```bash
python -m unittest tests.doris.test_session -v
```

Expected: duplicate-key constraint errors or duplicate rows, because inserts are currently left as normal SQLite `INSERT` statements.

**Step 3: Add a target-aware leading INSERT rewrite**

In `server/doris/sql.py`, add a small helper used only by `_execute_sqlite()` for statements whose `first_keyword(statement) == "INSERT"`:

```python
def _rewrite_unique_key_insert(session: DorisSession, statement: str) -> str:
    # Parse only `INSERT INTO [database.]table` using existing token and
    # identifier helpers. Return unchanged SQL for Duplicate Key tables.
```

The helper must:

1. Find the initial `INSERT` and required `INTO` token using `_tokens()`.
2. Parse the target with `_read_qualified_identifier()` and resolve the database through `_selected_database()`.
3. Resolve the table record with `session.table_record()`; report an unknown table using the same code/message convention as `_rewrite_table_references()`.
4. Reject writes to `information_schema`.
5. If `record["key_model"] == "UNIQUE"`, replace only the source span for the initial `INSERT` keyword with `INSERT OR REPLACE` via `_apply_replacements()`.
6. Return unchanged SQL for `DUPLICATE`.

Call it before `_rewrite_table_references()`. Do not use a regex that might modify comments, literals, or another `INSERT` later in the statement. Do not accept unsupported forms such as `INSERT IGNORE`, `REPLACE INTO`, or `ON DUPLICATE KEY UPDATE`; existing parsing must keep rejecting them.

**Step 4: Run session tests**

Run:

```bash
python -m unittest tests.doris.test_session -v
```

Expected: all session tests pass.

**Step 5: Commit**

```bash
git add server/doris/sql.py tests/doris/test_session.py
git commit -m "feat: upsert Doris unique key inserts"
```

### Task 4: Verify persistence, protocol behavior, and concurrent writes

**Files:**
- Modify: `tests/doris/test_session.py`
- Modify: `tests/doris/test_protocol.py`

**Step 1: Write failing persistence and protocol tests**

Add a file-backed session test:

1. Create a temporary `doris.db`.
2. Create one Unique Key table and insert the same key twice.
3. Close the first session.
4. Open a new `DorisSession` for the same file.
5. Assert that `record["key_model"] == "UNIQUE"` and one replacement row persists.

Add a MySQL-protocol test using the existing `DorisServer` and `MyClient` helper:

```python
client.query("CREATE DATABASE analytics")
client.query("USE analytics")
client.query(
    "CREATE TABLE settings (id BIGINT NOT NULL, value VARCHAR(20)) UNIQUE KEY(id)")
client.query("INSERT INTO settings VALUES (1, 'old'), (1, 'new')")
result = client.query("SELECT id, value FROM settings")
self.assertEqual(result.rows, [["1", "new"]])
```

Add a two-connection concurrency test using a temporary WAL database. Each session must issue a full-row insert for the same key. Assert that there is exactly one final row and its values exactly equal one submitted row.

**Step 2: Run tests to verify they fail**

Run:

```bash
python -m unittest tests.doris.test_session tests.doris.test_protocol -v
```

Expected: failures until the catalog model and insert rewrite are complete.

**Step 3: Implement only fixes surfaced by the tests**

If the persistence test exposes a missing `key_model` select/update path, fix that path in `server/doris/catalog.py`. If concurrency exposes SQLite lock timing, configure the test sessions with the same WAL and `PRAGMA busy_timeout` setup used by `DorisHandler._open_session()`; do not introduce new retry behavior unless a deterministic failure proves it is required.

**Step 4: Run persistence and protocol tests**

Run:

```bash
python -m unittest tests.doris.test_session tests.doris.test_protocol -v
```

Expected: all tests pass.

**Step 5: Commit**

```bash
git add tests/doris/test_session.py tests/doris/test_protocol.py server/doris/catalog.py
git commit -m "test: cover Doris unique key persistence"
```

### Task 5: Add a USL-representative compatibility test and document the feature

**Files:**
- Modify: `tests/doris/test_ddl.py`
- Modify: `docs/doris.md`
- Modify: `docs/completeness.json`
- Modify: `docs/completeness.md`

**Step 1: Write a focused failing USL-schema test**

Do not import or execute the external USL repository. Create a small representative schema directly in `tests/doris/test_ddl.py`:

```sql
CREATE TABLE _meta_object_type (
    object_type_id VARCHAR(128) NOT NULL,
    table_name VARCHAR(128) NOT NULL,
    description TEXT
) UNIQUE KEY(object_type_id)
```

Insert two rows for the same `object_type_id` and assert the newest full row replaces the old one. Also create a `plant` table with `DUPLICATE KEY(id)` and assert that two rows with the same id remain present.

**Step 2: Run test to verify it fails before the preceding tasks are implemented**

Run:

```bash
python -m unittest tests.doris.test_ddl.DorisDdlTest.test_usl_metadata_unique_key_contract -v
```

Expected: it fails until Unique Key support is in place. If executing this plan after Tasks 1–4, it should immediately pass and documents the acceptance contract.

**Step 3: Update documentation without overstating compatibility**

In `docs/doris.md`:

- Add `UNIQUE KEY` under table-model support.
- State that it provides local, atomic, full-row replacement for scalar `NOT NULL` key columns.
- State explicitly that omitted columns reset to defaults or `NULL`.
- Keep partial updates, sequence columns, Aggregate Key, and full Merge-on-Write behavior in the unsupported list.

In `docs/completeness.json` and `docs/completeness.md`, update the Doris table-model capability wording to mention both Duplicate Key and Unique Key. Do not increase the overall service status from `partial`.

**Step 4: Run all relevant quality gates**

Run:

```bash
ruff check server/doris tests/doris
python -m unittest discover -s tests/doris -t .
python -m unittest discover -s tests/mysql -t .
git diff --check
```

Expected: Ruff passes; every Doris test and MySQL regression passes; `git diff --check` has no output.

**Step 5: Commit**

```bash
git add tests/doris/test_ddl.py docs/doris.md docs/completeness.json docs/completeness.md
git commit -m "docs: describe Doris unique key support"
```

## Final verification and USL handoff

After the implementation commits, run the complete repository suite when all optional client packages are installed:

```bash
python -m unittest discover -s tests -t .
```

Then test the USL subset without starting real Doris:

1. Start SQLiteAnything with pgwire and DorisCompat enabled on a Docker-reachable local configuration.
2. Point a USL `dw-api` test client at those protocol endpoints.
3. Run a fixture that writes a source PostgreSQL table, uses USL's `DorisSync` to copy it, and verifies the result through PyMySQL.
4. Run `ontology-storage` startup only after adding `UPDATE`/`DELETE` compatibility; then use the representative metadata schema test above as the pre-start gate.

Do not expose non-TLS pgwire or DorisCompat listeners to untrusted networks. Use a private Docker network or a loopback-only port mapping.
