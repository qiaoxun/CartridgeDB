"""简单查询 Q：结果集、命令标签、多语句、错误 SQLSTATE 与客户端启动语句。"""
from __future__ import annotations

import unittest

from .helper import PgTestServer

#: psql / psycopg / SQLAlchemy / JDBC 连接后会发的语句，全部必须不报错
STARTUP_QUERIES = [
    "SELECT version()",
    "SELECT current_database()",
    "SELECT current_schema()",
    "SELECT current_user",
    "SELECT session_user",
    "SELECT pg_backend_pid()",
    "SHOW server_version",
    "SHOW server_encoding",
    "SHOW client_encoding",
    "SHOW standard_conforming_strings",
    "SHOW TimeZone",
    "SHOW transaction_isolation",
    "SHOW integer_datetimes",
    "SET client_encoding TO 'UTF8'",
    "SET standard_conforming_strings = on",
    "SET extra_float_digits = 3",
    "SELECT pg_catalog.version()",
    "SELECT pg_catalog.current_database()",
    "SELECT pg_catalog.current_schema()",
    "SELECT CAST('test' AS VARCHAR(60))",
    "SELECT current_setting('server_version')",
    "SELECT pg_catalog.set_config('search_path', '', false)",
    "SELECT pg_catalog.pg_backend_pid()",
    "SELECT pg_catalog.pg_is_in_recovery()",
]


class SimpleQueryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.server = PgTestServer()
        self.client = self.server.connect()

    def tearDown(self) -> None:
        self.client.terminate()
        self.server.stop()

    def test_literal_types_and_text_format(self) -> None:
        reply = self.client.query(
            "SELECT 1 AS a, 'x' AS b, true AS c, NULL AS d")
        self.assertEqual(reply.ready, "I")
        self.assertEqual([column.oid for column in reply.columns],
                         [23, 25, 16, 25])
        self.assertEqual(reply.texts(), [["1", "x", "t", None]])
        self.assertEqual(reply.tags, ["SELECT 1"])

    def test_multi_statement_command_tags(self) -> None:
        reply = self.client.query(
            "CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT);"
            "INSERT INTO t(v) VALUES ('a');"
            "UPDATE t SET v='b';"
            "DELETE FROM t;"
            "SELECT count(*) AS n FROM t")
        self.assertEqual(reply.tags, [
            "CREATE TABLE", "INSERT 0 1", "UPDATE 1", "DELETE 1", "SELECT 1"])
        self.assertEqual(reply.ready, "I")
        self.assertEqual(reply.rows[-1][0], b"0")

    def test_empty_query_response(self) -> None:
        reply = self.client.query("   ;  -- 只有注释\n ; ")
        self.assertEqual(reply.order, [b"I", b"Z"])
        self.assertEqual(reply.tags, [])
        self.assertEqual(reply.ready, "I")

    def test_startup_queries_do_not_error(self) -> None:
        for sql in STARTUP_QUERIES:
            with self.subTest(sql=sql):
                reply = self.client.query(sql)
                self.assertEqual(reply.errors, [], f"{sql} 报错：{reply.errors}")
                self.assertEqual(reply.ready, "I")

    def test_version_text(self) -> None:
        reply = self.client.query("SELECT version()")
        self.assertEqual(
            reply.first_text(),
            "PostgreSQL 16.2 (SQLiteAnything 1.0) on x86_64-pc-windows")
        self.assertEqual(reply.column("version").oid, 25)
        self.assertEqual(self.client.query("SELECT pg_catalog.version()")
                         .first_text(),
                         "PostgreSQL 16.2 (SQLiteAnything 1.0) on x86_64-pc-windows")

    def test_cast_varchar_type_and_typmod(self) -> None:
        reply = self.client.query("SELECT CAST('test' AS VARCHAR(60))")
        self.assertEqual(reply.first_text(), "test")
        column = reply.columns[0]
        self.assertEqual(column.oid, 1043)
        self.assertEqual(column.typmod, 64)
        self.assertEqual(column.size, -1)

    def test_current_database_user_schema_and_pid(self) -> None:
        database = self.client.query("SELECT current_database()").first_text()
        self.assertEqual(database, "postgres")
        user = self.client.query("SELECT current_user").first_text()
        self.assertEqual(user, "postgres")
        schema = self.client.query("SELECT current_schema()").first_text()
        self.assertEqual(schema, "public")
        pid = self.client.query("SELECT pg_backend_pid()")
        self.assertEqual(pid.columns[0].oid, 23)
        self.assertGreater(int(pid.first_text()), 0)

    def test_show_and_set(self) -> None:
        reply = self.client.query("SHOW server_version")
        self.assertEqual(reply.first_text(), "16.2")
        self.assertEqual(reply.tags, ["SHOW"])
        set_reply = self.client.query("SET search_path TO myschema")
        self.assertEqual(set_reply.tags, ["SET"])
        self.assertEqual(
            self.client.query("SELECT current_setting('search_path')")
            .first_text(), "myschema")
        self.assertEqual(self.client.query("SHOW search_path").first_text(),
                         "myschema")

    def test_chinese_and_semicolon_in_string(self) -> None:
        self.client.query("CREATE TABLE msg(id INTEGER PRIMARY KEY, body TEXT)")
        text = "中文与 emoji 😀；分号;不是分隔符"
        reply = self.client.query(
            "INSERT INTO msg(body) VALUES ('" + text + "')")
        self.assertEqual(reply.tags, ["INSERT 0 1"])
        selected = self.client.query("SELECT body FROM msg")
        self.assertEqual(selected.first_text(), text)

    def test_semicolon_inside_dollar_quote(self) -> None:
        reply = self.client.query("SELECT $$a;b$$ AS v")
        self.assertEqual(reply.first_text(), "a;b")

    def test_unknown_table_42p01(self) -> None:
        reply = self.client.query("SELECT * FROM missing_table")
        self.assertEqual(reply.error.get("C"), "42P01")
        self.assertIn("表不存在", reply.error.get("M", ""))
        self.assertEqual(reply.ready, "I")

    def test_unknown_column_42703(self) -> None:
        self.client.query("CREATE TABLE t(a INTEGER)")
        reply = self.client.query("SELECT nope FROM t")
        self.assertEqual(reply.error.get("C"), "42703")
        self.assertIn("列不存在", reply.error.get("M", ""))

    def test_syntax_error_42601(self) -> None:
        reply = self.client.query("SELEC 1")
        self.assertEqual(reply.error.get("C"), "42601")
        self.assertIn("语法错误", reply.error.get("M", ""))

    def test_unique_violation_23505(self) -> None:
        self.client.query(
            "CREATE TABLE u(id INTEGER PRIMARY KEY, name TEXT UNIQUE)")
        self.client.query("INSERT INTO u(name) VALUES ('a')")
        reply = self.client.query("INSERT INTO u(name) VALUES ('a')")
        self.assertEqual(reply.error.get("C"), "23505")
        self.assertIn("唯一约束", reply.error.get("M", ""))

    def test_unsupported_features_are_explicit(self) -> None:
        self.client.query("CREATE TABLE s(id INTEGER)")
        cases = {
            "COPY s TO STDOUT": "0A000",
            "LISTEN channel": "0A000",
            "TRUNCATE s": "0A000",
            "PRAGMA journal_mode": "0A000",
            "DECLARE cur CURSOR FOR SELECT * FROM s": "0A000",
            "PREPARE p AS SELECT 1": "0A000",
        }
        for sql, code in cases.items():
            with self.subTest(sql=sql):
                reply = self.client.query(sql)
                self.assertEqual(reply.error.get("C"), code, reply.error)
                self.assertEqual(reply.ready, "I")

    def test_pg_casts_any_array_and_table_is_visible(self) -> None:
        self.client.query("CREATE TABLE s(id INTEGER, kind TEXT)")
        self.client.query("INSERT INTO s VALUES (1, 'r'), (2, 'x')")
        self.assertEqual(
            self.client.query("SELECT id::text FROM s WHERE id = 1").first_text(), "1")
        self.assertEqual(
            self.client.query("SELECT '[]'::jsonb").first_text(), "[]")
        self.assertEqual(
            self.client.query(
                "SELECT id FROM s WHERE kind = ANY (ARRAY['r'::VARCHAR, 'v'::VARCHAR])"
            ).first_text(), "1")
        self.assertEqual(
            self.client.query("SELECT pg_catalog.pg_table_is_visible(1)").first_text(),
            "1")

    def test_alter_table_add_column_if_not_exists_with_jsonb_default(self) -> None:
        self.client.query("CREATE TABLE cat(id INTEGER PRIMARY KEY)")
        r1 = self.client.query(
            "ALTER TABLE cat ADD COLUMN IF NOT EXISTS meta JSONB DEFAULT '[]'::jsonb")
        self.assertEqual(r1.error, {})
        # Repeated ADD COLUMN IF NOT EXISTS is a no-op.
        r2 = self.client.query(
            "ALTER TABLE cat ADD COLUMN IF NOT EXISTS meta JSONB DEFAULT '[]'::jsonb")
        self.assertEqual(r2.error, {})
        self.client.query("INSERT INTO cat(id) VALUES (1)")
        self.assertEqual(
            self.client.query("SELECT meta FROM cat WHERE id = 1").first_text(), "[]")

    def test_insert_returning_and_param_cast_oid(self) -> None:
        self.client.query("CREATE TABLE ret_t(id INTEGER PRIMARY KEY, n INTEGER)")
        reply = self.client.query(
            "INSERT INTO ret_t(n) VALUES (42) RETURNING id, n")
        self.assertEqual(reply.error, {})
        self.assertEqual(reply.rows, [[b"1", b"42"]])
        from server.pgwire.sql import infer_param_types
        oids = infer_param_types(
            "SELECT * FROM (VALUES ($1::VARCHAR, $2::INTEGER, $3::JSONB)) AS t(a, b, c)",
            self.server.middleware.db_paths and __import__("sqlite3").connect(":memory:"),
            3,
        )
        self.assertEqual(oids, [1043, 23, 3802])

    def test_insert_select_from_values_column_alias_list(self) -> None:
        self.client.query("CREATE TABLE imp_t(id INTEGER PRIMARY KEY, name TEXT, cnt INTEGER)")
        reply = self.client.query(
            "INSERT INTO imp_t(name, cnt) "
            "SELECT p0::VARCHAR, p1::INTEGER "
            "FROM (VALUES ('a', 1, 0), ('b', 2, 1)) AS imp_sen(p0, p1, sen_counter) "
            "ORDER BY sen_counter RETURNING id, name, cnt"
        )
        self.assertEqual(reply.error, {})
        self.assertEqual(reply.rows, [[b"1", b"a", b"1"], [b"2", b"b", b"2"]])

    def test_create_table_serial_primary_key_auto_increments(self) -> None:
        r = self.client.query(
            "CREATE TABLE ser_t (id SERIAL NOT NULL, name TEXT, PRIMARY KEY (id))")
        self.assertEqual(r.error, {})
        ins = self.client.query(
            "INSERT INTO ser_t(name) VALUES ('first'), ('second') RETURNING id, name")
        self.assertEqual(ins.error, {})
        self.assertEqual(ins.rows, [[b"1", b"first"], [b"2", b"second"]])

    def test_alembic_and_asyncpg_compat_primitives(self) -> None:
        # pg_database, pg_type, to_regtype
        self.assertEqual(
            self.client.query("SELECT datname FROM pg_database").texts(), [["postgres"]])
        self.assertEqual(
            self.client.query("SELECT to_regtype('int4')").first_text(), "23")
        self.assertIsNone(
            self.client.query("SELECT to_regtype('hstore')").first_text())
        # asyncpg pool reset no-ops
        self.assertEqual(self.client.query("SELECT pg_advisory_unlock_all()").error, {})
        self.assertEqual(self.client.query("CLOSE ALL").error, {})
        self.assertEqual(self.client.query("UNLISTEN *").error, {})
        # DEFAULT NOW(), COMMENT ON, USING GIN, trigger function, DROP COLUMN w/ index
        self.assertEqual(
            self.client.query(
                "CREATE TABLE mig_t (id SERIAL PRIMARY KEY, tag JSONB, "
                "extra TEXT, updated_at TIMESTAMPTZ DEFAULT NOW())"
            ).error, {})
        self.assertEqual(
            self.client.query("COMMENT ON TABLE mig_t IS 'doc'").error, {})
        self.assertEqual(
            self.client.query(
                "CREATE INDEX idx_mig_tag ON mig_t USING GIN (tag)"
            ).error, {})
        self.assertEqual(
            self.client.query("CREATE INDEX idx_mig_extra ON mig_t(extra)").error, {})
        self.assertEqual(
            self.client.query(
                "CREATE OR REPLACE FUNCTION touch_updated() RETURNS TRIGGER AS $$ "
                "BEGIN NEW.updated_at = NOW(); RETURN NEW; END; $$ LANGUAGE plpgsql"
            ).error, {})
        self.assertEqual(
            self.client.query(
                "DROP TRIGGER IF EXISTS tr_mig_u ON mig_t"
            ).error, {})
        self.assertEqual(
            self.client.query(
                "CREATE TRIGGER tr_mig_u BEFORE UPDATE ON mig_t "
                "FOR EACH ROW EXECUTE FUNCTION touch_updated()"
            ).error, {})
        self.assertEqual(
            self.client.query("ALTER TABLE mig_t DROP COLUMN extra").error, {})
        # Non-RETURNING UPDATE must omit RowDescription so psycopg3 gets rowcount=1
        self.client.query("INSERT INTO mig_t(tag) VALUES ('{}')")
        upd = self.client.query("UPDATE mig_t SET tag = '{\"x\":1}' WHERE id = 1")
        self.assertEqual(upd.tags, ["UPDATE 1"])
        self.assertEqual(upd.columns, [])
        # CREATE TEMP TABLE ... ON COMMIT DROP AS SELECT ... WITH NO DATA + unnamed UNIQUE INDEX
        self.client.query("CREATE TABLE snap_t (id TEXT PRIMARY KEY, val TEXT)")
        self.client.query("INSERT INTO snap_t VALUES ('k1', 'v1'), ('k2', 'v2')")
        for _ in range(2):
            self.assertEqual(self.client.query("BEGIN").error, {})
            self.assertEqual(
                self.client.query(
                    'CREATE TEMP TABLE "_snap_keys" ON COMMIT DROP AS '
                    'SELECT "id" FROM "snap_t" WITH NO DATA'
                ).error, {})
            self.assertEqual(
                self.client.query(
                    'CREATE UNIQUE INDEX ON "_snap_keys" ("id")'
                ).error, {})
            self.assertEqual(
                self.client.query(
                    'INSERT INTO "_snap_keys" ("id") VALUES (\'k1\') '
                    'ON CONFLICT DO NOTHING'
                ).error, {})
            del_snap = self.client.query(
                'DELETE FROM "snap_t" AS target WHERE NOT EXISTS ('
                'SELECT 1 FROM "_snap_keys" AS incoming '
                'WHERE incoming."id" = target."id")'
            )
            self.assertEqual(del_snap.error, {})
            self.assertEqual(self.client.query("COMMIT").error, {})
        self.assertEqual(
            self.client.query("SELECT id FROM snap_t").texts(), [["k1"]])
        # Materialized view + DISTINCT ON
        self.assertEqual(
            self.client.query(
                "CREATE MATERIALIZED VIEW mv_mig AS "
                "SELECT DISTINCT ON (id) id, tag FROM mig_t ORDER BY id DESC WITH DATA"
            ).error, {})
        self.assertEqual(
            self.client.query("SELECT id FROM mv_mig").first_text(), "1")
        self.assertEqual(
            self.client.query("DROP MATERIALIZED VIEW IF EXISTS mv_mig").error, {})
        # Safe idempotent DO $$ BEGIN IF [NOT] EXISTS (...) ... END IF; END $$;
        self.client.query("CREATE TABLE do_t (id TEXT PRIMARY KEY, description TEXT)")
        do_ok = self.client.query("""
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='do_t' AND column_name='domain_id') THEN
                    ALTER TABLE do_t ADD COLUMN domain_id VARCHAR(100) DEFAULT '';
                END IF;
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='do_t' AND column_name='node_description') THEN
                    IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='do_t' AND column_name='description') THEN
                        ALTER TABLE do_t RENAME COLUMN description TO node_description;
                    ELSE
                        ALTER TABLE do_t ADD COLUMN node_description TEXT DEFAULT '';
                    END IF;
                END IF;
            END $$;
        """)
        self.assertEqual(do_ok.error, {})
        cols = [r[0] for r in self.client.query(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'do_t' ORDER BY ordinal_position").texts()]
        self.assertEqual(cols, ["id", "node_description", "domain_id"])
        # ILIKE rewrite
        self.client.query("INSERT INTO do_t(id, domain_id) VALUES ('x1', 'Alpha')")
        self.assertEqual(
            self.client.query("SELECT id FROM do_t WHERE domain_id ILIKE '%alp%'").first_text(), "x1")
        # Arbitrary/unsafe DO $$ block must still fail explicitly with 0A000
        do_bad = self.client.query("DO $$ BEGIN RAISE EXCEPTION 'boom'; END $$;")
        self.assertEqual(do_bad.error.get("C"), "0A000")

    def test_pg_tables_minimal_view(self) -> None:
        self.client.query("CREATE TABLE demo(id INTEGER)")
        reply = self.client.query(
            "SELECT tablename FROM pg_catalog.pg_tables ORDER BY tablename")
        names = [row[0] for row in reply.texts()]
        self.assertIn("demo", names)
        self.assertEqual(reply.columns[0].oid, 25)

    def test_information_schema_columns_and_quoted_public_schema(self) -> None:
        self.client.query(
            "CREATE TABLE sync_demo(id INTEGER, amount DOUBLE PRECISION, active BOOLEAN)")
        reply = self.client.query(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'sync_demo' "
            "ORDER BY ordinal_position")
        # column_name and data_type must be text (oid 25), not bytea.
        self.assertEqual([col.oid for col in reply.columns], [25, 25])
        self.assertEqual(reply.texts(), [
            ["id", "integer"],
            ["amount", "double precision"],
            ["active", "boolean"],
        ])
        self.client.query(
            'INSERT INTO "public"."sync_demo" VALUES (1, 2.5, true)')
        rows = self.client.query(
            'SELECT "id", "amount" FROM "public"."sync_demo"').texts()
        self.assertEqual(rows, [["1", "2.5"]])
        # information_schema.{table_constraints,key_column_usage,constraint_column_usage}
        self.client.query(
            "CREATE TABLE tc_parent(id INTEGER PRIMARY KEY)")
        self.client.query(
            "CREATE TABLE tc_child(id INTEGER PRIMARY KEY, "
            "code TEXT UNIQUE, pid INTEGER REFERENCES tc_parent(id))")
        pks = self.client.query(
            "SELECT tc.constraint_name, kcu.column_name "
            "FROM information_schema.table_constraints tc "
            "JOIN information_schema.key_column_usage kcu "
            "ON tc.constraint_name = kcu.constraint_name "
            "AND tc.table_schema = kcu.table_schema "
            "WHERE tc.table_schema = 'public' AND tc.table_name = 'tc_child' "
            "AND tc.constraint_type = 'PRIMARY KEY' "
            "ORDER BY kcu.ordinal_position").texts()
        self.assertEqual(pks, [["tc_child_pkey", "id"]])
        fks = self.client.query(
            "SELECT kcu.column_name, ccu.table_name, ccu.column_name "
            "FROM information_schema.table_constraints tc "
            "JOIN information_schema.key_column_usage kcu "
            "ON tc.constraint_name = kcu.constraint_name "
            "AND tc.table_schema = kcu.table_schema "
            "JOIN information_schema.constraint_column_usage ccu "
            "ON ccu.constraint_name = tc.constraint_name "
            "AND ccu.constraint_schema = tc.constraint_schema "
            "WHERE tc.table_name = 'tc_child' AND tc.constraint_type = 'FOREIGN KEY'").texts()
        self.assertEqual(fks, [["pid", "tc_parent", "id"]])

    def test_prisma_and_web_compat_primitives(self) -> None:
        # information_schema.{tables,schemata}
        self.client.query("CREATE TABLE prisma_t (id TEXT PRIMARY KEY, flag BOOLEAN)")
        schemas = [r[0] for r in self.client.query(
            "SELECT schema_name FROM information_schema.schemata").texts()]
        self.assertIn("public", schemas)
        tables = [r[0] for r in self.client.query(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public'").texts()]
        self.assertIn("prisma_t", tables)
        # ENUM DDL no-ops
        self.assertEqual(
            self.client.query(
                "CREATE TYPE \"DocState\" AS ENUM ('uploading', 'ready')").error, {})
        self.assertEqual(
            self.client.query(
                "ALTER TYPE \"DocState\" ADD VALUE 'archived'").error, {})
        # Advisory locks + hashtextextended return BOOL (oid 16)
        lock_res = self.client.query(
            "SELECT pg_try_advisory_lock(hashtextextended('ontology', 0)) AS locked")
        self.assertEqual(lock_res.columns[0].oid, 16)
        self.assertEqual(lock_res.first_text(), "t")
        unlock_res = self.client.query(
            "SELECT pg_advisory_unlock(hashtextextended('ontology', 0)) AS unlocked")
        self.assertEqual(unlock_res.columns[0].oid, 16)
        self.assertEqual(unlock_res.first_text(), "t")
        self.assertEqual(
            self.client.query(
                "SELECT pg_advisory_xact_lock(hashtextextended('etl', 0))").error, {})
        try_xact = self.client.query(
            "SELECT pg_try_advisory_xact_lock(hashtextextended('etl', 0)) AS locked")
        self.assertEqual(try_xact.columns[0].oid, 16)
        self.assertEqual(try_xact.first_text(), "t")
        # Multi-action ALTER TABLE splitting
        self.assertEqual(
            self.client.query(
                "ALTER TABLE prisma_t ADD COLUMN state TEXT, ADD COLUMN note TEXT"
            ).error, {})
        # EXISTS(...) returns BOOL (oid 16)
        ex = self.client.query("SELECT EXISTS (SELECT 1 FROM prisma_t)")
        self.assertEqual(ex.columns[0].oid, 16)
        # Standalone OFFSET without LIMIT
        self.client.query(
            "INSERT INTO prisma_t(id, flag, state) VALUES ('a', 'false', 'uploading')")
        self.client.query(
            "INSERT INTO prisma_t(id, flag, state) VALUES ('b', 'true', 'ready')")
        off_rows = self.client.query(
            "SELECT id, flag FROM prisma_t ORDER BY id OFFSET 1").texts()
        self.assertEqual(off_rows, [["b", "t"]])
        # Standalone OFFSET inside subquery (Prisma count())
        cnt_rows = self.client.query(
            'SELECT COUNT(*) AS "_count$_all" FROM '
            '(SELECT id FROM prisma_t WHERE state = \'ready\' OFFSET 0) AS "sub"'
        ).texts()
        self.assertEqual(cnt_rows, [["1"]])
        # Outer standalone OFFSET after inner LIMIT subquery
        outer_off = self.client.query(
            "SELECT id FROM prisma_t "
            "WHERE id <> (SELECT id FROM prisma_t ORDER BY id LIMIT 1) "
            "ORDER BY id OFFSET 0"
        ).texts()
        self.assertEqual(outer_off, [["b"]])
        # Subquery with LIMIT + OFFSET and literal 'OFFSET 1' stay valid
        lim_off = self.client.query(
            "SELECT COUNT(*) FROM "
            "(SELECT 'OFFSET 1' AS s FROM prisma_t LIMIT 1 OFFSET 1) AS sub"
        ).texts()
        self.assertEqual(lim_off, [["1"]])
        # String 'false' stored in BOOLEAN column formats as 'f' (not Python truthy 't')
        flag_a = self.client.query(
            "SELECT flag FROM prisma_t WHERE id = 'a'").first_text()
        self.assertEqual(flag_a, "f")
        # Qualified quoted cast + unaliased column name matches PG ("state")
        cast_res = self.client.query(
            'SELECT "public"."prisma_t"."state"::text FROM "public"."prisma_t" '
            "WHERE \"state\" = 'uploading'::\"DocState\"")
        self.assertEqual(cast_res.columns[0].name, "state")
        self.assertEqual(cast_res.first_text(), "uploading")
        # UPDATE ... AS alias ... FROM ... RETURNING alias.col + FOR UPDATE SKIP LOCKED
        upd_res = self.client.query(
            "WITH due AS (SELECT id FROM prisma_t WHERE state = 'uploading' "
            "FOR UPDATE SKIP LOCKED LIMIT 1) "
            "UPDATE prisma_t AS job SET note = 'claimed' FROM due "
            "WHERE job.id = due.id RETURNING job.id, job.note")
        self.assertEqual(upd_res.texts(), [["a", "claimed"]])
        # DELETE ... AS alias USING cte
        del_res = self.client.query(
            "WITH stale AS (SELECT id FROM prisma_t WHERE state = 'uploading' "
            "FOR UPDATE SKIP LOCKED LIMIT 1) "
            "DELETE FROM prisma_t AS doc USING stale WHERE doc.id = stale.id")
        self.assertEqual(del_res.tags, ["DELETE 1"])
        self.assertEqual(
            self.client.query("SELECT id FROM prisma_t").texts(), [["b"]])
        # = ANY($1) with 1D binary TEXT[] array param
        self.client.parse(
            "", "SELECT id FROM prisma_t WHERE id = ANY($1)", [1009])
        self.client.bind(
            "", "",
            [b"\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00\x00\x19"
             b"\x00\x00\x00\x01\x00\x00\x00\x01\x00\x00\x00\x01b"],
            param_formats=[1],
        )
        self.client.describe("P", "")
        self.client.execute("", 0)
        self.client.sync()
        any_res = self.client.collect()
        self.assertEqual(any_res.texts(), [["b"]])
        # Describe/Execute quoted schema.table INSERT ... RETURNING
        self.client.parse(
            "",
            'INSERT INTO "public"."prisma_t" ("id", "flag", "state") '
            'VALUES ($1, $2, $3) RETURNING "public"."prisma_t"."id", '
            '"public"."prisma_t"."flag", "public"."prisma_t"."state"::text',
            [25, 0, 25],
        )
        self.client.bind("", "", [b"c", b"false", b"ready"])
        self.client.describe("P", "")
        self.client.execute("", 0)
        self.client.sync()
        ins = self.client.collect()
        self.assertEqual([c.name for c in ins.columns], ["id", "flag", "state"])
        self.assertEqual(ins.texts(), [["c", "f", "ready"]])

    def test_notice_for_commit_without_transaction(self) -> None:
        reply = self.client.query("COMMIT")
        self.assertEqual(reply.tags, ["COMMIT"])
        self.assertEqual(reply.notice.get("C"), "25P01")
        self.assertEqual(reply.ready, "I")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
