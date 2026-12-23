from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server.doris import external
from server.doris.core import DorisMiddleware
from server.doris.external import ExternalCatalogError, SnapshotCatalogImporter
from server.doris.session import DorisSession


class SnapshotCatalogTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sqliteany_snapshot_")
        self.root = Path(self.tmp.name) / "imports"
        self.root.mkdir()
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.session = DorisSession(self.conn)
        self.importer = SnapshotCatalogImporter(self.conn, self.root)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _import(self, rows: str = '{"id":1,"name":"Sales"}\n') -> None:
        (self.root / "department.jsonl").write_text(rows, encoding="utf-8")
        (self.root / "manifest.json").write_text(json.dumps({
            "version": 1,
            "catalogs": [{"name": "pg_salesforce", "database": "snapshot",
                          "schemas": [{"name": "00112233-4455-6677-8899-aabbccddeeff",
                          "tables": [{"name": "staging_department", "snapshot": "department.jsonl",
                          "format": "jsonl", "columns": [
                              {"name": "id", "type": "BIGINT"},
                              {"name": "name", "type": "VARCHAR"}]}]}]}]}), encoding="utf-8")
        self.importer.import_manifest("manifest.json")

    def test_reads_three_part_snapshot_and_join_with_local_table(self) -> None:
        self._import()
        self.session.execute("CREATE DATABASE local")
        self.session.execute("CREATE TABLE local.names (id BIGINT, label VARCHAR(20)) DUPLICATE KEY(id)")
        self.session.execute("INSERT INTO local.names VALUES (1, 'one')")
        result = self.session.execute(
            "SELECT d.name, n.label FROM pg_salesforce.00112233-4455-6677-8899-aabbccddeeff.staging_department d JOIN local.names n ON d.id=n.id")
        self.assertEqual(result.rows, [("Sales", "one")])

    def test_four_part_external_column_qualifiers(self) -> None:
        schema = "e80ce2d8-558b-40dc-bfb6-42f394d62ef3"
        (self.root / "employee.jsonl").write_text(
            '{"id":1,"name":"Alice","dept_id":10}\n'
            '{"id":2,"name":"Bob","dept_id":20}\n',
            encoding="utf-8")
        (self.root / "department.jsonl").write_text(
            '{"id":10,"name":"Eng"}\n'
            '{"id":20,"name":"Sales"}\n',
            encoding="utf-8")
        (self.root / "manifest.json").write_text(json.dumps({
            "version": 1,
            "catalogs": [{"name": "pg_salesforce", "database": "snapshot",
                          "schemas": [{"name": schema, "tables": [
                              {"name": "staging_hr_employee", "snapshot": "employee.jsonl",
                               "format": "jsonl", "columns": [
                                   {"name": "id", "type": "BIGINT"},
                                   {"name": "name", "type": "VARCHAR"},
                                   {"name": "dept_id", "type": "BIGINT"}]},
                              {"name": "staging_department", "snapshot": "department.jsonl",
                               "format": "jsonl", "columns": [
                                   {"name": "id", "type": "BIGINT"},
                                   {"name": "name", "type": "VARCHAR"}]}]}]}]}),
            encoding="utf-8")
        self.importer.import_manifest("manifest.json")

        emp_ref = f"pg_salesforce.`{schema}`.`staging_hr_employee`"
        dept_ref = f"pg_salesforce.`{schema}`.`staging_department`"

        # Aliased FROM with CAST (exact dbt-doris shape) and no selected database.
        result = self.session.execute(
            f"SELECT CAST({emp_ref}.id AS TEXT) AS id, {emp_ref}.name "
            f"FROM {emp_ref} AS staging_hr_employee "
            f"WHERE {emp_ref}.id = 1")
        self.assertEqual(result.rows, [("1", "Alice")])

        # Unaliased FROM.
        result = self.session.execute(
            f"SELECT {emp_ref}.id, {emp_ref}.name FROM {emp_ref} ORDER BY {emp_ref}.id")
        self.assertEqual(result.rows, [(1, "Alice"), (2, "Bob")])

        # JOIN with 4-part qualifiers on both sides.
        result = self.session.execute(
            f"SELECT {emp_ref}.name, {dept_ref}.name "
            f"FROM {emp_ref} AS e JOIN {dept_ref} AS d "
            f"ON {emp_ref}.dept_id = {dept_ref}.id "
            f"WHERE {dept_ref}.name = 'Sales'")
        self.assertEqual(result.rows, [("Bob", "Sales")])

        # Comma-join with 4-part qualifiers.
        result = self.session.execute(
            f"SELECT {emp_ref}.name, {dept_ref}.name "
            f"FROM {emp_ref}, {dept_ref} "
            f"WHERE {emp_ref}.dept_id = {dept_ref}.id AND {emp_ref}.id = 1")
        self.assertEqual(result.rows, [("Alice", "Eng")])

        # Unknown / unreferenced 4-part qualifier is rejected with 1235.
        with self.assertRaises(Exception) as unknown:
            self.session.execute(
                f"SELECT pg_salesforce.`{schema}`.missing_table.id FROM {emp_ref}")
        self.assertEqual(getattr(unknown.exception, "code", None), 1235)

        # Ambiguous self-join with different aliases is rejected with 1052.
        with self.assertRaises(Exception) as ambiguous:
            self.session.execute(
                f"SELECT {emp_ref}.id FROM {emp_ref} a JOIN {emp_ref} b ON a.id = b.id")
        self.assertEqual(getattr(ambiguous.exception, "code", None), 1052)

        # 5-part qualifier is rejected with 1235.
        with self.assertRaises(Exception) as too_deep:
            self.session.execute(
                f"SELECT {emp_ref}.id.extra FROM {emp_ref}")
        self.assertEqual(getattr(too_deep.exception, "code", None), 1235)

    def test_snapshot_supports_params_cte_set_and_window(self) -> None:
        self._import('{"id":2,"name":"Two"}\n{"id":1,"name":"One"}\n')
        result = self.session.execute(
            "WITH x AS (SELECT * FROM pg_salesforce.00112233-4455-6677-8899-aabbccddeeff.staging_department WHERE id > ?) "
            "SELECT name, ROW_NUMBER() OVER (ORDER BY id) FROM x UNION SELECT 'z', 9", parameters=(0,))
        self.assertEqual(result.rows, [("One", 1), ("Two", 2), ("z", 9)])

    def test_writes_and_unknown_names_are_rejected(self) -> None:
        self._import()
        name = "pg_salesforce.00112233-4455-6677-8899-aabbccddeeff.staging_department"
        for statement in (
                f"INSERT INTO {name} VALUES (2, 'x')",
                f"UPDATE {name} SET name='x'",
                f"DELETE FROM {name}",
                f"DROP TABLE {name}",
                f"ALTER TABLE {name} ADD COLUMN x INT",
                f"CREATE TABLE {name} (id INT)",
                f"CREATE TABLE {name} AS SELECT 1 AS id",
                f"CREATE TABLE {name} AS SELECT * FROM {name}"):
            with self.subTest(statement=statement), self.assertRaisesRegex(Exception, "只读快照外部表") as raised:
                self.session.execute(statement)
            self.assertEqual(getattr(raised.exception, "code", None), 1044)
            self.assertEqual(getattr(raised.exception, "sqlstate", None), "HY000")
        with self.assertRaisesRegex(Exception, "外部目录|外部 schema|外部表"):
            self.session.execute("SELECT * FROM pg_salesforce.missing.staging_department")

    def test_ctas_local_table_can_read_from_external_snapshot_source(self) -> None:
        self._import('{"id":1,"name":"Sales"}\n{"id":2,"name":"Eng"}\n')
        name = "pg_salesforce.00112233-4455-6677-8899-aabbccddeeff.staging_department"
        self.session.execute("CREATE DATABASE analytics")
        self.session.execute("USE analytics")
        self.session.execute(
            f"CREATE TABLE `analytics`.`dept__dbt_tmp` COMMENT '' "
            f'PROPERTIES ( "replication_num" = "1" ) as '
            f"SELECT id, name FROM {name} WHERE id > ?",
            parameters=(0,))
        self.assertEqual(self.session.execute(
            "SELECT id, name FROM analytics.dept__dbt_tmp ORDER BY id").rows,
            [(1, "Sales"), (2, "Eng")])
        self.assertEqual(self.session.execute(
            "SELECT TABLE_COMMENT FROM information_schema.tables "
            "WHERE TABLE_SCHEMA='analytics' AND TABLE_NAME='dept__dbt_tmp'").rows,
            [("",)])
        self.session.execute(
            f"CREATE TABLE analytics.dept_copy AS SELECT id, name FROM {name}")
        self.assertEqual(self.session.execute(
            "SELECT COUNT(*) FROM analytics.dept_copy").rows, [(2,)])
        self.session.execute(
            f"CREATE TABLE analytics.dept_cte AS "
            f"WITH d AS (SELECT id, name FROM {name}) SELECT id, name FROM d")
        self.assertEqual(self.session.execute(
            "SELECT id, name FROM analytics.dept_cte ORDER BY id").rows,
            [(1, "Sales"), (2, "Eng")])
        self.session.execute(
            f"CREATE TABLE analytics.dept_fake_comment "
            f"COMMENT 'AS SELECT {name}' /* AS SELECT {name} */ AS SELECT id FROM {name}")
        self.assertEqual(self.session.execute(
            "SELECT COUNT(*) FROM analytics.dept_fake_comment").rows, [(2,)])
        for rejected in (
            f"CREATE TABLE {name} AS SELECT id FROM analytics.dept_copy",
            f"CREATE TABLE IF NOT EXISTS {name} AS SELECT id FROM analytics.dept_copy",
        ):
            with self.subTest(rejected=rejected), self.assertRaisesRegex(Exception, "只读快照外部表") as raised:
                self.session.execute(rejected)
            self.assertEqual(getattr(raised.exception, "code", None), 1044)
            self.assertEqual(getattr(raised.exception, "sqlstate", None), "HY000")

    def test_rejects_path_escape_symlink_oversize_and_malformed_rows_atomically(self) -> None:
        self._import()
        before = self.session.execute("SELECT count(*) FROM pg_salesforce.00112233-4455-6677-8899-aabbccddeeff.staging_department").rows
        manifest = json.loads((self.root / "manifest.json").read_text())
        manifest["catalogs"][0]["schemas"][0]["tables"][0]["snapshot"] = "../outside.jsonl"
        (self.root / "bad.json").write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ExternalCatalogError, "import root"):
            self.importer.import_manifest("bad.json")
        (self.root / "outside.jsonl").write_text("{}\n", encoding="utf-8")
        os.symlink(self.root / "outside.jsonl", self.root / "link.jsonl")
        manifest["catalogs"][0]["schemas"][0]["tables"][0]["snapshot"] = "link.jsonl"
        (self.root / "bad.json").write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ExternalCatalogError, "symlink"):
            self.importer.import_manifest("bad.json")
        (self.root / "department.jsonl").write_text("{bad}\n", encoding="utf-8")
        with self.assertRaisesRegex(ExternalCatalogError, "JSONL"):
            self.importer.import_manifest("manifest.json")
        (self.root / "department.jsonl").write_text('{"id":1,"name":"too long"}\n', encoding="utf-8")
        with self.assertRaisesRegex(ExternalCatalogError, "字节上限"):
            SnapshotCatalogImporter(self.conn, self.root, max_bytes=4).import_manifest("manifest.json")
        self.assertEqual(self.session.execute("SELECT count(*) FROM pg_salesforce.00112233-4455-6677-8899-aabbccddeeff.staging_department").rows, before)

    def test_metadata_exposes_logical_snapshot_but_not_physical_name(self) -> None:
        self._import()
        result = self.session.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='00112233-4455-6677-8899-aabbccddeeff'")
        self.assertEqual(result.rows, [("staging_department",)])
        self.assertNotIn("_doris_ext_", str(result.rows))

    def test_metadata_columns_include_length_precision_and_scale(self) -> None:
        schema = "00112233-4455-6677-8899-aabbccddeeff"
        (self.root / "metrics.jsonl").write_text(
            '{"id":1,"name":"Sales","code":"SLS","amount":12.5}\n',
            encoding="utf-8")
        (self.root / "manifest.json").write_text(json.dumps({
            "version": 1,
            "catalogs": [{"name": "pg_salesforce", "database": "snapshot",
                          "schemas": [{"name": schema, "tables": [
                              {"name": "staging_metrics", "snapshot": "metrics.jsonl",
                               "format": "jsonl", "columns": [
                                   {"name": "id", "type": "BIGINT"},
                                   {"name": "name", "type": "VARCHAR"},
                                   {"name": "code", "type": "VARCHAR(64)"},
                                   {"name": "amount", "type": "DOUBLE"}]}]}]}]}),
            encoding="utf-8")
        self.importer.import_manifest("manifest.json")
        result = self.session.execute(
            f"select column_name as `column`, column_type as `dtype`, "
            f"character_maximum_length as char_size, numeric_precision, numeric_scale "
            f"from information_schema.columns "
            f"where table_schema = '{schema}' and table_name = 'staging_metrics' "
            f"order by ordinal_position")
        self.assertEqual(result.rows, [
            ("id", "BIGINT", None, None, None),
            ("name", "VARCHAR", None, None, None),
            ("code", "VARCHAR(64)", 64, None, None),
            ("amount", "DOUBLE", None, None, None),
        ])

    def test_normal_doris_session_creates_external_metadata_table(self) -> None:
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='_doris_external_tables'").fetchone())

    def test_rejects_out_of_range_integers_and_non_finite_floats(self) -> None:
        self._import()
        cases = (
            ("TINYINT", "128"), ("SMALLINT", "32768"), ("INT", "2147483648"),
            ("INTEGER", "2147483648"), ("BIGINT", "9223372036854775808"),
            ("FLOAT", "NaN"), ("DOUBLE", "Infinity"),
        )
        for type_name, value in cases:
            with self.subTest(type_name=type_name, value=value):
                manifest = json.loads((self.root / "manifest.json").read_text())
                manifest["catalogs"][0]["schemas"][0]["tables"][0]["columns"] = [
                    {"name": "id", "type": type_name}]
                (self.root / "department.jsonl").write_text(
                    '{"id":' + value + '}\n', encoding="utf-8")
                (self.root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                with self.assertRaisesRegex(ExternalCatalogError, "类型不匹配|范围|有限"):
                    self.importer.import_manifest("manifest.json")

    def test_wraps_sqlite_binding_overflow(self) -> None:
        importer = object.__new__(SnapshotCatalogImporter)
        importer.conn = mock.Mock()
        importer.conn.executemany.side_effect = OverflowError("too large")
        with self.assertRaisesRegex(ExternalCatalogError, "无法绑定"):
            importer._replace([(
                "catalog", "database", "schema", "table",
                [{"name": "id", "type": "BIGINT"}], Path("snapshot.jsonl"), [(1,)],
            )])

    def test_rejects_unsupported_openat_capabilities(self) -> None:
        with (mock.patch.object(external.os, "O_DIRECTORY", 0),
              self.assertRaisesRegex(ExternalCatalogError, "安全文件访问")):
            SnapshotCatalogImporter(self.conn, self.root)
        with (mock.patch.object(external.os, "O_NOFOLLOW", 0),
              self.assertRaisesRegex(ExternalCatalogError, "安全文件访问")):
            SnapshotCatalogImporter(self.conn, self.root)
        with (mock.patch.object(external.os, "supports_dir_fd", set()),
              self.assertRaisesRegex(ExternalCatalogError, "安全文件访问")):
            SnapshotCatalogImporter(self.conn, self.root)

    def test_missing_or_unreadable_import_root_is_external_catalog_error(self) -> None:
        with self.assertRaisesRegex(ExternalCatalogError, "import root"):
            SnapshotCatalogImporter(self.conn, self.root / "missing")
        with (mock.patch.object(external.Path, "resolve", side_effect=PermissionError),
              self.assertRaisesRegex(ExternalCatalogError, "import root")):
            SnapshotCatalogImporter(self.conn, self.root)

    def test_middleware_wraps_missing_import_root_as_external_catalog_error(self) -> None:
        with (tempfile.TemporaryDirectory(prefix="sqliteany_doris_root_") as data_dir,
              self.assertRaisesRegex(ValueError, "快照导入失败.*import root")):
            DorisMiddleware({"data_dir": data_dir, "snapshot_import_root": "missing",
                             "snapshot_manifest": "manifest.json"})


if __name__ == "__main__":
    unittest.main()
