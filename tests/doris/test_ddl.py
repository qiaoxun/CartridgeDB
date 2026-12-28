from __future__ import annotations

import sqlite3
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from server.doris.session import DorisError, DorisSession


class DorisDdlTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.session = DorisSession(self.conn)
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")

    def tearDown(self) -> None:
        self.conn.close()

    def test_leading_comments_are_ignored_for_supported_statements(self) -> None:
        self.session.execute("-- create\n# create\n/* create */\nCREATE TABLE commented (id INT) DUPLICATE KEY(id)")
        self.session.execute("/* insert */ INSERT INTO commented VALUES (1)")
        self.session.execute("-- alter\nALTER TABLE commented ADD COLUMN value INT")
        self.session.execute("# set\nSET AUTOCOMMIT = 1")
        self.assertEqual(self.session.execute("/* show */ SHOW TABLES").rows,
                         [("commented",)])

    def test_dash_dash_without_a_whitespace_follower_is_not_a_comment(self) -> None:
        self.assertEqual(self.session.execute("SELECT 1--2").rows, [(3,)])
        for statement in ("--not-a-comment\nSELECT 1", "/*!40101 SELECT 1 */"):
            with self.subTest(statement=statement), self.assertRaises(DorisError) as raised:
                self.session.execute(statement)
            self.assertEqual(raised.exception.code, 1064 if statement.startswith("--") else 1235)

    def test_dash_runs_and_cr_line_comments_are_handled_without_sqlite_comments(self) -> None:
        self.assertEqual(self.session.execute("SELECT 1---2").rows, [(-1,)])
        self.assertEqual(self.session.execute("SELECT 1----2").rows, [(3,)])
        self.assertEqual(self.session.execute("-- comment\rSELECT 1").rows, [(1,)])
        self.assertEqual(self.session.execute("# comment\r\nSELECT 1").rows, [(1,)])

        for statement in ("/* never closes", "-- only\n# only\n/* only */"):
            with self.subTest(statement=statement), self.assertRaises(DorisError) as raised:
                self.session.execute(statement)
            self.assertEqual(raised.exception.code, 1064)

    def test_ctas_persists_inferred_schema_and_stable_create_sql(self) -> None:
        self.session.execute(
            "CREATE TABLE source (id BIGINT NOT NULL, label VARCHAR(20)) "
            "DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO source VALUES (1, 'one'), (2, 'two')")

        self.session.execute(
            "CREATE TABLE copied ENGINE=OLAP DUPLICATE KEY(id) "
            "DISTRIBUTED BY HASH(id) BUCKETS 2 "
            "PROPERTIES ('replication_num'='1') AS "
            "SELECT id, label FROM source WHERE id > ?", parameters=(0,))

        record = self.session.catalog.table("analytics", "copied")
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual([(column["name"], column["type"], column["nullable"])
                          for column in record["columns"]], [
                              ("id", "BIGINT", True), ("label", "VARCHAR(20)", True)])
        self.assertEqual(self.session.execute(
            "SELECT id, label FROM copied ORDER BY id").rows,
            [(1, "one"), (2, "two")])
        create_sql = self.session.execute("SHOW CREATE TABLE copied").rows[0][1]
        self.assertIn("\nDUPLICATE KEY(`id`)", create_sql)
        self.assertIn("DISTRIBUTED BY HASH(id) BUCKETS 2", create_sql)
        self.assertNotIn("AS SELECT", create_sql.upper())

    def test_ctas_without_key_uses_a_stable_duplicate_key_definition(self) -> None:
        self.session.execute("CREATE TABLE copied AS SELECT 1 AS id, 'x' AS label")
        record = self.session.catalog.table("analytics", "copied")
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["key_model"], "DUPLICATE")
        self.assertEqual(record["key_columns"], ["id"])
        self.assertIn("\nDUPLICATE KEY(`id`)",
                      self.session.execute("SHOW CREATE TABLE copied").rows[0][1])

    def test_unique_ctas_only_marks_key_columns_not_null(self) -> None:
        self.session.execute(
            "CREATE TABLE copied UNIQUE KEY(id) AS "
            "SELECT 1 AS id, NULL AS optional_value")
        record = self.session.catalog.table("analytics", "copied")
        assert record is not None
        self.assertEqual([column["nullable"] for column in record["columns"]],
                         [False, True])
        self.assertEqual(self.session.execute(
            "SELECT id, optional_value FROM copied").rows, [(1, None)])

    def test_recursive_cte_identity_map_ctas_and_insert_overwrite(self) -> None:
        self.session.execute(
            "CREATE TABLE customer_projection ("
            "source_type VARCHAR(64), source_pk VARCHAR(64)) "
            "DUPLICATE KEY(source_type)")
        self.session.execute(
            "CREATE TABLE customer_matching ("
            "src_a VARCHAR(64), pk_a VARCHAR(64), "
            "src_b VARCHAR(64), pk_b VARCHAR(64)) "
            "DUPLICATE KEY(src_a)")
        self.session.execute(
            "INSERT INTO customer_projection VALUES "
            "('crm', '1'), ('web', 'a'), ('erp', 'x'), ('crm', '2')")
        # Intentional cycle (crm:1 <-> web:a <-> erp:x) plus an isolated node (crm:2).
        self.session.execute(
            "INSERT INTO customer_matching VALUES "
            "('crm', '1', 'web', 'a'), ('web', 'a', 'erp', 'x')")

        self.session.execute(
            "CREATE TABLE customer_identity_map "
            "UNIQUE KEY(source_pk, source_type) AS "
            "WITH RECURSIVE edges(from_source_type, from_source_pk, to_source_type, to_source_pk) AS ("
            "  SELECT CAST(src_a AS VARCHAR(256)), CAST(pk_a AS VARCHAR), "
            "         CAST(src_b AS VARCHAR(256)), CAST(pk_b AS VARCHAR) FROM customer_matching "
            "  UNION ALL "
            "  SELECT CAST(src_b AS VARCHAR(256)), CAST(pk_b AS VARCHAR), "
            "         CAST(src_a AS VARCHAR(256)), CAST(pk_a AS VARCHAR) FROM customer_matching "
            "), "
            "nodes AS ("
            "  SELECT DISTINCT CAST(source_type AS VARCHAR(256)) AS source_type, "
            "         CAST(source_pk AS VARCHAR) AS source_pk FROM customer_projection "
            "), "
            "reachable(node_source_type, node_source_pk, component_source_type, component_source_pk) AS ("
            "  SELECT source_type, source_pk, source_type, source_pk FROM nodes "
            "  UNION DISTINCT "
            "  SELECT r.node_source_type, r.node_source_pk, e.to_source_type, e.to_source_pk "
            "  FROM reachable r JOIN edges e "
            "    ON e.from_source_type = r.component_source_type "
            "   AND e.from_source_pk = r.component_source_pk "
            "), "
            "ranked_components AS ("
            "  SELECT node_source_type, node_source_pk, component_source_type, component_source_pk, "
            "         ROW_NUMBER() OVER (PARTITION BY node_source_type, node_source_pk "
            "                            ORDER BY component_source_type, component_source_pk) AS component_rank "
            "  FROM reachable "
            "), "
            "components AS ("
            "  SELECT node_source_type, node_source_pk, component_source_type, component_source_pk "
            "  FROM ranked_components WHERE component_rank = 1 "
            ") "
            "SELECT node_source_pk AS source_pk, "
            "       CAST(node_source_type AS VARCHAR(256)) AS source_type, "
            "       (UNIX_TIMESTAMP(NOW()) * 1000 * 4194304) + "
            "       DENSE_RANK() OVER (ORDER BY component_source_type, component_source_pk) AS entity_id "
            "FROM components")

        first = self.session.execute(
            "SELECT source_type, source_pk, entity_id "
            "FROM customer_identity_map ORDER BY source_type, source_pk").rows
        self.assertEqual(len(first), 4)
        by_node = {(st, pk): eid for st, pk, eid in first}
        # crm:1, erp:x, web:a share one entity_id; crm:2 has a distinct entity_id.
        self.assertEqual(by_node[("crm", "1")], by_node[("web", "a")])
        self.assertEqual(by_node[("crm", "1")], by_node[("erp", "x")])
        self.assertNotEqual(by_node[("crm", "1")], by_node[("crm", "2")])
        first_comp_id = by_node[("crm", "1")]

        # Add a new node and execute incremental INSERT OVERWRITE referencing target table itself.
        self.session.execute("INSERT INTO customer_projection VALUES ('crm', '3')")
        self.session.execute(
            "INSERT OVERWRITE customer_identity_map "
            "WITH RECURSIVE edges(from_source_type, from_source_pk, to_source_type, to_source_pk) AS ("
            "  SELECT CAST(src_a AS VARCHAR(256)), CAST(pk_a AS VARCHAR), "
            "         CAST(src_b AS VARCHAR(256)), CAST(pk_b AS VARCHAR) FROM customer_matching "
            "  UNION ALL "
            "  SELECT CAST(src_b AS VARCHAR(256)), CAST(pk_b AS VARCHAR), "
            "         CAST(src_a AS VARCHAR(256)), CAST(pk_a AS VARCHAR) FROM customer_matching "
            "), "
            "nodes AS ("
            "  SELECT DISTINCT CAST(source_type AS VARCHAR(256)) AS source_type, "
            "         CAST(source_pk AS VARCHAR) AS source_pk FROM customer_projection "
            "), "
            "reachable(node_source_type, node_source_pk, component_source_type, component_source_pk) AS ("
            "  SELECT source_type, source_pk, source_type, source_pk FROM nodes "
            "  UNION DISTINCT "
            "  SELECT r.node_source_type, r.node_source_pk, e.to_source_type, e.to_source_pk "
            "  FROM reachable r JOIN edges e "
            "    ON e.from_source_type = r.component_source_type "
            "   AND e.from_source_pk = r.component_source_pk "
            "), "
            "ranked_components AS ("
            "  SELECT node_source_type, node_source_pk, component_source_type, component_source_pk, "
            "         ROW_NUMBER() OVER (PARTITION BY node_source_type, node_source_pk "
            "                            ORDER BY component_source_type, component_source_pk) AS component_rank "
            "  FROM reachable "
            "), "
            "components AS ("
            "  SELECT node_source_type, node_source_pk, component_source_type, component_source_pk "
            "  FROM ranked_components WHERE component_rank = 1 "
            "), "
            "existing_component_ids AS ("
            "  SELECT c.component_source_type, c.component_source_pk, "
            "         COUNT(DISTINCT existing.entity_id) AS existing_entity_count, "
            "         MIN(existing.entity_id) AS inherited_entity_id "
            "  FROM components c "
            "  LEFT JOIN customer_identity_map existing "
            "    ON existing.source_type = c.node_source_type "
            "   AND existing.source_pk = c.node_source_pk "
            "  GROUP BY c.component_source_type, c.component_source_pk "
            "), "
            "component_ids AS ("
            "  SELECT component_source_type, component_source_pk, "
            "         existing_entity_count, inherited_entity_id, "
            "         DENSE_RANK() OVER (ORDER BY component_source_type, component_source_pk) AS new_component_rank "
            "  FROM existing_component_ids "
            ") "
            "SELECT c.node_source_pk AS source_pk, "
            "       CAST(c.node_source_type AS VARCHAR(256)) AS source_type, "
            "       CASE WHEN ci.inherited_entity_id IS NOT NULL THEN ci.inherited_entity_id ELSE "
            "         (SELECT GREATEST(COALESCE(MAX(entity_id), 0), UNIX_TIMESTAMP(NOW()) * 1000 * 4194304) "
            "          FROM customer_identity_map) + ci.new_component_rank END AS entity_id "
            "FROM components c "
            "JOIN component_ids ci "
            "  ON ci.component_source_type = c.component_source_type "
            " AND ci.component_source_pk = c.component_source_pk")

        second = self.session.execute(
            "SELECT source_type, source_pk, entity_id "
            "FROM customer_identity_map ORDER BY source_type, source_pk").rows
        self.assertEqual(len(second), 5)
        by_node_after = {(st, pk): eid for st, pk, eid in second}
        self.assertEqual(by_node_after[("crm", "1")], first_comp_id)
        self.assertEqual(by_node_after[("web", "a")], first_comp_id)
        self.assertEqual(by_node_after[("erp", "x")], first_comp_id)
        self.assertEqual(by_node_after[("crm", "2")], by_node[("crm", "2")])
        self.assertNotIn(by_node_after[("crm", "3")], set(by_node.values()))

    def test_unique_ctas_rejects_null_or_duplicate_keys_without_catalog_state(self) -> None:
        for table_name, source in (("null_key", "SELECT NULL AS id"),
                                   ("duplicate_key", "SELECT 1 AS id UNION ALL SELECT 1")):
            with self.subTest(table_name=table_name), self.assertRaises(DorisError):
                self.session.execute(
                    f"CREATE TABLE {table_name} UNIQUE KEY(id) AS {source}")
            self.assertIsNone(self.session.catalog.table("analytics", table_name))
            self.assertEqual(self.conn.execute(
                "SELECT COUNT(*) FROM sqlite_master "
                "WHERE type='table' AND name LIKE '_doris_t_%'").fetchone()[0],
                self.conn.execute(
                    "SELECT COUNT(*) FROM _doris_catalog_tables "
                    "WHERE database_name='analytics'").fetchone()[0])

    def test_ctas_rejects_partition_and_unsupported_key_syntax(self) -> None:
        for statement in (
                ("CREATE TABLE partitioned PARTITION BY RANGE(id) "
                 "(PARTITION p0 VALUES LESS THAN (10)) AS SELECT 1 AS id"),
                "CREATE TABLE aggregated AGGREGATE KEY(id) AS SELECT 1 AS id"):
            with self.subTest(statement=statement), self.assertRaises(DorisError):
                self.session.execute(statement)

    def test_ctas_accepts_empty_and_nonempty_comment_before_properties(self) -> None:
        self.session.execute(
            "CREATE TABLE `analytics`.`empty_comment__dbt_tmp` COMMENT '' "
            'PROPERTIES ( "replication_num" = "1" ) as SELECT 1 AS id, \'a\' AS label')
        empty_create = self.session.execute(
            "SHOW CREATE TABLE analytics.empty_comment__dbt_tmp").rows[0][1]
        self.assertIn("COMMENT ''", empty_create)
        self.assertEqual(self.session.execute(
            "SELECT TABLE_COMMENT FROM information_schema.tables "
            "WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='empty_comment__dbt_tmp'").rows,
            [("",)])

        self.session.execute(
            "CREATE TABLE analytics.staged COMMENT 'user staging' "
            "PROPERTIES ('replication_num'='1') AS SELECT 1 AS id")
        staged_create = self.session.execute("SHOW CREATE TABLE analytics.staged").rows[0][1]
        self.assertIn("COMMENT 'user staging'", staged_create)
        self.assertEqual(self.session.execute(
            "SELECT TABLE_COMMENT FROM information_schema.tables "
            "WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='staged'").rows,
            [("user staging",)])

        self.session.execute("ALTER TABLE analytics.staged ADD COLUMN note VARCHAR(20)")
        self.assertIn("COMMENT 'user staging'",
                      self.session.execute("SHOW CREATE TABLE analytics.staged").rows[0][1])
        self.assertEqual(self.session.execute(
            "SELECT TABLE_COMMENT FROM information_schema.tables "
            "WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='staged'").rows,
            [("user staging",)])

        self.session.execute(
            r"CREATE TABLE analytics.escaped COMMENT 'it\'s a \\ path\nline2\tcol\rend\0x' "
            "PROPERTIES ('replication_num'='1') AS SELECT 1 AS id")
        escaped_create = self.session.execute("SHOW CREATE TABLE analytics.escaped").rows[0][1]
        self.assertIn("\nDUPLICATE KEY(", escaped_create)
        comment_and_options = escaped_create.replace("\nDUPLICATE KEY(", " DUPLICATE KEY(", 1)
        for control_char in ("\n", "\r", "\t", "\0"):
            self.assertNotIn(control_char, comment_and_options)
        self.assertEqual(self.session.execute(
            "SELECT TABLE_COMMENT FROM information_schema.tables "
            "WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='escaped'").rows,
            [("it's a \\ path\nline2\tcol\rend\0x",)])

        self.session.execute(
            'CREATE TABLE analytics.dquoted COMMENT "user ""staging"" \\raw" AS SELECT 1 AS id')
        self.assertEqual(self.session.execute(
            "SELECT TABLE_COMMENT FROM information_schema.tables "
            "WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='dquoted'").rows,
            [('user "staging" \\raw',)])

        for bad_dq in (
            'CREATE TABLE analytics.bad_dq1 COMMENT "a\\"b" AS SELECT 1 AS id',
            'CREATE TABLE analytics.bad_dq2 (id INT) DUPLICATE KEY(id) COMMENT "a\\"b\\"c"',
            'CREATE TABLE analytics.bad_dq3 COMMENT "a \\" ; \\" b" AS SELECT 1 AS id',
            'CREATE TABLE analytics.bad_dq4 COMMENT "a \\" -- \\" b" AS SELECT 1 AS id',
            'CREATE TABLE analytics.bad_dq5 COMMENT "a \\" /* \\" b" AS SELECT 1 AS id',
        ):
            with self.subTest(bad_dq=bad_dq), self.assertRaises(DorisError):
                self.session.execute(bad_dq)

        self.session.execute(
            "CREATE TABLE analytics.tricky COMMENT 'note (AS SELECT 1) PROPERTIES (\"k\"=\"v\")' "
            "AS SELECT 1 AS id")
        self.assertEqual(self.session.execute(
            "SELECT TABLE_COMMENT FROM information_schema.tables "
            "WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='tricky'").rows,
            [('note (AS SELECT 1) PROPERTIES ("k"="v")',)])

        slot_cases = (
            ("slot_engine", "ENGINE=OLAP COMMENT 'after engine' DUPLICATE KEY(id)", "after engine"),
            ("slot_key", "DUPLICATE KEY(id) COMMENT 'after key' DISTRIBUTED BY HASH(id) BUCKETS 1", "after key"),
            ("slot_dist", "DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1 COMMENT 'after dist' PROPERTIES ('replication_num'='1')", "after dist"),
            ("slot_props", "PROPERTIES ('replication_num'='1') COMMENT 'after props'", "after props"),
        )
        for tbl, options, expected in slot_cases:
            with self.subTest(tbl=tbl):
                self.session.execute(f"CREATE TABLE analytics.{tbl} {options} AS SELECT 1 AS id")
                self.assertEqual(self.session.execute(
                    f"SELECT TABLE_COMMENT FROM information_schema.tables "
                    f"WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='{tbl}'").rows,
                    [(expected,)])

        self.session.execute(
            "CREATE TABLE analytics.col_comment_only (id INT COMMENT 'col only') DUPLICATE KEY(id)")
        self.assertEqual(self.session.execute(
            "SELECT TABLE_COMMENT FROM information_schema.tables "
            "WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='col_comment_only'").rows,
            [(None,)])

        from server.doris.sql import _table_comment
        self.assertIsNone(_table_comment("CREATE TABLE t (id INT) DUPLICATE KEY(id) COMMENT `not_a_literal`"))
        self.assertIsNone(_table_comment("CREATE TABLE t (id INT COMMENT 'col') DUPLICATE KEY(id)"))

        self.session.execute("CREATE TABLE analytics.no_comment AS SELECT 1 AS id")
        self.assertEqual(self.session.execute(
            "SELECT TABLE_COMMENT FROM information_schema.tables "
            "WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='no_comment'").rows,
            [(None,)])

    def test_ctas_rejects_duplicate_and_malformed_comment(self) -> None:
        cases = (
            "CREATE TABLE bad_dup COMMENT 'a' COMMENT 'b' AS SELECT 1 AS id",
            "CREATE TABLE bad_dup2 ENGINE=OLAP COMMENT 'a' DUPLICATE KEY(id) COMMENT 'b' AS SELECT 1 AS id",
            "CREATE TABLE bad_dup3 DUPLICATE KEY(id) COMMENT 'a' DISTRIBUTED BY HASH(id) BUCKETS 1 COMMENT 'b' AS SELECT 1 AS id",
            "CREATE TABLE bad_dup4 COMMENT 'a' PROPERTIES ('replication_num'='1') COMMENT 'b' AS SELECT 1 AS id",
            "CREATE TABLE bad_missing COMMENT AS SELECT 1 AS id",
            "CREATE TABLE bad_num COMMENT 123 AS SELECT 1 AS id",
            "CREATE TABLE bad_unclosed COMMENT 'abc AS SELECT 1 AS id",
        )
        for statement in cases:
            with self.subTest(statement=statement), self.assertRaises(DorisError) as raised:
                self.session.execute(statement)
            self.assertEqual(raised.exception.code, 1064)
            self.assertEqual(raised.exception.sqlstate, "42000")

    def test_drop_table_removes_logical_and_physical_table(self) -> None:
        self.session.execute(
            "CREATE TABLE events (id INT) DUPLICATE KEY(id)")
        physical = self.session.catalog.table("analytics", "events")["physical"]

        self.session.execute("DROP TABLE events")

        self.assertIsNone(self.session.catalog.table("analytics", "events"))
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (physical,)).fetchone())
        self.session.execute("DROP TABLE IF EXISTS events")

    def test_truncate_table_removes_rows(self) -> None:
        self.session.execute(
            "CREATE TABLE events (id INT) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO events VALUES (1), (2)")

        self.session.execute("TRUNCATE TABLE events")

        self.assertEqual(self.session.execute("SELECT COUNT(*) FROM events").rows, [(0,)])

    def test_alter_add_rename_and_drop_column_preserves_rows(self) -> None:
        self.session.execute(
            "CREATE TABLE events (id INT, label VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO events VALUES (1, 'kept')")

        self.session.execute("ALTER TABLE events ADD COLUMN note VARCHAR(20) DEFAULT 'x'")
        self.assertEqual(self.session.execute("SELECT note FROM events").rows, [("x",)])
        self.session.execute("ALTER TABLE events RENAME COLUMN label TO category")
        self.assertEqual(self.session.execute("SELECT category FROM events").rows,
                         [("kept",)])
        self.session.execute("ALTER TABLE events DROP COLUMN note")
        self.assertEqual(self.session.execute("SELECT category FROM events").rows,
                         [("kept",)])

    def test_identical_alter_add_column_is_a_noop(self) -> None:
        self.session.execute("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
        statement = (
            "ALTER TABLE events ADD COLUMN domain_id VARCHAR(255) "
            "NOT NULL DEFAULT '' COMMENT 'USL domain'")
        self.session.execute(statement)

        result = self.session.execute(statement)

        self.assertEqual(result.affected_rows, 0)
        self.assertEqual(self.session.catalog.table("analytics", "events")["columns"], [
            {"name": "id", "type": "INT", "nullable": True, "default": None},
            {"name": "domain_id", "type": "VARCHAR(255)", "nullable": False,
             "default": "''", "comment": "USL domain"},
        ])

    def test_duplicate_alter_add_column_requires_an_exact_definition(self) -> None:
        self.session.execute(
            "CREATE TABLE events (id INT, domain_id VARCHAR(255) NOT NULL DEFAULT '' "
            "COMMENT 'USL domain') DUPLICATE KEY(id)")
        original = self.session.catalog.table("analytics", "events")["columns"]
        for statement in (
                ("ALTER TABLE events ADD COLUMN domain_id INT NOT NULL DEFAULT '' "
                 "COMMENT 'USL domain'"),
                ("ALTER TABLE events ADD COLUMN domain_id VARCHAR(255) NULL DEFAULT '' "
                 "COMMENT 'USL domain'"),
                ("ALTER TABLE events ADD COLUMN domain_id VARCHAR(255) NOT NULL DEFAULT 'x' "
                 "COMMENT 'USL domain'"),
                ("ALTER TABLE events ADD COLUMN domain_id VARCHAR(255) NOT NULL DEFAULT '' "
                 "COMMENT 'different'")):
            with self.subTest(statement=statement), self.assertRaises(DorisError) as raised:
                self.session.execute(statement)
            self.assertEqual(raised.exception.code, 1060)
            self.assertEqual(raised.exception.sqlstate, "42S21")
            self.assertIn("already exists", raised.exception.message)
            self.assertIn("domain_id", raised.exception.message)
            self.assertEqual(self.session.catalog.table("analytics", "events")["columns"], original)

    def test_duplicate_add_column_usl_default_mismatch_reports_already_exists(self) -> None:
        self.session.execute(
            "CREATE TABLE events (id INT, domain_id VARCHAR(255) NOT NULL) "
            "DUPLICATE KEY(id)")
        before = self.session.catalog.table("analytics", "events")
        assert before is not None
        before_columns = [dict(column) for column in before["columns"]]
        before_create_sql = before["create_sql"]
        self.session.execute("INSERT INTO events (id, domain_id) VALUES (1, 'core')")

        with self.assertRaises(DorisError) as raised:
            self.session.execute(
                "ALTER TABLE events ADD COLUMN domain_id VARCHAR(255) NOT NULL DEFAULT ''")

        self.assertEqual(raised.exception.code, 1060)
        self.assertEqual(raised.exception.sqlstate, "42S21")
        self.assertIn("already exists", raised.exception.message)
        self.assertIn("domain_id", raised.exception.message)
        after = self.session.catalog.table("analytics", "events")
        assert after is not None
        self.assertEqual(after["columns"], before_columns)
        self.assertEqual(after["create_sql"], before_create_sql)
        self.assertEqual(self.session.execute("SELECT id, domain_id FROM events").rows,
                         [(1, "core")])

    def test_identical_duplicate_add_matches_column_name_case_insensitively(self) -> None:
        self.session.execute("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
        self.session.execute("ALTER TABLE events ADD COLUMN Domain_ID VARCHAR(255) NOT NULL DEFAULT ''")

        result = self.session.execute(
            "ALTER TABLE events ADD COLUMN domain_id VARCHAR(255) NOT NULL DEFAULT ''")

        self.assertEqual(result.affected_rows, 0)
        self.assertEqual(self.session.catalog.table("analytics", "events")["columns"][1]["name"],
                         "Domain_ID")

    def test_duplicate_add_column_implicitly_commits_and_noop_preserves_schema(self) -> None:
        self.session.execute("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
        self.session.execute("BEGIN")
        self.session.execute("ALTER TABLE events ADD COLUMN domain_id VARCHAR(255) NOT NULL DEFAULT ''")
        self.assertFalse(self.session.in_transaction)
        self.assertEqual(self.session.execute(
            "ALTER TABLE events ADD COLUMN domain_id VARCHAR(255) NOT NULL DEFAULT ''").affected_rows, 0)
        self.session.execute("ROLLBACK")

        self.assertEqual(self.session.catalog.table("analytics", "events")["columns"], [
            {"name": "id", "type": "INT", "nullable": True, "default": None},
            {"name": "domain_id", "type": "VARCHAR(255)", "nullable": False, "default": "''"}])

    def test_auto_increment_metadata_and_show_create_survive_column_rename(self) -> None:
        self.session.execute(
            "CREATE TABLE generated (id BIGINT NOT NULL AUTO_INCREMENT, value INT) "
            "DUPLICATE KEY(id)")
        record = self.session.catalog.table("analytics", "generated")
        self.assertIsNotNone(record)
        assert record is not None
        self.assertTrue(record["columns"][0]["auto_increment"])
        self.assertIn("auto_increment", self.session.execute(
            "DESC generated").rows[0][5])
        self.assertEqual(self.session.execute(
            "SELECT EXTRA FROM information_schema.columns "
            "WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='generated' "
            "AND COLUMN_NAME='id'").rows, [("auto_increment",)])

        self.session.execute("ALTER TABLE generated RENAME COLUMN id TO generated_id")

        record = self.session.catalog.table("analytics", "generated")
        assert record is not None
        self.assertTrue(record["columns"][0]["auto_increment"])
        self.assertIn("AUTO_INCREMENT", self.session.execute(
            "SHOW CREATE TABLE generated").rows[0][1])
        self.session.execute("ALTER TABLE generated ADD COLUMN note INT")
        self.assertTrue(self.session.catalog.table(
            "analytics", "generated")["columns"][0]["auto_increment"])
        self.assertEqual(self.session.execute(
            "INSERT INTO generated (value, note) VALUES (9, 3)").last_insert_id, 1)
        self.session.execute("ALTER TABLE generated DROP COLUMN note")
        self.assertEqual(self.session.execute(
            "INSERT INTO generated (value) VALUES (10)").last_insert_id, 2)

    def test_auto_increment_sequence_survives_table_rename(self) -> None:
        self.session.execute(
            "CREATE TABLE old_generated (id BIGINT NOT NULL AUTO_INCREMENT, value INT) "
            "UNIQUE KEY(id)")
        self.session.execute(
            "INSERT INTO old_generated (id, value) VALUES (25, 1)")
        self.session.execute("ALTER TABLE old_generated RENAME TO renamed_generated")

        self.assertIsNone(self.session.catalog.table("analytics", "old_generated"))
        renamed = self.session.catalog.table("analytics", "renamed_generated")
        self.assertIsNotNone(renamed)
        assert renamed is not None
        self.assertTrue(renamed["columns"][0]["auto_increment"])
        self.assertEqual(renamed["key_model"], "UNIQUE")
        self.assertIn("`renamed_generated`", self.session.execute(
            "SHOW CREATE TABLE renamed_generated").rows[0][1])
        self.assertEqual(self.session.execute(
            "INSERT INTO renamed_generated (value) VALUES (2)").last_insert_id, 26)

    def test_auto_increment_rejects_noninteger_and_multiple_columns(self) -> None:
        statements = (
            "CREATE TABLE bad_text (id VARCHAR(10) AUTO_INCREMENT) DUPLICATE KEY(id)",
            "CREATE TABLE bad_decimal (id DECIMAL(10,0) AUTO_INCREMENT) DUPLICATE KEY(id)",
            "CREATE TABLE bad_complex (id ARRAY<INT> AUTO_INCREMENT) DUPLICATE KEY(id)",
            ("CREATE TABLE bad_many (a INT AUTO_INCREMENT, b BIGINT AUTO_INCREMENT) "
             "DUPLICATE KEY(a)"),
        )
        for statement in statements:
            with self.subTest(statement=statement):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(statement)
                self.assertEqual(raised.exception.code, 1235)

    def test_auto_increment_column_cannot_be_dropped_or_added_late(self) -> None:
        self.session.execute(
            "CREATE TABLE generated (id INT AUTO_INCREMENT) DUPLICATE KEY(id)")
        for statement in (
                "ALTER TABLE generated DROP COLUMN id",
                "ALTER TABLE generated ADD COLUMN next_id INT AUTO_INCREMENT"):
            with self.subTest(statement=statement):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(statement)
                self.assertEqual(raised.exception.code, 1235)

    def test_usl_metadata_auto_increment_table_definitions(self) -> None:
        statements = (
            (
                "CREATE TABLE _meta_object_type ("
                "object_type_id VARCHAR(255) NOT NULL, id BIGINT NOT NULL AUTO_INCREMENT, "
                "table_name VARCHAR(255) NOT NULL, id_column VARCHAR(255) NOT NULL, "
                "description STRING NULL, domain_id VARCHAR(255) NOT NULL) "
                "UNIQUE KEY(object_type_id) DISTRIBUTED BY HASH(object_type_id) BUCKETS 1 "
                "PROPERTIES ('replication_num'='1')"),
            (
                "CREATE TABLE _meta_object_type_field ("
                "object_type_id VARCHAR(255) NOT NULL, field_name VARCHAR(255) NOT NULL, "
                "id BIGINT NOT NULL AUTO_INCREMENT, column_name VARCHAR(255) NOT NULL, "
                "column_type VARCHAR(255) NOT NULL, categorical TINYINT NOT NULL DEFAULT 0, "
                "description STRING NULL) UNIQUE KEY(object_type_id, field_name)"),
            (
                "CREATE TABLE _meta_link_type ("
                "link_type_id VARCHAR(255) NOT NULL, id BIGINT NOT NULL AUTO_INCREMENT, "
                "table_name VARCHAR(255) NOT NULL, src_column VARCHAR(255) NOT NULL, "
                "dst_column VARCHAR(255) NOT NULL, src_object_type_id VARCHAR(255) NOT NULL, "
                "dst_object_type_id VARCHAR(255) NOT NULL, storage_kind VARCHAR(32) NOT NULL, "
                "fk_object_type_id VARCHAR(255) NULL, fk_column VARCHAR(255) NULL, "
                "description STRING NULL, domain_id VARCHAR(255) NOT NULL) "
                "UNIQUE KEY(link_type_id)"),
            (
                "CREATE TABLE _meta_link_type_field ("
                "link_type_id VARCHAR(255) NOT NULL, field_name VARCHAR(255) NOT NULL, "
                "id BIGINT NOT NULL AUTO_INCREMENT, column_name VARCHAR(255) NOT NULL, "
                "column_type VARCHAR(255) NOT NULL, description STRING NULL) "
                "UNIQUE KEY(link_type_id, field_name)"),
        )
        for statement in statements:
            self.session.execute(statement)

        self.assertEqual(self.session.execute(
            "INSERT INTO _meta_object_type "
            "(object_type_id, table_name, id_column, description, domain_id) "
            "VALUES ('plant', 'plant', 'id', NULL, 'domain')").last_insert_id, 1)
        self.assertEqual(self.session.execute(
            "INSERT INTO _meta_object_type_field "
            "(object_type_id, field_name, column_name, column_type) "
            "VALUES ('plant', 'name', 'name', 'VARCHAR')").last_insert_id, 1)
        self.assertEqual(self.session.execute(
            "INSERT INTO _meta_link_type "
            "(link_type_id, table_name, src_column, dst_column, src_object_type_id, "
            "dst_object_type_id, storage_kind, domain_id) "
            "VALUES ('owns', 'owns', 'src', 'dst', 'plant', 'line', 'join', 'domain')"
        ).last_insert_id, 1)
        self.assertEqual(self.session.execute(
            "INSERT INTO _meta_link_type_field "
            "(link_type_id, field_name, column_name, column_type) "
            "VALUES ('owns', 'since', 'since', 'DATE')").last_insert_id, 1)

    def test_implicit_defaults_fill_omitted_usl_metadata_domain_id(self) -> None:
        self.session.execute(
            "CREATE TABLE _meta_object_type ("
            "object_type_id VARCHAR(255) NOT NULL, id BIGINT NOT NULL AUTO_INCREMENT, "
            "table_name VARCHAR(255) NOT NULL, id_column VARCHAR(255) NOT NULL, "
            "description STRING NULL, domain_id VARCHAR(255) NOT NULL) "
            "UNIQUE KEY(object_type_id)")

        # Unchanged USL init.sql shape: the explicit list omits NOT NULL domain_id.
        result = self.session.execute(
            "INSERT INTO _meta_object_type "
            "(object_type_id, table_name, id_column, description) "
            "VALUES ('plant', 'plant', 'id', NULL)")

        self.assertEqual(result.last_insert_id, 1)
        self.assertEqual(self.session.execute(
            "SELECT object_type_id, id, domain_id FROM _meta_object_type").rows,
            [("plant", 1, "")])

    def test_implicit_defaults_cover_values_select_parameters_and_multiple_rows(self) -> None:
        self.session.execute(
            "CREATE TABLE defaults (id INT NOT NULL, text_value VARCHAR(20) NOT NULL, "
            "int_value BOOLEAN NOT NULL, float_value DOUBLE NOT NULL, "
            "decimal_value DECIMAL(10,2) NOT NULL, large_value LARGEINT NOT NULL, "
            "nullable_value VARCHAR(20), explicit_default INT NOT NULL DEFAULT 7) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO defaults (id) VALUES (?), (?)", parameters=(1, 2))
        self.session.execute("INSERT INTO defaults (id) SELECT 3")

        # D-b5 写入侧全口径：隐式默认填充也走数值强制（DECIMAL(10,2) 的
        # 0 存 '0.00'；真实 Doris 对无默认值的 NOT NULL 列直接拒绝整个
        # INSERT——compat 的隐式填充是兼容行为）。
        self.assertEqual(self.session.execute(
            "SELECT id, text_value, int_value, float_value, decimal_value, large_value, "
            "nullable_value, explicit_default FROM defaults ORDER BY id").rows,
            [(1, "", 0, 0.0, "0.00", "0", None, 7),
             (2, "", 0, 0.0, "0.00", "0", None, 7),
             (3, "", 0, 0.0, "0.00", "0", None, 7)])

    def test_implicit_defaults_cover_compound_insert_select(self) -> None:
        self.session.execute("CREATE TABLE source (id INT) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO source VALUES (1), (2)")
        self.session.execute(
            "CREATE TABLE target (id INT NOT NULL, domain_id VARCHAR(20) NOT NULL) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO target (id) SELECT id FROM source UNION ALL SELECT 3")
        self.assertEqual(self.session.execute(
            "SELECT id, domain_id FROM target ORDER BY id").rows,
            [(1, ""), (2, ""), (3, "")])

    def test_implicit_defaults_preserve_null_default_unique_and_transaction_behavior(self) -> None:
        self.session.execute(
            "CREATE TABLE settings (id INT NOT NULL, label VARCHAR(20) NOT NULL, "
            "rank INT NOT NULL DEFAULT 7, optional VARCHAR(20)) UNIQUE KEY(id)")
        self.session.execute(
            "INSERT INTO settings (id, label, optional) VALUES (1, 'provided', NULL)")
        self.assertEqual(self.session.execute(
            "SELECT id, label, rank, optional FROM settings").rows,
            [(1, "provided", 7, None)])
        with self.assertRaises(DorisError):
            self.session.execute(
                "INSERT INTO settings (id, label, optional) VALUES (3, NULL, NULL)")

        self.session.execute("SET AUTOCOMMIT=0")
        self.session.execute("INSERT INTO settings (id) VALUES (2)")
        self.session.execute("ROLLBACK")
        self.assertEqual(self.session.execute("SELECT id FROM settings ORDER BY id").rows, [(1,)])

    def test_implicit_defaults_reject_omitted_date_before_any_row_changes(self) -> None:
        self.session.execute(
            "CREATE TABLE dated (id INT NOT NULL, created_at DATETIME NOT NULL, "
            "label VARCHAR(20) NOT NULL) DUPLICATE KEY(id)")
        with self.assertRaises(DorisError) as raised:
            self.session.execute("INSERT INTO dated (id) VALUES (1), (2)")

        self.assertEqual(raised.exception.code, 1364)
        self.assertIn("created_at", raised.exception.message)
        self.assertEqual(self.session.execute("SELECT * FROM dated").rows, [])

    def test_column_rename_updates_preserved_partition_and_distribution_columns(self) -> None:
        self.session.execute(
            "CREATE TABLE daily (id INT, day DATE) DUPLICATE KEY(id) "
            "PARTITION BY RANGE(day) "
            "(PARTITION p1 VALUES LESS THAN ('2025-01-01')) "
            "DISTRIBUTED BY HASH(id) BUCKETS 4")

        self.session.execute("ALTER TABLE daily RENAME COLUMN day TO event_day")
        self.session.execute("ALTER TABLE daily RENAME COLUMN id TO row_id")

        create_sql = self.session.execute("SHOW CREATE TABLE daily").rows[0][1]
        self.assertIn("PARTITION BY RANGE(event_day)", create_sql)
        self.assertIn("DISTRIBUTED BY HASH(row_id)", create_sql)
        self.assertNotIn("RANGE(day)", create_sql)
        self.assertNotIn("HASH(id)", create_sql)

    def test_default_string_keywords_are_not_parsed_as_constraints(self) -> None:
        self.session.execute(
            "CREATE TABLE defaults (id INT, value VARCHAR(80) "
            "DEFAULT 'NULL NOT NULL UNSIGNED') DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO defaults (id) VALUES (1)")
        self.assertEqual(self.session.execute("SELECT value FROM defaults").rows,
                         [("NULL NOT NULL UNSIGNED",)])

    def test_alter_column_lookup_is_case_insensitive_and_preserves_spelling(self) -> None:
        self.session.execute(
            "CREATE TABLE events (OrderID INT, DisplayName VARCHAR(20)) "
            "DUPLICATE KEY(OrderID)")

        self.assertEqual(self.session.execute(
            "ALTER TABLE events ADD COLUMN displayname VARCHAR(20)").affected_rows, 0)

        self.session.execute(
            "ALTER TABLE events RENAME COLUMN dIsPlAyNaMe TO Category")
        create_sql = self.session.execute("SHOW CREATE TABLE events").rows[0][1]
        self.assertIn("`OrderID` INT", create_sql)
        self.assertIn("`Category` VARCHAR(20)", create_sql)
        self.assertNotIn("DisplayName", create_sql)

        self.session.execute("ALTER TABLE events DROP COLUMN cAtEgOrY")

        create_sql = self.session.execute("SHOW CREATE TABLE events").rows[0][1]
        self.assertNotIn("Category", create_sql)

    def test_duplicate_key_column_cannot_be_dropped(self) -> None:
        self.session.execute(
            "CREATE TABLE events (id INT, label VARCHAR(20)) DUPLICATE KEY(id)")
        with self.assertRaises(DorisError) as raised:
            self.session.execute("ALTER TABLE events DROP COLUMN id")
        self.assertEqual(raised.exception.code, 1235)

    def test_unique_key_creates_sqlite_unique_constraint(self) -> None:
        self.session.execute(
            "CREATE TABLE settings (tenant_id INT NOT NULL, name VARCHAR(20) NOT NULL, "
            "value VARCHAR(20)) UNIQUE KEY(tenant_id, name)")

        record = self.session.catalog.table("analytics", "settings")

        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["key_model"], "UNIQUE")
        indexes = self.conn.execute(
            f"PRAGMA index_list('{record['physical']}')").fetchall()
        self.assertTrue(any(index[2] for index in indexes))

    def test_unique_key_resolves_column_names_case_insensitively(self) -> None:
        self.session.execute(
            "CREATE TABLE settings (TenantID INT NOT NULL, Name VARCHAR(20) NOT NULL) "
            "UNIQUE KEY(tenantid, name)")

        record = self.session.catalog.table("analytics", "settings")

        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["key_columns"], ["TenantID", "Name"])

    def test_usl_metadata_unique_key_contract(self) -> None:
        self.session.execute(
            "CREATE TABLE _meta_object_type (object_type_id VARCHAR(128) NOT NULL, "
            "table_name VARCHAR(128) NOT NULL, description TEXT) "
            "UNIQUE KEY(object_type_id)")
        self.session.execute(
            "INSERT INTO _meta_object_type VALUES "
            "('plant', 'plant_v1', 'old metadata')")
        self.session.execute(
            "INSERT INTO _meta_object_type VALUES "
            "('plant', 'plant_v2', 'replacement metadata')")

        self.assertEqual(
            self.session.execute(
                "SELECT object_type_id, table_name, description "
                "FROM _meta_object_type").rows,
            [("plant", "plant_v2", "replacement metadata")])

        self.session.execute(
            "CREATE TABLE plant (id INT, name VARCHAR(128)) DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO plant VALUES (1, 'alpha'), (1, 'beta')")

        self.assertEqual(
            self.session.execute("SELECT id, name FROM plant ORDER BY name").rows,
            [(1, "alpha"), (1, "beta")])

    def test_unique_key_rejects_nullable_and_complex_key_columns(self) -> None:
        for statement in (
            "CREATE TABLE nullable_key (id INT NULL, value VARCHAR(20)) UNIQUE KEY(id)",
            "CREATE TABLE complex_key (id ARRAY<INT> NOT NULL) UNIQUE KEY(id)",
        ):
            with self.subTest(statement=statement):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(statement)
                self.assertEqual(raised.exception.code, 1235)
        self.session.execute(
            "CREATE TABLE implicit_not_null (id INT, value VARCHAR(20)) UNIQUE KEY(id)")
        desc = self.session.execute("DESC implicit_not_null").rows
        self.assertEqual(desc[0][2], "NO")
        self.assertEqual(desc[1][2], "YES")

    def test_create_table_and_ctas_accept_buckets_auto(self) -> None:
        self.session.execute(
            "CREATE TABLE link_auto (`src_id` BIGINT NOT NULL, `dst_id` BIGINT NOT NULL) "
            "UNIQUE KEY(`src_id`, `dst_id`) DISTRIBUTED BY HASH(`src_id`) BUCKETS AUTO "
            "PROPERTIES(\"replication_num\" = \"1\")")
        self.session.execute("INSERT INTO link_auto VALUES (1, 10)")
        self.session.execute(
            "CREATE TABLE link_auto_copy DISTRIBUTED BY HASH(`src_id`) BUCKETS AUTO "
            "AS SELECT `src_id`, `dst_id` FROM link_auto")
        self.assertEqual(
            self.session.execute("SELECT `src_id`, `dst_id` FROM link_auto_copy").rows,
            [(1, 10)])

    def test_unique_key_rejects_repeated_key_columns(self) -> None:
        with self.assertRaises(DorisError) as raised:
            self.session.execute(
                "CREATE TABLE items (id INT NOT NULL) UNIQUE KEY(id, id)")
        self.assertEqual(raised.exception.code, 1064)

    def test_unique_key_rejects_malformed_key_columns(self) -> None:
        for declaration in ("id unexpected", "id,"):
            with self.subTest(declaration=declaration):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(
                        "CREATE TABLE items (id INT NOT NULL) "
                        f"UNIQUE KEY({declaration})")
                self.assertEqual(raised.exception.code, 1064)

    def test_rename_unique_key_column_preserves_show_create_key_model(self) -> None:
        self.session.execute(
            "CREATE TABLE settings (tenant_id INT NOT NULL, name VARCHAR(20) NOT NULL) "
            "UNIQUE KEY(tenant_id, name)")

        self.session.execute("ALTER TABLE settings RENAME COLUMN tenant_id TO account_id")

        create_sql = self.session.execute("SHOW CREATE TABLE settings").rows[0][1]
        self.assertIn("\nUNIQUE KEY(`account_id`, `name`)", create_sql)
        self.assertNotIn("\nDUPLICATE KEY(", create_sql)
        self.assertNotIn("\nAGGREGATE KEY(", create_sql)

    def test_add_named_unique_constraint_matching_unique_key_is_idempotent(self) -> None:
        self.session.execute(
            "CREATE TABLE settings (tenant_id INT NOT NULL, name VARCHAR(20) NOT NULL) "
            "UNIQUE KEY(tenant_id, name)")

        self.session.execute(
            "ALTER TABLE settings ADD CONSTRAINT uq_settings UNIQUE (tenant_id, name)")
        self.session.execute(
            "ALTER TABLE settings ADD CONSTRAINT uq_settings UNIQUE (tenant_id, name)")

        constraints = self.session.catalog.constraints("analytics", "settings")
        self.assertEqual(len(constraints), 1)
        self.assertEqual(constraints[0]["name"], "uq_settings")
        self.assertEqual(constraints[0]["constraint_type"], "UNIQUE")
        self.assertEqual(constraints[0]["columns"], ["tenant_id", "name"])
        create_sql = self.session.execute("SHOW CREATE TABLE settings").rows[0][1]
        self.assertIn("CONSTRAINT `uq_settings` UNIQUE (`tenant_id`, `name`)", create_sql)

    def test_additional_unique_constraint_creates_enforced_local_index(self) -> None:
        self.session.execute(
            "CREATE TABLE users (id INT NOT NULL, email VARCHAR(100), "
            "username VARCHAR(40)) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO users VALUES (1, 'a@example.test', 'alice')")

        self.session.execute(
            "ALTER TABLE users ADD CONSTRAINT uq_email UNIQUE (email)")

        record = self.session.catalog.table("analytics", "users")
        assert record is not None
        indexes = self.conn.execute(
            f"PRAGMA index_list('{record['physical']}')").fetchall()
        self.assertTrue(any(row[2] for row in indexes))
        with self.assertRaises(DorisError) as duplicate:
            self.session.execute(
                "INSERT INTO users VALUES (2, 'a@example.test', 'bob')")
        self.assertEqual(duplicate.exception.code, 1062)
        self.assertEqual(self.session.execute(
            "SELECT id, username FROM users").rows, [(1, "alice")])
        constraints = self.session.catalog.constraints("analytics", "users")
        self.assertEqual(constraints[0]["columns"], ["email"])
        self.assertIn("CONSTRAINT `uq_email` UNIQUE (`email`)",
                      self.session.execute("SHOW CREATE TABLE users").rows[0][1])

    def test_add_unique_constraint_validates_before_mutation(self) -> None:
        self.session.execute(
            "CREATE TABLE users (id INT NOT NULL, email VARCHAR(100), "
            "username VARCHAR(40)) DUPLICATE KEY(id)")
        invalid = (
            ("ALTER TABLE users ADD CONSTRAINT uq_unknown UNIQUE (missing)", 1072),
            ("ALTER TABLE users ADD CONSTRAINT uq_empty UNIQUE ()", 1064),
            ("ALTER TABLE users ADD CONSTRAINT uq_repeat UNIQUE (email, email)", 1064),
            ("ALTER TABLE users ADD CONSTRAINT uq_bad CHECK (id > 0)", 1235),
        )
        for statement, code in invalid:
            with self.subTest(statement=statement):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(statement)
                self.assertEqual(raised.exception.code, code)
        self.session.execute(
            "ALTER TABLE users ADD CONSTRAINT uq_name UNIQUE (email)")
        with self.assertRaises(DorisError) as conflict:
            self.session.execute(
                "ALTER TABLE users ADD CONSTRAINT uq_name UNIQUE (username)")
        self.assertEqual(conflict.exception.code, 1061)
        self.assertEqual([item["columns"] for item in
                          self.session.catalog.constraints("analytics", "users")],
                         [["email"]])

    def test_duplicate_data_rolls_back_unique_index_and_catalog_metadata(self) -> None:
        self.session.execute(
            "CREATE TABLE users (id INT NOT NULL, email VARCHAR(100)) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "INSERT INTO users VALUES (1, 'same@example.test'), (2, 'same@example.test')")
        record = self.session.catalog.table("analytics", "users")
        assert record is not None
        indexes_before = self.conn.execute(
            f"PRAGMA index_list('{record['physical']}')").fetchall()

        with self.assertRaises(DorisError) as raised:
            self.session.execute(
                "ALTER TABLE users ADD CONSTRAINT uq_email UNIQUE (email)")

        self.assertEqual(raised.exception.code, 1062)
        self.assertEqual(self.session.catalog.constraints("analytics", "users"), [])
        self.assertEqual(self.conn.execute(
            f"PRAGMA index_list('{record['physical']}')").fetchall(), indexes_before)

    def test_unique_constraint_catalog_failure_rolls_back_local_index(self) -> None:
        self.session.execute(
            "CREATE TABLE users (id INT NOT NULL, email VARCHAR(100)) "
            "DUPLICATE KEY(id)")
        record = self.session.catalog.table("analytics", "users")
        assert record is not None
        self.conn.execute(
            "CREATE TRIGGER reject_constraint_metadata "
            "BEFORE INSERT ON _doris_catalog_constraints BEGIN "
            "SELECT RAISE(ABORT, 'blocked for test'); END")

        with self.assertRaises(DorisError):
            self.session.execute(
                "ALTER TABLE users ADD CONSTRAINT uq_email UNIQUE (email)")

        self.assertEqual(self.session.catalog.constraints("analytics", "users"), [])
        self.assertEqual(self.conn.execute(
            f"PRAGMA index_list('{record['physical']}')").fetchall(), [])

    def test_unique_constraint_tracks_column_and_table_renames(self) -> None:
        self.session.execute(
            "CREATE TABLE users (id INT NOT NULL, email VARCHAR(100)) "
            "DUPLICATE KEY(id)")
        self.session.execute("ALTER TABLE users ADD CONSTRAINT uq_email UNIQUE (email)")

        self.session.execute("ALTER TABLE users RENAME COLUMN email TO address")
        self.assertEqual(self.session.catalog.constraints(
            "analytics", "users")[0]["columns"], ["address"])
        self.session.execute("ALTER TABLE users RENAME TO accounts")
        self.assertEqual(self.session.catalog.constraints(
            "analytics", "accounts")[0]["name"], "uq_email")
        self.assertIn("UNIQUE (`address`)",
                      self.session.execute("SHOW CREATE TABLE accounts").rows[0][1])
        self.session.execute(
            "CREATE TABLE users (id INT NOT NULL, email VARCHAR(100)) "
            "DUPLICATE KEY(id)")
        self.session.execute(
            "ALTER TABLE users ADD CONSTRAINT uq_email UNIQUE (email)")
        self.assertEqual(self.session.catalog.constraints(
            "analytics", "users")[0]["columns"], ["email"])

    def test_partition_distribution_and_properties_are_accepted_but_ignored(self) -> None:
        self.session.execute(
            "CREATE TABLE daily (id INT, day DATE) ENGINE=OLAP "
            "DUPLICATE KEY(id) "
            "PARTITION BY RANGE(day) (PARTITION p1 VALUES LESS THAN ('2025-01-01')) "
            "DISTRIBUTED BY HASH(id) BUCKETS 4 "
            "PROPERTIES ('replication_num'='1')")
        self.session.execute("INSERT INTO daily VALUES (1, '2024-01-01')")
        self.assertEqual(self.session.execute("SELECT COUNT(*) FROM daily").rows, [(1,)])

    def test_show_create_preserves_accepted_options_after_alter(self) -> None:
        self.session.execute(
            "CREATE TABLE daily (id INT, day DATE) ENGINE=OLAP "
            "DUPLICATE KEY(id) "
            "PARTITION BY RANGE(day) (PARTITION p1 VALUES LESS THAN ('2025-01-01')) "
            "DISTRIBUTED BY HASH(id) BUCKETS 4 "
            "PROPERTIES ('replication_num'='1')")

        self.session.execute("ALTER TABLE daily ADD COLUMN label VARCHAR(20)")

        create_sql = self.session.execute("SHOW CREATE TABLE daily").rows[0][1]
        self.assertIn("ENGINE=OLAP", create_sql)
        self.assertIn(
            "PARTITION BY RANGE(day) (PARTITION p1 VALUES LESS THAN ('2025-01-01'))",
            create_sql)
        self.assertIn("DISTRIBUTED BY HASH(id) BUCKETS 4", create_sql)
        self.assertIn("PROPERTIES ('replication_num'='1')", create_sql)

    def test_modify_column_accepts_integer_and_decimal_widening(self) -> None:
        self.session.execute(
            "CREATE TABLE measures (id INT NOT NULL, count_value INT, "
            "amount DECIMAL(10,2)) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO measures VALUES (1, 123, 12.34)")

        self.session.execute(
            "ALTER TABLE measures MODIFY COLUMN count_value BIGINT NULL")
        self.session.execute(
            "ALTER TABLE measures MODIFY COLUMN amount DECIMAL(12,3) NULL")

        record = self.session.catalog.table("analytics", "measures")
        assert record is not None
        self.assertEqual(record["columns"][1]["type"], "BIGINT")
        self.assertEqual(record["columns"][2]["type"], "DECIMAL(12,3)")
        self.assertEqual(self.session.execute(
            "SELECT count_value, amount FROM measures").rows, [(123, "12.34")])

    def test_modify_column_sets_not_null_when_existing_rows_are_valid(self) -> None:
        self.session.execute(
            "CREATE TABLE guarded (id INT NOT NULL, value VARCHAR(20) NULL) "
            "DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO guarded VALUES (1, 'present')")

        self.session.execute(
            "ALTER TABLE guarded MODIFY COLUMN value VARCHAR(20) NOT NULL")

        record = self.session.catalog.table("analytics", "guarded")
        assert record is not None
        self.assertFalse(record["columns"][1]["nullable"])
        with self.assertRaises(DorisError):
            self.session.execute("INSERT INTO guarded (id, value) VALUES (2, NULL)")
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM guarded").rows, [(1, "present")])

    def test_modify_column_relaxes_nullability_and_preserves_catalog_state(self) -> None:
        self.session.execute(
            "CREATE TABLE domains (id BIGINT NOT NULL AUTO_INCREMENT, "
            "domain_id VARCHAR(255) NOT NULL DEFAULT 'unknown' COMMENT 'domain label', "
            "email VARCHAR(100) NOT NULL DEFAULT 'missing' COMMENT 'email label', "
            "note VARCHAR(40) DEFAULT 'new' COMMENT 'note label') UNIQUE KEY(id)")
        self.session.execute(
            "ALTER TABLE domains ADD CONSTRAINT uq_email UNIQUE (email)")
        self.session.execute(
            "INSERT INTO domains (id, domain_id, email, note) "
            "VALUES (25, 'tenant-a', 'a@example.test', 'kept')")
        before = self.session.catalog.table("analytics", "domains")
        assert before is not None
        sequence_before = self.session.catalog.auto_increment_high_watermark(before["physical"])

        self.session.execute(
            "ALTER TABLE domains MODIFY COLUMN domain_id VARCHAR(255) NULL")

        record = self.session.catalog.table("analytics", "domains")
        assert record is not None
        self.assertEqual(record["key_model"], "UNIQUE")
        self.assertEqual(record["key_columns"], ["id"])
        self.assertTrue(record["columns"][1]["nullable"])
        self.assertEqual(record["columns"][1]["default"], "'unknown'")
        self.assertEqual(record["columns"][1]["comment"], "domain label")
        self.assertTrue(record["columns"][0]["auto_increment"])
        self.assertEqual(record["columns"][2]["default"], "'missing'")
        self.assertEqual(record["columns"][2]["comment"], "email label")
        self.assertEqual(record["columns"][3]["default"], "'new'")
        self.assertEqual(record["columns"][3]["comment"], "note label")
        named_constraint = self.session.catalog.constraints("analytics", "domains")[0]
        self.assertEqual(named_constraint["columns"], ["email"])
        self.assertIsNotNone(named_constraint["index_name"])
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
            (named_constraint["index_name"],)).fetchone())
        indexes = self.conn.execute(
            f"PRAGMA index_list('{record['physical']}')").fetchall()
        self.assertTrue(any(row[2] for row in indexes))
        self.assertEqual(self.session.catalog.auto_increment_high_watermark(record["physical"]),
                         sequence_before)
        self.assertEqual(self.session.execute(
            "SELECT id, domain_id, email, note FROM domains" ).rows,
            [(25, "tenant-a", "a@example.test", "kept")])
        self.session.execute(
            "INSERT INTO domains (domain_id, email) VALUES (NULL, 'b@example.test')")
        self.assertEqual(self.session.execute(
            "SELECT id, domain_id FROM domains ORDER BY id").rows,
            [(25, "tenant-a"), (26, None)])
        with self.assertRaises(DorisError) as duplicate:
            self.session.execute(
                "INSERT INTO domains (id, domain_id, email) "
                "VALUES (27, 'tenant-c', 'a@example.test')")
        self.assertEqual(duplicate.exception.code, 1062)

    def test_modify_column_allows_widening_same_affinity_and_default_change(self) -> None:
        self.session.execute(
            "CREATE TABLE labels (id INT NOT NULL, title VARCHAR(20) DEFAULT 'old') "
            "DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO labels VALUES (1, 'kept')")

        self.session.execute(
            "ALTER TABLE labels MODIFY COLUMN title VARCHAR(80) DEFAULT 'new'")

        record = self.session.catalog.table("analytics", "labels")
        assert record is not None
        self.assertEqual(record["columns"][1]["type"], "VARCHAR(80)")
        self.assertEqual(record["columns"][1]["default"], "'new'")
        self.assertEqual(self.session.execute(
            "SELECT id, title FROM labels").rows, [(1, "kept")])
        self.session.execute("INSERT INTO labels (id) VALUES (2)")
        self.assertEqual(self.session.execute(
            "SELECT title FROM labels WHERE id=2").rows, [("new",)])

    def test_modify_column_rejects_unsafe_changes_without_mutation(self) -> None:
        self.session.execute(
            "CREATE TABLE guarded (id INT NOT NULL, code VARCHAR(40) NOT NULL, "
            "value INT NULL) UNIQUE KEY(id)")
        self.session.execute(
            "ALTER TABLE guarded ADD CONSTRAINT uq_code UNIQUE (code)")
        self.session.execute("INSERT INTO guarded VALUES (1, 'x', NULL)")
        before_record = self.session.catalog.table("analytics", "guarded")
        assert before_record is not None
        before_sql = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
            (before_record["physical"],)).fetchone()[0]

        for statement in (
                "ALTER TABLE guarded MODIFY COLUMN id BIGINT NOT NULL",
                "ALTER TABLE guarded MODIFY COLUMN code VARCHAR(20) NOT NULL",
                "ALTER TABLE guarded MODIFY COLUMN code INT NOT NULL",
                "ALTER TABLE guarded MODIFY COLUMN value INT NOT NULL",
                "ALTER TABLE guarded MODIFY COLUMN missing INT NULL"):
            with self.subTest(statement=statement), self.assertRaises(DorisError):
                self.session.execute(statement)
            after = self.session.catalog.table("analytics", "guarded")
            assert after is not None
            self.assertEqual(after, before_record)
            self.assertEqual(self.conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                (before_record["physical"],)).fetchone()[0], before_sql)
            self.assertEqual(self.session.execute(
                "SELECT id, code, value FROM guarded").rows, [(1, "x", None)])
            self.assertEqual(len(self.session.catalog.constraints("analytics", "guarded")), 1)

    def test_modify_column_rebuild_rolls_back_when_catalog_update_fails(self) -> None:
        self.session.execute(
            "CREATE TABLE guarded (id INT NOT NULL, value VARCHAR(20) DEFAULT 'x') "
            "DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO guarded VALUES (1, 'kept')")
        record = self.session.catalog.table("analytics", "guarded")
        assert record is not None
        self.conn.execute(
            "CREATE TRIGGER reject_modify_metadata BEFORE UPDATE ON _doris_catalog_tables "
            "WHEN OLD.database_name='analytics' AND OLD.name='guarded' BEGIN "
            "SELECT RAISE(ABORT, 'blocked for test'); END")

        with self.assertRaises(DorisError):
            self.session.execute(
                "ALTER TABLE guarded MODIFY COLUMN value VARCHAR(50) NULL")

        restored = self.session.catalog.table("analytics", "guarded")
        assert restored is not None
        self.assertEqual(restored, record)
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM guarded").rows, [(1, "kept")])
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name LIKE '_doris_rebuild_%'")
            .fetchone())

    def test_modify_column_implicitly_commits_under_autocommit_off(self) -> None:
        self.session.execute(
            "CREATE TABLE domains (id INT NOT NULL, domain_id VARCHAR(255) NOT NULL) "
            "UNIQUE KEY(id)")
        self.session.execute("INSERT INTO domains VALUES (1, 'tenant-a')")
        self.session.execute("SET AUTOCOMMIT=0")

        self.session.execute(
            "ALTER TABLE domains MODIFY COLUMN domain_id VARCHAR(255) NULL")
        self.assertFalse(self.session.autocommit)
        self.assertFalse(self.session.in_transaction)
        self.assertTrue(self.session.catalog.table("analytics", "domains")["columns"][1]["nullable"])
        self.session.execute("ROLLBACK")

        record = self.session.catalog.table("analytics", "domains")
        assert record is not None
        self.assertTrue(record["columns"][1]["nullable"])
        self.assertEqual(self.session.execute(
            "SELECT id, domain_id FROM domains").rows, [(1, "tenant-a")])
        self.session.execute("INSERT INTO domains (id, domain_id) VALUES (2, NULL)")
        self.session.execute("ROLLBACK")
        self.assertEqual(
            self.session.execute("SELECT id, domain_id FROM domains").rows,
            [(1, "tenant-a")])

    def test_modify_column_change_commits_immediately_without_explicit_commit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqliteany_doris_modify_") as tmp:
            path = Path(tmp) / "doris.db"
            session = DorisSession(sqlite3.connect(path, isolation_level=None))
            try:
                session.execute("CREATE DATABASE analytics")
                session.execute("USE analytics")
                session.execute(
                    "CREATE TABLE domains (id INT NOT NULL, domain_id VARCHAR(255) NOT NULL) "
                    "UNIQUE KEY(id)")
                session.execute("INSERT INTO domains VALUES (1, 'tenant-a')")
                session.execute("SET AUTOCOMMIT=0")
                session.execute(
                    "ALTER TABLE domains MODIFY COLUMN domain_id VARCHAR(255) NULL")
                self.assertFalse(session.autocommit)
                self.assertFalse(session.in_transaction)
            finally:
                session.close()

            reopened = DorisSession(sqlite3.connect(path, isolation_level=None))
            try:
                reopened.execute("USE analytics")
                record = reopened.catalog.table("analytics", "domains")
                assert record is not None
                self.assertTrue(record["columns"][1]["nullable"])
                self.assertEqual(reopened.execute(
                    "SELECT domain_id FROM domains").rows, [("tenant-a",)])
                reopened.execute("INSERT INTO domains (id, domain_id) VALUES (2, NULL)")
                self.assertEqual(reopened.execute(
                    "SELECT COUNT(*) FROM domains WHERE domain_id IS NULL").rows, [(1,)])
            finally:
                reopened.close()

    def test_replace_with_table_moves_source_data_metadata_and_indexes(self) -> None:
        self.session.execute(
            "CREATE TABLE target (id INT NOT NULL, old_value VARCHAR(20)) "
            "DUPLICATE KEY(id)")
        self.session.execute("ALTER TABLE target ADD CONSTRAINT uq_old UNIQUE (old_value)")
        self.session.execute("INSERT INTO target VALUES (90, 'discarded')")
        self.session.execute(
            "CREATE TABLE staging (id BIGINT NOT NULL AUTO_INCREMENT, "
            "code VARCHAR(20) NOT NULL, value VARCHAR(20)) UNIQUE KEY(id)")
        self.session.execute("ALTER TABLE staging ADD CONSTRAINT uq_code UNIQUE (code)")
        self.session.execute(
            "INSERT INTO staging (id, code, value) VALUES (40, 'kept', 'source')")
        source = self.session.catalog.table("analytics", "staging")
        assert source is not None
        source_physical = source["physical"]
        source_constraint = self.session.catalog.constraints("analytics", "staging")[0]

        self.session.execute(
            "ALTER TABLE analytics.target REPLACE WITH TABLE analytics.staging "
            "PROPERTIES('swap'='False')")

        target = self.session.catalog.table("analytics", "target")
        self.assertIsNotNone(target)
        assert target is not None
        self.assertEqual(target["key_model"], "UNIQUE")
        self.assertEqual(target["columns"], source["columns"])
        self.assertEqual(self.session.execute(
            "SELECT id, code, value FROM target").rows, [(40, "kept", "source")])
        self.assertIsNone(self.session.catalog.table("analytics", "staging"))
        self.assertEqual(self.session.execute(
            "DROP TABLE IF EXISTS staging").affected_rows, 0)
        self.assertEqual(self.session.catalog.constraints("analytics", "target"), [
            {**source_constraint, "name": "uq_code"}])
        self.assertEqual(self.session.catalog.constraints("analytics", "staging"), [])
        self.assertEqual(self.session.catalog.constraints("analytics", "target")[0]["index_name"],
                         source_constraint["index_name"])
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (source_physical,)).fetchone())
        indexes = self.conn.execute(
            f"PRAGMA index_list('{target['physical']}')").fetchall()
        self.assertTrue(any(row[1] == source_constraint["index_name"] and row[2]
                            for row in indexes))
        self.assertTrue(target["columns"][0]["auto_increment"])
        self.assertIn("\nUNIQUE KEY(`id`)", self.session.execute(
            "SHOW CREATE TABLE target").rows[0][1])
        self.assertIn("CONSTRAINT `uq_code` UNIQUE (`code`)",
                      self.session.execute("SHOW CREATE TABLE target").rows[0][1])
        self.assertNotIn("uq_old", self.session.execute(
            "SHOW CREATE TABLE target").rows[0][1])
        self.assertEqual(self.session.execute(
            "INSERT INTO target (code, value) VALUES ('next', 'after')").last_insert_id,
            41)

    def test_replace_with_duplicate_source_replaces_unique_target(self) -> None:
        self.session.execute(
            "CREATE TABLE target (id INT NOT NULL, value VARCHAR(20)) UNIQUE KEY(id)")
        self.session.execute("INSERT INTO target VALUES (1, 'old')")
        self.session.execute(
            "CREATE TABLE staging (id INT, value VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO staging VALUES (2, 'first'), (2, 'second')")

        self.session.execute(
            "ALTER TABLE target REPLACE WITH TABLE staging PROPERTIES ('swap' = 'false')")

        target = self.session.catalog.table("analytics", "target")
        assert target is not None
        self.assertEqual(target["key_model"], "DUPLICATE")
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM target ORDER BY value").rows,
            [(2, "first"), (2, "second")])
        self.assertIsNone(self.session.catalog.table("analytics", "staging"))

    def test_replace_with_table_implicitly_commits_both_names(self) -> None:
        self.session.execute(
            "CREATE TABLE target (id INT, value VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO target VALUES (1, 'target')")
        self.session.execute(
            "CREATE TABLE staging (id INT, value VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO staging VALUES (2, 'staging')")
        self.session.execute("SET AUTOCOMMIT=0")

        self.session.execute(
            "ALTER TABLE target REPLACE WITH TABLE staging PROPERTIES('swap'='False')")
        self.assertFalse(self.session.autocommit)
        self.assertFalse(self.session.in_transaction)
        self.assertIsNone(self.session.catalog.table("analytics", "staging"))
        self.session.execute("ROLLBACK")

        self.assertEqual(self.session.execute(
            "SELECT id, value FROM target").rows, [(2, "staging")])
        self.assertIsNone(self.session.catalog.table("analytics", "staging"))

    def test_replace_with_table_rejects_unsupported_options_and_invalid_relations(self) -> None:
        self.session.execute(
            "CREATE TABLE target (id INT) DUPLICATE KEY(id)")
        self.session.execute(
            "CREATE TABLE staging (id INT) DUPLICATE KEY(id)")
        rejected = (
            ("ALTER TABLE target REPLACE WITH TABLE staging PROPERTIES('swap'='Maybe')",
             "swap"),
            ("ALTER TABLE target REPLACE WITH TABLE staging PROPERTIES('other'='False')",
             "属性"),
            (("ALTER TABLE target REPLACE WITH TABLE staging PARTITION(p0) "
              "PROPERTIES('swap'='False')"), "partition"),
            (("ALTER TABLE target REPLACE WITH TABLE staging TABLET(1) "
              "PROPERTIES('swap'='False')"), "tablet"),
            ("ALTER TABLE target REPLACE WITH TABLE missing PROPERTIES('swap'='False')",
             "missing"),
            (("ALTER TABLE analytics.target REPLACE WITH TABLE other.staging "
              "PROPERTIES('swap'='False')"), "同一逻辑数据库"),
            ("ALTER TABLE target REPLACE WITH TABLE target PROPERTIES('swap'='False')",
             "不同表"),
        )
        for statement, message in rejected:
            with self.subTest(statement=statement):
                with self.assertRaises(DorisError) as raised:
                    self.session.execute(statement)
                self.assertIn(message, raised.exception.message.lower())
                self.assertEqual(self.session.execute(
                    "SELECT COUNT(*) FROM target").rows, [(0,)])
                self.assertIsNotNone(self.session.catalog.table("analytics", "staging"))

    def test_replace_with_table_rejects_missing_target(self) -> None:
        self.session.execute(
            "CREATE TABLE staging (id INT) DUPLICATE KEY(id)")
        with self.assertRaises(DorisError) as raised:
            self.session.execute(
                "ALTER TABLE missing REPLACE WITH TABLE staging "
                "PROPERTIES('swap'='False')")
        self.assertEqual(raised.exception.code, 1146)
        self.assertIsNotNone(self.session.catalog.table("analytics", "staging"))

    def test_replace_with_table_catalog_failure_restores_old_target_and_source(self) -> None:
        self.session.execute(
            "CREATE TABLE target (id INT, value VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO target VALUES (1, 'old target')")
        self.session.execute(
            "CREATE TABLE staging (id INT, value VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO staging VALUES (2, 'source')")
        target_before = self.session.catalog.table("analytics", "target")
        source_before = self.session.catalog.table("analytics", "staging")
        self.conn.execute(
            "CREATE TRIGGER reject_replace_metadata BEFORE UPDATE ON _doris_catalog_tables "
            "WHEN OLD.database_name='analytics' AND OLD.name='target' BEGIN "
            "SELECT RAISE(ABORT, 'blocked for test'); END")

        with self.assertRaises(DorisError):
            self.session.execute(
                "ALTER TABLE target REPLACE WITH TABLE staging PROPERTIES('swap'='False')")

        self.assertEqual(self.session.catalog.table("analytics", "target"), target_before)
        self.assertEqual(self.session.catalog.table("analytics", "staging"), source_before)
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM target").rows, [(1, "old target")])
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM staging").rows, [(2, "source")])

    def test_replace_with_table_unqualified_source_uses_target_database(self) -> None:
        self.session.execute("CREATE DATABASE ontology")
        self.session.execute("CREATE DATABASE ontology_dw")
        self.session.execute("USE ontology")
        self.session.execute(
            "CREATE TABLE ontology.staging (id INT, value VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO ontology.staging VALUES (99, 'wrong-db')")
        self.session.execute(
            "CREATE TABLE ontology_dw.target (id INT, old_value VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO ontology_dw.target VALUES (1, 'old')")
        self.session.execute(
            "CREATE TABLE ontology_dw.staging (id INT NOT NULL, value VARCHAR(20)) UNIQUE KEY(id)")
        self.session.execute("ALTER TABLE ontology_dw.staging ADD CONSTRAINT uq_val UNIQUE (value)")
        self.session.execute("INSERT INTO ontology_dw.staging VALUES (2, 'new')")
        source_meta = self.session.catalog.table("ontology_dw", "staging")
        assert source_meta is not None

        self.session.execute(
            "ALTER TABLE ontology_dw.target REPLACE WITH TABLE staging "
            "PROPERTIES('swap' = 'False')")

        target = self.session.catalog.table("ontology_dw", "target")
        assert target is not None
        self.assertEqual(target["key_model"], "UNIQUE")
        self.assertEqual(target["columns"], source_meta["columns"])
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM ontology_dw.target").rows, [(2, "new")])
        self.assertEqual(
            [c["name"] for c in self.session.catalog.constraints("ontology_dw", "target")],
            ["uq_val"])
        self.assertIsNone(self.session.catalog.table("ontology_dw", "staging"))
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM ontology.staging").rows, [(99, "wrong-db")])

    def test_replace_with_table_rejects_cross_database_qualified_source(self) -> None:
        self.session.execute("CREATE DATABASE ontology")
        self.session.execute("CREATE DATABASE ontology_dw")
        self.session.execute("USE ontology")
        self.session.execute(
            "CREATE TABLE ontology_dw.target (id INT, value VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO ontology_dw.target VALUES (1, 'old')")
        self.session.execute(
            "CREATE TABLE ontology.staging (id INT, value VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO ontology.staging VALUES (2, 'other-db')")

        with self.assertRaises(DorisError) as raised:
            self.session.execute(
                "ALTER TABLE ontology_dw.target REPLACE WITH TABLE ontology.staging "
                "PROPERTIES('swap' = 'False')")

        self.assertEqual(raised.exception.code, 1235)
        self.assertIn("同一逻辑数据库", raised.exception.message)
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM ontology_dw.target").rows, [(1, "old")])
        self.assertEqual(self.session.execute(
            "SELECT id, value FROM ontology.staging").rows, [(2, "other-db")])

    def test_show_create_table_uses_doris_key_clause_format_and_roundtrips(self) -> None:
        self.session.execute(
            "CREATE TABLE unique_model ENGINE=OLAP UNIQUE KEY(id) "
            "COMMENT 'entity table' DISTRIBUTED BY HASH(id) BUCKETS 2 "
            "PROPERTIES ('replication_num'='1') AS SELECT 1 AS id, 'a' AS label")
        unique_sql = self.session.execute("SHOW CREATE TABLE unique_model").rows[0][1]
        self.assertIn("\nUNIQUE KEY(`id`)", unique_sql)
        self.assertNotIn("\nDUPLICATE KEY(", unique_sql)
        self.assertNotIn("\nAGGREGATE KEY(", unique_sql)
        self.assertNotIn(" \nUNIQUE KEY(", unique_sql)

        self.session.execute("ALTER TABLE unique_model ADD COLUMN note VARCHAR(20)")
        altered_sql = self.session.execute("SHOW CREATE TABLE unique_model").rows[0][1]
        self.assertIn("\nUNIQUE KEY(`id`)", altered_sql)
        self.assertIn("ENGINE=OLAP", altered_sql)
        self.assertIn("COMMENT 'entity table'", altered_sql)
        self.assertIn("DISTRIBUTED BY HASH(id) BUCKETS 2", altered_sql)
        self.assertIn("PROPERTIES ('replication_num'='1')", altered_sql)
        self.assertEqual(self.session.execute(
            "SELECT TABLE_COMMENT FROM information_schema.tables "
            "WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='unique_model'").rows,
            [("entity table",)])

        self.session.execute(
            "CREATE TABLE dup_model DUPLICATE KEY(id) AS SELECT 1 AS id")
        dup_sql = self.session.execute("SHOW CREATE TABLE dup_model").rows[0][1]
        self.assertIn("\nDUPLICATE KEY(`id`)", dup_sql)
        self.assertNotIn("\nUNIQUE KEY(", dup_sql)

    def test_plain_create_table_show_create_formats_key_clause_and_roundtrips(self) -> None:
        self.session.execute(
            "CREATE TABLE opt (id INT NOT NULL) UNIQUE KEY(id) COMMENT 'hi'")
        opt_sql = self.session.execute("SHOW CREATE TABLE opt").rows[0][1]
        self.assertIn("\nUNIQUE KEY(`id`)", opt_sql)
        self.assertIn("COMMENT 'hi'", opt_sql)
        self.assertNotIn("\nDUPLICATE KEY(", opt_sql)
        self.assertEqual(self.session.execute(
            "SELECT TABLE_COMMENT FROM information_schema.tables "
            "WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='opt'").rows,
            [("hi",)])

        self.session.execute("ALTER TABLE opt ADD COLUMN note VARCHAR(20)")
        altered_opt_sql = self.session.execute("SHOW CREATE TABLE opt").rows[0][1]
        self.assertIn("\nUNIQUE KEY(`id`)", altered_opt_sql)
        self.assertIn("COMMENT 'hi'", altered_opt_sql)
        self.assertEqual(self.session.execute(
            "SELECT TABLE_COMMENT FROM information_schema.tables "
            "WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='opt'").rows,
            [("hi",)])

        self.session.execute(
            "CREATE TABLE dup_plain (id INT NOT NULL) DUPLICATE KEY(id) COMMENT 'dup'")
        dup_sql = self.session.execute("SHOW CREATE TABLE dup_plain").rows[0][1]
        self.assertIn("\nDUPLICATE KEY(`id`)", dup_sql)
        self.assertIn("COMMENT 'dup'", dup_sql)
        self.assertNotIn("\nUNIQUE KEY(", dup_sql)
        self.assertEqual(self.session.execute(
            "SELECT TABLE_COMMENT FROM information_schema.tables "
            "WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='dup_plain'").rows,
            [("dup",)])

        self.session.execute("ALTER TABLE dup_plain ADD COLUMN note VARCHAR(20)")
        altered_dup_sql = self.session.execute("SHOW CREATE TABLE dup_plain").rows[0][1]
        self.assertIn("\nDUPLICATE KEY(`id`)", altered_dup_sql)
        self.assertIn("COMMENT 'dup'", altered_dup_sql)
        self.assertEqual(self.session.execute(
            "SELECT TABLE_COMMENT FROM information_schema.tables "
            "WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='dup_plain'").rows,
            [("dup",)])

    def test_show_full_columns_and_fields_return_comment_and_type(self) -> None:
        self.session.execute(
            "CREATE TABLE documented ("
            "id BIGINT NOT NULL COMMENT 'entity id', "
            "label VARCHAR(64) DEFAULT 'x' COMMENT 'display label'"
            ") UNIQUE KEY(id)")

        for stmt in (
            "SHOW FULL COLUMNS FROM documented",
            "SHOW FULL FIELDS FROM analytics.documented",
        ):
            result = self.session.execute(stmt)
            self.assertEqual(
                result.columns,
                ["Field", "Type", "Null", "Key", "Default", "Extra", "Comment"])
            self.assertEqual(result.rows, [
                ("id", "BIGINT", "NO", "true", None, "", "entity id"),
                ("label", "VARCHAR(64)", "YES", "false", "'x'", "", "display label"),
            ])

    def test_replace_with_table_swap_true_swaps_data_metadata_constraints_and_auto(self) -> None:
        self.session.execute(
            "CREATE TABLE target ("
            "id BIGINT NOT NULL AUTO_INCREMENT COMMENT 'old id', "
            "code VARCHAR(20) NOT NULL"
            ") DUPLICATE KEY(id) COMMENT 'old table'")
        self.session.execute(
            "ALTER TABLE target ADD CONSTRAINT uq_shared UNIQUE (code)")
        self.session.execute("INSERT INTO target(code) VALUES ('t1'), ('t2')")

        self.session.execute(
            "CREATE TABLE staging ("
            "id BIGINT NOT NULL AUTO_INCREMENT COMMENT 'new id', "
            "code VARCHAR(32) NOT NULL, "
            "note VARCHAR(40)"
            ") UNIQUE KEY(id) COMMENT 'new table'")
        self.session.execute(
            "ALTER TABLE staging ADD CONSTRAINT uq_shared UNIQUE (code)")
        self.session.execute(
            "INSERT INTO staging(id, code, note) VALUES (10, 's1', 'hello')")

        self.session.execute(
            'ALTER TABLE analytics.target REPLACE WITH TABLE staging '
            'PROPERTIES("swap" = "true")')

        self.assertEqual(
            self.session.execute("SELECT id, code, note FROM target").rows,
            [(10, "s1", "hello")])
        self.assertEqual(
            self.session.execute("SELECT id, code FROM staging ORDER BY id").rows,
            [(1, "t1"), (2, "t2")])

        target_ddl = self.session.execute("SHOW CREATE TABLE target").rows[0][1]
        staging_ddl = self.session.execute("SHOW CREATE TABLE staging").rows[0][1]
        self.assertIn("\nUNIQUE KEY(`id`)", target_ddl)
        self.assertIn("COMMENT 'new table'", target_ddl)
        self.assertIn("\nDUPLICATE KEY(`id`)", staging_ddl)
        self.assertIn("COMMENT 'old table'", staging_ddl)

        self.assertEqual(
            self.session.execute("SHOW FULL COLUMNS FROM target").rows[0][6],
            "new id")
        self.assertEqual(
            self.session.execute("SHOW FULL COLUMNS FROM staging").rows[0][6],
            "old id")

        # AUTO_INCREMENT sequences and named UNIQUE constraints moved with their tables.
        self.session.execute("INSERT INTO target(code, note) VALUES ('s2', 'next')")
        self.session.execute("INSERT INTO staging(code) VALUES ('t3')")
        self.assertEqual(
            self.session.execute("SELECT id, code FROM target ORDER BY id").rows,
            [(10, "s1"), (11, "s2")])
        self.assertEqual(
            self.session.execute("SELECT id, code FROM staging ORDER BY id").rows,
            [(1, "t1"), (2, "t2"), (3, "t3")])
        with self.assertRaises(DorisError) as dup_target:
            self.session.execute("INSERT INTO target(code, note) VALUES ('s1', 'dup')")
        self.assertEqual(dup_target.exception.code, 1062)
        with self.assertRaises(DorisError) as dup_staging:
            self.session.execute("INSERT INTO staging(code) VALUES ('t1')")
        self.assertEqual(dup_staging.exception.code, 1062)

    def test_replace_with_table_swap_true_rolls_back_on_failure(self) -> None:
        self.session.execute(
            "CREATE TABLE target (id INT NOT NULL, label VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO target VALUES (1, 'old')")
        self.session.execute(
            "CREATE TABLE staging (id INT NOT NULL, label VARCHAR(20)) UNIQUE KEY(id)")
        self.session.execute("INSERT INTO staging VALUES (2, 'new')")

        original = self.session.catalog.conn

        def boom(*_args: object, **_kwargs: object) -> None:
            raise sqlite3.OperationalError("injected swap failure")

        with unittest.mock.patch.object(
                self.session.catalog, "swap_tables", side_effect=boom):
            with self.assertRaises(DorisError) as first_err:
                self.session.execute(
                    "ALTER TABLE target REPLACE WITH TABLE staging "
                    "PROPERTIES('swap'='true')")
        self.assertIn("injected swap failure", first_err.exception.message)

        # Physical failure inside swap_physical also rolls back completely.
        orig_swap = self.session.catalog.swap_tables

        def fail_mid_swap(db: str, tgt: str, src: str, t_sql: str, s_sql: str,
                          *, swap_physical) -> None:
            def broken_physical(old_t: str, old_s: str, new_t: str, new_s: str) -> None:
                swap_physical(old_t, old_s, new_t, new_s)
                raise sqlite3.OperationalError("injected post-rename failure")
            orig_swap(db, tgt, src, t_sql, s_sql, swap_physical=broken_physical)

        with unittest.mock.patch.object(
                self.session.catalog, "swap_tables", side_effect=fail_mid_swap):
            with self.assertRaises(DorisError) as second_err:
                self.session.execute(
                    "ALTER TABLE target REPLACE WITH TABLE staging "
                    "PROPERTIES('swap'='true')")
        self.assertIn("injected post-rename failure", second_err.exception.message)

        self.assertEqual(original, self.session.catalog.conn)
        self.assertEqual(
            self.session.execute("SELECT id, label FROM target").rows, [(1, "old")])
        self.assertEqual(
            self.session.execute("SELECT id, label FROM staging").rows, [(2, "new")])
        self.assertIn(
            "\nDUPLICATE KEY(`id`)",
            self.session.execute("SHOW CREATE TABLE target").rows[0][1])
        self.assertIn(
            "\nUNIQUE KEY(`id`)",
            self.session.execute("SHOW CREATE TABLE staging").rows[0][1])

    def test_temp_table_drop_rename_flow_and_failure_cleanup(self) -> None:
        self.session.execute(
            "CREATE TABLE ff_target (entity_id VARCHAR(20), val INT) "
            "DUPLICATE KEY(entity_id)")
        self.session.execute("INSERT INTO ff_target VALUES ('e1', 1)")

        # Simulated mid-insert failure leaves target intact and temp droppable.
        self.session.execute(
            "CREATE TABLE IF NOT EXISTS ff_target__tmp_fail "
            "(entity_id VARCHAR(20), val INT) DUPLICATE KEY(entity_id)")
        with self.assertRaises(DorisError):
            self.session.execute(
                "INSERT INTO ff_target__tmp_fail SELECT 1, 2, 3")
        self.session.execute("DROP TABLE IF EXISTS ff_target__tmp_fail")
        self.assertEqual(
            self.session.execute("SELECT entity_id, val FROM ff_target").rows,
            [("e1", 1)])

        # Full 4-step USL flatten flow: CREATE tmp -> INSERT tmp -> DROP target -> RENAME.
        self.session.execute(
            "CREATE TABLE IF NOT EXISTS ff_target__tmp_ok "
            "(entity_id VARCHAR(20), val INT) DUPLICATE KEY(entity_id)")
        self.session.execute(
            "INSERT INTO ff_target__tmp_ok SELECT 'e2', 42")
        self.session.execute("DROP TABLE IF EXISTS ff_target")
        self.session.execute("ALTER TABLE ff_target__tmp_ok RENAME ff_target")
        self.assertEqual(
            self.session.execute("SELECT entity_id, val FROM ff_target").rows,
            [("e2", 42)])
        self.assertIsNone(
            self.session.catalog.table("analytics", "ff_target__tmp_ok"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
