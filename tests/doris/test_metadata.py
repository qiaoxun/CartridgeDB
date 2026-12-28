from __future__ import annotations

import sqlite3
import unittest
from unittest import mock

from server.doris.session import DorisError, DorisSession


class DorisMetadataTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.session = DorisSession(self.conn)
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            "CREATE TABLE events (id BIGINT NOT NULL, title VARCHAR(30) "
            "COMMENT 'event title', score DECIMAL(9,2) DEFAULT 0) "
            "DUPLICATE KEY(id)")

    def tearDown(self) -> None:
        self.conn.close()

    def test_show_tables_and_columns(self) -> None:
        tables = self.session.execute("SHOW TABLES")
        self.assertEqual(tables.rows, [("events",)])
        self.assertEqual(self.session.execute(
            "SHOW TABLES FROM analytics").rows, [("events",)])
        columns = self.session.execute("SHOW COLUMNS FROM events")
        self.assertEqual([row[0] for row in columns.rows], ["id", "title", "score"])
        self.assertEqual(columns.rows[1][1], "VARCHAR(30)")

    def test_show_results_obey_row_and_byte_budgets(self) -> None:
        self.session.execute("CREATE DATABASE extra")
        databases = self.session.execute(
            "SHOW DATABASES", max_rows=2, max_bytes=1024)
        self.assertEqual(len(databases.rows), 2)
        self.assertTrue(databases.truncated)

        for table in ("events_copy", "events_archive"):
            self.session.execute(
                f"CREATE TABLE {table} (id INT) DUPLICATE KEY(id)")
        tables = self.session.execute("SHOW TABLES", max_rows=2, max_bytes=1024)
        self.assertEqual(len(tables.rows), 2)
        self.assertTrue(tables.truncated)

    def test_describe_and_show_create_table(self) -> None:
        description = self.session.execute("DESC events")
        self.assertEqual(description.columns[:3], ["Field", "Type", "Null"])
        self.assertEqual(description.rows[0][0], "id")
        create = self.session.execute("SHOW CREATE TABLE events")
        self.assertEqual(create.columns, ["Table", "Create Table"])
        self.assertIn("DUPLICATE KEY", create.rows[0][1])
        self.assertIn("event title", create.rows[0][1])

    def test_basic_information_schema_tables_and_columns(self) -> None:
        result = self.session.execute(
            "SELECT TABLE_SCHEMA, TABLE_NAME FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'events'")
        self.assertEqual(result.rows, [("analytics", "events")])
        columns = self.session.execute(
            "SELECT COLUMN_NAME, DATA_TYPE FROM information_schema.columns "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'events' "
            "ORDER BY ORDINAL_POSITION")
        self.assertEqual(columns.rows,
                         [("id", "BIGINT"), ("title", "VARCHAR"), ("score", "DECIMAL")])

    def test_dbt_doris_get_columns_in_relation_metrics(self) -> None:
        self.session.execute(
            "CREATE TABLE dbt_types ("
            "col_varchar VARCHAR(255), "
            "col_char CHAR(8), "
            "col_string STRING, "
            "col_decimal DECIMAL(12,4), "
            "col_decimal_default_scale DECIMAL(10), "
            "col_bigint BIGINT, "
            "col_int INT, "
            "col_double DOUBLE, "
            "col_date DATE"
            ") DUPLICATE KEY(col_bigint)")
        query = """
            select column_name as `column`, column_type as `dtype`,
                   character_maximum_length as char_size, numeric_precision, numeric_scale
            from information_schema.columns
            where table_schema = 'analytics' and table_name = 'dbt_types'
            order by ordinal_position
        """
        result = self.session.execute(query)
        self.assertEqual(result.columns, [
            "column", "dtype", "char_size", "NUMERIC_PRECISION", "NUMERIC_SCALE"])
        self.assertEqual(result.rows, [
            ("col_varchar", "VARCHAR(255)", 255, None, None),
            ("col_char", "CHAR(8)", 8, None, None),
            ("col_string", "STRING", None, None, None),
            ("col_decimal", "DECIMAL(12,4)", None, 12, 4),
            ("col_decimal_default_scale", "DECIMAL(10)", None, 10, 0),
            ("col_bigint", "BIGINT", None, None, None),
            ("col_int", "INT", None, None, None),
            ("col_double", "DOUBLE", None, None, None),
            ("col_date", "DATE", None, None, None),
        ])
        all_cols = self.session.execute(
            "SELECT * FROM information_schema.columns "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'dbt_types' "
            "AND COLUMN_NAME = 'col_decimal'")
        self.assertEqual(all_cols.columns, [
            "TABLE_SCHEMA", "TABLE_NAME", "COLUMN_NAME", "ORDINAL_POSITION",
            "COLUMN_DEFAULT", "IS_NULLABLE", "DATA_TYPE", "COLUMN_TYPE",
            "COLUMN_COMMENT", "EXTRA", "CHARACTER_MAXIMUM_LENGTH",
            "NUMERIC_PRECISION", "NUMERIC_SCALE"])
        self.assertEqual(all_cols.rows, [
            ("analytics", "dbt_types", "col_decimal", 4, None, "YES",
             "DECIMAL", "DECIMAL(12,4)", "", "", None, 12, 4)])
        sys_col = self.session.execute(
            "SELECT CHARACTER_MAXIMUM_LENGTH, NUMERIC_PRECISION, NUMERIC_SCALE "
            "FROM information_schema.columns "
            "WHERE TABLE_SCHEMA = 'information_schema' AND TABLE_NAME = 'tables' "
            "AND COLUMN_NAME = 'TABLE_SCHEMA'")
        # 实测 Doris 4.1.5：系统视图行 TABLE_NAME 为小写，COLUMN_NAME 为大写。
        self.assertEqual(sys_col.rows, [(128, None, None)])

    def test_usl_catalog_cte_returns_table_comments_owners_and_column_metadata(self) -> None:
        self.session.execute(
            "CREATE TABLE commented (id INT COMMENT 'identifier') "
            "DUPLICATE KEY(id) COMMENT 'important table'")
        self.session.execute(
            "CREATE TABLE uncommented (label VARCHAR(20)) "
            "DUPLICATE KEY(label)")
        query = """
            WITH tables AS (
                SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_COMMENT, TABLE_OWNER
                FROM information_schema.tables
                WHERE UPPER(TABLE_SCHEMA) = UPPER('analytics')
            ), columns AS (
                SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, ORDINAL_POSITION,
                       DATA_TYPE, COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT,
                       COLUMN_COMMENT, EXTRA
                FROM information_schema.columns
                WHERE UPPER(TABLE_SCHEMA) = UPPER('analytics')
            )
            SELECT t.TABLE_SCHEMA, t.TABLE_NAME, t.TABLE_COMMENT, t.TABLE_OWNER,
                   c.COLUMN_NAME, c.ORDINAL_POSITION, c.DATA_TYPE, c.COLUMN_TYPE,
                   c.IS_NULLABLE, c.COLUMN_DEFAULT, c.COLUMN_COMMENT, c.EXTRA
            FROM tables AS t JOIN columns AS c USING (TABLE_SCHEMA, TABLE_NAME)
            ORDER BY c.ORDINAL_POSITION
        """

        result = self.session.execute(query)

        self.assertCountEqual(result.rows, [
            ("analytics", "commented", "important table", None,
             "id", 1, "INT", "INT", "YES", None, "identifier", ""),
            ("analytics", "events", None, None,
             "id", 1, "BIGINT", "BIGINT", "NO", None, "", ""),
            ("analytics", "uncommented", None, None,
             "label", 1, "VARCHAR", "VARCHAR(20)", "YES", None, "", ""),
            ("analytics", "events", None, None,
             "title", 2, "VARCHAR", "VARCHAR(30)", "YES", None, "event title", ""),
            ("analytics", "events", None, None,
             "score", 3, "DECIMAL", "DECIMAL(9,2)", "YES", "0", "", ""),
        ])

    def test_information_schema_refresh_ignores_string_literals(self) -> None:
        with mock.patch.object(
                self.session, "refresh_information_schema",
                wraps=self.session.refresh_information_schema) as refresh:
            self.session.execute("SELECT 'information_schema'")
            refresh.assert_not_called()
            self.session.execute(
                "SELECT TABLE_NAME FROM information_schema.tables")
            refresh.assert_called_once()

    def test_information_schema_timeout_returns_doris_error(self) -> None:
        with (mock.patch.object(
                self.session, "refresh_information_schema",
                side_effect=sqlite3.OperationalError("interrupted")),
              self.assertRaises(DorisError) as raised):
            self.session.execute("SELECT TABLE_NAME FROM information_schema.tables")
        self.assertEqual(raised.exception.code, 3024)

    def test_system_database_is_visible_but_not_droppable(self) -> None:
        self.assertIn(("information_schema",),
                      self.session.execute("SHOW DATABASES").rows)
        with self.assertRaises(DorisError):
            self.session.execute("DROP DATABASE information_schema")

    def test_information_schema_catalog_views_describe_local_keys_and_indexes(self) -> None:
        self.session.execute(
            "CREATE TABLE settings (tenant_id INT NOT NULL, name VARCHAR(20) NOT NULL, "
            "email VARCHAR(100)) UNIQUE KEY(tenant_id, name)")
        self.session.execute(
            "ALTER TABLE settings ADD CONSTRAINT uq_email UNIQUE (email)")
        settings = self.session.catalog.table("analytics", "settings")
        assert settings is not None
        self.conn.execute(
            f'CREATE INDEX "idx_settings_name" ON "{settings["physical"]}" ("name")')

        schemas = self.session.execute(
            "SELECT SCHEMA_NAME FROM information_schema.schemata "
            "WHERE SCHEMA_NAME = 'analytics'")
        self.assertEqual(schemas.rows, [("analytics",)])
        statistics = self.session.execute(
            "SELECT INDEX_NAME, NON_UNIQUE, SEQ_IN_INDEX, COLUMN_NAME "
            "FROM information_schema.statistics WHERE TABLE_SCHEMA = 'analytics' "
            "AND TABLE_NAME = 'settings' ORDER BY INDEX_NAME, SEQ_IN_INDEX")
        self.assertEqual(statistics.rows, [
            ("PRIMARY", 0, 1, "tenant_id"),
            ("PRIMARY", 0, 2, "name"),
            ("idx_settings_name", 1, 1, "name"),
            ("uq_email", 0, 1, "email"),
        ])
        constraints = self.session.execute(
            "SELECT CONSTRAINT_NAME, CONSTRAINT_TYPE FROM "
            "information_schema.table_constraints WHERE TABLE_SCHEMA = 'analytics' "
            "AND TABLE_NAME = 'settings' ORDER BY CONSTRAINT_NAME")
        self.assertEqual(constraints.rows, [
            ("PRIMARY", "PRIMARY KEY"), ("uq_email", "UNIQUE")])
        key_columns = self.session.execute(
            "SELECT CONSTRAINT_NAME, COLUMN_NAME, ORDINAL_POSITION "
            "FROM information_schema.key_column_usage "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'settings' "
            "ORDER BY CONSTRAINT_NAME, ORDINAL_POSITION")
        self.assertEqual(key_columns.rows, [
            ("PRIMARY", "tenant_id", 1), ("PRIMARY", "name", 2),
            ("uq_email", "email", 1)])

    def test_information_schema_table_and_column_rows_keep_unknown_table_counts_null(self) -> None:
        table = self.session.execute(
            "SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_ROWS FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'events'")
        self.assertEqual(table.rows, [("analytics", "events", None)])
        columns = self.session.execute(
            "SELECT COLUMN_NAME, ORDINAL_POSITION, DATA_TYPE FROM "
            "information_schema.columns WHERE TABLE_SCHEMA = 'analytics' "
            "AND TABLE_NAME = 'events' ORDER BY ORDINAL_POSITION")
        self.assertEqual(columns.rows, [
            ("id", 1, "BIGINT"), ("title", 2, "VARCHAR"), ("score", 3, "DECIMAL")])

    def test_show_index_aliases_include_keys_and_named_constraints(self) -> None:
        self.session.execute(
            "CREATE TABLE settings (id INT NOT NULL, email VARCHAR(100)) "
            "UNIQUE KEY(id)")
        self.session.execute(
            "ALTER TABLE settings ADD CONSTRAINT uq_email UNIQUE (email)")
        expected_columns = [
            "Table", "Non_unique", "Key_name", "Seq_in_index", "Column_name",
            "Collation", "Cardinality", "Sub_part", "Packed", "Null",
            "Index_type", "Comment", "Index_comment", "Visible", "Expression"]
        for command in ("SHOW INDEX FROM analytics.settings",
                        "SHOW INDEXES FROM settings", "SHOW KEYS FROM settings"):
            with self.subTest(command=command):
                result = self.session.execute(command)
                self.assertEqual(result.columns, expected_columns)
                self.assertEqual(result.rows, [
                    ("settings", 0, "PRIMARY", 1, "id", "A", None, None, None,
                     "", "BTREE", "", "", "YES", None),
                    ("settings", 0, "uq_email", 1, "email", "A", None, None, None,
                     "YES", "BTREE", "", "", "YES", None),
                ])

    def test_metadata_refresh_tracks_create_rename_and_drop(self) -> None:
        self.session.execute(
            "CREATE TABLE before_name (id INT NOT NULL) UNIQUE KEY(id)")
        self.assertEqual(self.session.execute(
            "SELECT TABLE_NAME FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'before_name'").rows,
            [("before_name",)])
        self.session.execute("ALTER TABLE before_name RENAME TO after_name")
        self.assertEqual(self.session.execute(
            "SELECT TABLE_NAME FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'after_name'").rows,
            [("after_name",)])
        self.session.execute("DROP TABLE after_name")
        self.assertEqual(self.session.execute(
            "SELECT TABLE_NAME FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'after_name'").rows, [])

    def test_metadata_snapshots_enforce_existing_row_and_byte_caps(self) -> None:
        from server.doris import session as doris_session

        with (mock.patch.object(doris_session, "MAX_INFORMATION_SCHEMA_ROWS", 2),
              self.assertRaises(DorisError)):
            self.session.execute("SELECT TABLE_NAME FROM information_schema.tables")
        with (mock.patch.object(doris_session, "MAX_INFORMATION_SCHEMA_BYTES", 1),
              self.assertRaises(DorisError)):
            self.session.execute("SELECT SCHEMA_NAME FROM information_schema.schemata")

        bounded = self.session.execute(
            "SELECT TABLE_NAME FROM information_schema.tables ORDER BY TABLE_NAME",
            max_rows=1)
        self.assertEqual(len(bounded.rows), 1)
        self.assertTrue(bounded.truncated)
        byte_bounded = self.session.execute(
            "SELECT TABLE_NAME FROM information_schema.tables ORDER BY TABLE_NAME",
            max_bytes=1)
        self.assertEqual(byte_bounded.rows, [])
        self.assertTrue(byte_bounded.truncated)

    def test_duplicate_key_is_not_reported_as_unique_index_or_constraint(self) -> None:
        result = self.session.execute(
            "SELECT INDEX_NAME FROM information_schema.statistics "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'events'")
        self.assertEqual(result.rows, [])
        constraints = self.session.execute(
            "SELECT CONSTRAINT_NAME FROM information_schema.table_constraints "
            "WHERE TABLE_SCHEMA = 'analytics' AND TABLE_NAME = 'events'")
        self.assertEqual(constraints.rows, [])

    def test_show_index_limits_errors_and_unrepresentable_sqlite_indexes(self) -> None:
        self.session.execute(
            "CREATE TABLE indexed (id INT NOT NULL, label VARCHAR(30)) "
            "DUPLICATE KEY(id)")
        record = self.session.catalog.table("analytics", "indexed")
        assert record is not None
        physical = record["physical"].replace('"', '""')
        self.conn.execute(f'CREATE INDEX "idx_label" ON "{physical}" ("label")')
        self.conn.execute(
            f'CREATE INDEX "idx_expression" ON "{physical}" (lower("label"))')
        self.conn.execute(
            f'CREATE INDEX "idx_partial" ON "{physical}" ("id") WHERE "id" > 0')

        listed = self.session.execute("SHOW INDEX FROM indexed")
        self.assertEqual([row[2] for row in listed.rows], ["idx_label"])
        bounded = self.session.execute("SHOW INDEX FROM indexed", max_rows=0)
        self.assertEqual(bounded.rows, [])
        self.assertTrue(bounded.truncated)
        byte_bounded = self.session.execute("SHOW INDEX FROM indexed", max_bytes=1)
        self.assertEqual(byte_bounded.rows, [])
        self.assertTrue(byte_bounded.truncated)
        with self.assertRaises(DorisError) as missing:
            self.session.execute("SHOW INDEX FROM missing")
        self.assertEqual(missing.exception.code, 1146)
        with self.assertRaises(DorisError) as unknown_database:
            self.session.execute("SHOW INDEX FROM absent.indexed")
        self.assertEqual(unknown_database.exception.code, 1049)

    def test_schema_snapshot_refreshes_after_database_create_and_drop(self) -> None:
        self.session.execute("CREATE DATABASE archive")
        self.assertEqual(self.session.execute(
            "SELECT SCHEMA_NAME FROM information_schema.schemata "
            "WHERE SCHEMA_NAME = 'archive'").rows, [("archive",)])
        self.session.execute("DROP DATABASE archive")
        self.assertEqual(self.session.execute(
            "SELECT SCHEMA_NAME FROM information_schema.schemata "
            "WHERE SCHEMA_NAME = 'archive'").rows, [])

    def test_show_database_and_table_like_filters_are_escaped_and_ordered(self) -> None:
        self.session.execute("CREATE DATABASE archive")
        self.session.execute("CREATE DATABASE analytical")
        # Doris 的 SHOW … LIKE 区分大小写（实测 4.1.5：'ANAL%' 为空），
        # 因此这里用与库名一致的小写模式验证过滤与排序。
        self.assertEqual(self.session.execute(
            "SHOW DATABASES LIKE 'anal%' ").rows, [("analytical",), ("analytics",)])

        self.session.execute(
            "CREATE TABLE event_1 (id INT) DUPLICATE KEY(id)")
        self.session.execute(
            "CREATE TABLE `event%` (id INT) DUPLICATE KEY(id)")
        self.assertEqual(self.session.execute(
            "SHOW TABLES LIKE 'eve_t%' ").rows, [("event%",), ("event_1",), ("events",)])
        self.assertEqual(self.session.execute(
            r"SHOW TABLES LIKE 'event\\_%'").rows, [("event_1",)])
        self.assertEqual(self.session.execute(
            r"SHOW TABLES LIKE 'event\\%' ").rows, [("event%",)])
        self.assertEqual(self.session.execute(
            "SHOW TABLES IN analytics LIKE 'events'").rows, [("events",)])

    def test_full_tables_and_status_report_local_table_kinds_and_shapes(self) -> None:
        self.session.execute(
            "CREATE TABLE status_table (id INT NOT NULL) UNIQUE KEY(id)")
        full = self.session.execute("SHOW FULL TABLES FROM analytics")
        self.assertEqual(full.columns, ["Tables_in_analytics", "Table_type"])
        self.assertEqual(full.column_types, ["VARCHAR", "VARCHAR"])
        self.assertEqual(full.rows, [
            ("events", "BASE TABLE"), ("status_table", "BASE TABLE")])

        status = self.session.execute("SHOW TABLE STATUS LIKE 'status%'")
        self.assertEqual(status.columns, [
            "Name", "Engine", "Version", "Row_format", "Rows", "Avg_row_length",
            "Data_length", "Max_data_length", "Index_length", "Data_free",
            "Auto_increment", "Create_time", "Update_time", "Check_time",
            "Collation", "Checksum", "Create_options", "Comment"])
        self.assertEqual(status.column_types, [
            "VARCHAR", "VARCHAR", "INT", "VARCHAR", "BIGINT", "BIGINT",
            "BIGINT", "BIGINT", "BIGINT", "BIGINT", "BIGINT", "DATETIME",
            "DATETIME", "DATETIME", "VARCHAR", "BIGINT", "VARCHAR", "VARCHAR"])
        self.assertEqual(status.rows, [(
            "status_table", "OLAP", 10, "Dynamic", None, None, None, None,
            None, None, None, None, None, None, "utf8mb4_general_ci", None,
            "", "")])
        status_from = self.session.execute(
            "SHOW TABLE STATUS IN analytics LIKE 'status%'")
        self.assertEqual(status_from.rows, status.rows)
        byte_bounded = self.session.execute("SHOW TABLE STATUS", max_bytes=0)
        self.assertEqual(byte_bounded.rows, [])
        self.assertTrue(byte_bounded.truncated)

    def test_information_schema_views_and_registered_routines_are_bounded_metadata(self) -> None:
        views = self.session.execute(
            "SELECT TABLE_SCHEMA, TABLE_NAME, VIEW_DEFINITION "
            "FROM information_schema.views")
        self.assertEqual(views.rows, [])
        # 实测 Doris 4.1.5：系统视图行 TABLE_NAME 为小写。
        self.assertEqual(self.session.execute(
            "SELECT TABLE_TYPE FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'information_schema' AND TABLE_NAME = 'views'").rows,
            [("SYSTEM VIEW",)])
        self.assertEqual(self.session.execute(
            "SELECT TABLE_COMMENT, TABLE_OWNER FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = 'information_schema' AND TABLE_NAME = 'views'").rows,
            [("", None)])
        routines = self.session.execute(
            "SELECT ROUTINE_SCHEMA, ROUTINE_NAME, ROUTINE_TYPE "
            "FROM information_schema.routines ORDER BY ROUTINE_NAME")
        self.assertEqual(routines.rows, [
            ("information_schema", name, "FUNCTION") for name in sorted((
                "ARRAY_CONTAINS",
                "ARRAY_LENGTH",
                "BITMAP_AGG",
                "BITMAP_CONTAINS",
                "CONCAT",
                "CONCAT_WS",
                "COSH",
                "CURRENT_TIMESTAMP",
                "DATABASE",
                "DATEDIFF",
                "DATE_ADD",
                "DATE_SUB",
                "DATE_TRUNC",
                "DAYS_ADD",
                "DAYS_SUB",
                "DORIS_ABS",
                "DORIS_ABS_LI",
                "DORIS_BITMAP_VALID",
                "DORIS_BOOL_OR",
                "DORIS_CAST_BOOL",
                "DORIS_CAST_DECIMAL",
                "DORIS_CAST_INT",
                "DORIS_CAST_LARGEINT",
                "DORIS_CASE_PRED",
                "DORIS_CEIL",
                "DORIS_CEILING",
                "DORIS_CEILING_LI",
                "DORIS_CEIL_LI",
                "DORIS_COALESCE_INT_PARAM",
                "DORIS_COSH",
                "DORIS_CURRENT_DATE",
                "DORIS_CURRENT_TIME",
                "DORIS_CURRENT_TIMESTAMP",
                "DORIS_CURRENT_USER",
                "DORIS_DATETIME_TO_NUMBER",
                "DORIS_DATE_KEY",
                "DORIS_DATE_OF_TEXT",
                "DORIS_DATE_TO_NUMBER",
                "DORIS_DBL_ADD",
                "DORIS_DBL_ADDN",
                "DORIS_DBL_AVG",
                "DORIS_DBL_MAX",
                "DORIS_DBL_MIN",
                "DORIS_DBL_MOD",
                "DORIS_DBL_MUL",
                "DORIS_DBL_MULN",
                "DORIS_DBL_RPN",
                "DORIS_DBL_SUB",
                "DORIS_DBL_SUM",
                "DORIS_DECIMAL_AVG",
                "DORIS_DECIMAL_SUM",
                "DORIS_DEC_ABS",
                "DORIS_DEC_DIVIDE",
                "DORIS_DIV",
                "DORIS_DIVIDE",
                "DORIS_DT_KEY",
                "DORIS_EXP",
                "DORIS_FLOOR",
                "DORIS_FLOOR_LI",
                "DORIS_FOLD_PARAM",
                "DORIS_FOLD_PARAM_D",
                "DORIS_FORMAT_DATE",
                "DORIS_FORMAT_DATETIME",
                "DORIS_INTERVAL_ADD",
                "DORIS_INTERVAL_SUB",
                "DORIS_INT_ADD",
                "DORIS_INT_ADDN",
                "DORIS_INT_MUL",
                "DORIS_INT_MULN",
                "DORIS_INT_RPN",
                "DORIS_INT_SUB",
                "DORIS_INT_SUM",
                "DORIS_INT_TO_DATE",
                "DORIS_INT_TO_DATETIME",
                "DORIS_LARGEINT_VALID",
                "DORIS_LI_ADD",
                "DORIS_LI_CMP",
                "DORIS_LI_DIV",
                "DORIS_LI_MOD",
                "DORIS_LI_MUL",
                "DORIS_LI_SUB",
                "DORIS_LN",
                "DORIS_LOG",
                "DORIS_MOD",
                "DORIS_NUM",
                "DORIS_NUM_CMP",
                "DORIS_POW",
                "DORIS_ROUND",
                "DORIS_ROUND_LI",
                "DORIS_SIGN",
                "DORIS_SINH",
                "DORIS_SQRT",
                "DORIS_TANH",
                "DORIS_TEXT_IS_NAN",
                "DORIS_TO_BOOL",
                "DORIS_TO_CHAR_ANY",
                "DORIS_TO_CHAR_DOUBLE",
                "DORIS_TO_CHAR_FLOAT",
                "DORIS_TO_DATE",
                "DORIS_TO_DATETIME",
                "DORIS_TO_DATE_V",
                "DORIS_TO_DOUBLE",
                "DORIS_TO_DOUBLE_CAST",
                "DORIS_TO_FLOAT",
                "DORIS_TO_FLOAT_CAST",
                "DORIS_TO_TEXT",
                "DORIS_TRUNCATE",
                "DORIS_TRUNCATE_LI",
                "DORIS_WRAP_SUM",
                "FROM_UNIXTIME",
                "GET_JSON_INT",
                "GET_JSON_STRING",
                "GREATEST",
                "HOURS_ADD",
                "HOURS_SUB",
                "IF",
                "JSON_EXTRACT",
                "LAST_INSERT_ID",
                "LEAST",
                "LEFT",
                "LENGTH",
                "MINUTES_ADD",
                "MINUTES_SUB",
                "MOD",
                "MONTHS_ADD",
                "MONTHS_SUB",
                "MURMUR_HASH3_64",
                "NOW",
                "RIGHT",
                "SECONDS_ADD",
                "SECONDS_SUB",
                "SINH",
                "SIZE",
                "TANH",
                "TIMESTAMPADD",
                "TIMESTAMPDIFF",
                "UNIX_TIMESTAMP",
                "VERSION",
                "YEAR",
                "YEARS_ADD",
                "YEARS_SUB",
            ))])
        bounded = self.session.execute(
            "SHOW TABLE STATUS", max_rows=0)
        self.assertEqual(bounded.rows, [])
        self.assertTrue(bounded.truncated)
        metadata = self.session.execute(
            "SELECT TABLE_NAME FROM information_schema.tables ORDER BY TABLE_NAME",
            max_rows=8)
        self.assertEqual(len(metadata.rows), 8)
        self.assertTrue(metadata.truncated)

    def test_show_filters_and_full_forms_reject_invalid_syntax(self) -> None:
        for statement in (
                "SHOW DATABASES LIKE 1",
                "SHOW DATABASES LIKE 'a%' WHERE 1=1",
                "SHOW TABLES FROM analytics LIKE 'x' EXTRA",
                "SHOW FULL TABLES WHERE 1=1",
                "SHOW TABLE STATUS LIKE 4",
                "SHOW TABLE STATUS FROM analytics EXTRA"):
            with self.subTest(statement=statement), self.assertRaises(DorisError):
                self.session.execute(statement)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
