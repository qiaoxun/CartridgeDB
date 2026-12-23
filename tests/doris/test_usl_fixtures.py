from __future__ import annotations

import sqlite3
import unittest

from server.doris.session import DorisSession
from server.doris.sql import _cte_relation_indexes, _relation_positions, _tokens

from .helper import DorisServer

_AUTH_POLICY_DDL = """
CREATE TABLE IF NOT EXISTS _auth_policy (
  policy_id VARCHAR(255) NOT NULL COMMENT 'Unique policy identifier',
  tenant_id VARCHAR(255) NULL COMMENT 'Tenant scope, NULL = global policy',
  resource_kind VARCHAR(32) NOT NULL COMMENT 'objectType | linkType',
  resource_id VARCHAR(255) NOT NULL COMMENT 'Type identifier this policy applies to',
  resource_part VARCHAR(32) NOT NULL COMMENT 'type | data | field',
  field_name VARCHAR(255) NULL COMMENT 'Field name when resource_part=field',
  action VARCHAR(32) NOT NULL COMMENT 'readType|createType|updateType|deleteType|read|insert|update|delete|fieldRead|fieldWrite',
  effect VARCHAR(16) NOT NULL COMMENT 'allow | deny',
  principal_json STRING NULL COMMENT 'JSON principal matcher',
  condition_json STRING NULL COMMENT 'JSON ABAC condition expression',
  priority INT NOT NULL DEFAULT 0 COMMENT 'Diagnostic ordering',
  enabled TINYINT NOT NULL DEFAULT 1 COMMENT '1 = active, 0 = disabled',
  description STRING NULL COMMENT 'Human-readable description'
)
UNIQUE KEY(policy_id)
DISTRIBUTED BY HASH(policy_id) BUCKETS 1
PROPERTIES (
  "replication_num" = "1"
)
"""

_AUTH_POLICY_ALTER_0005 = """
ALTER TABLE _auth_policy
  ADD COLUMN resource_id_is_wildcard TINYINT NOT NULL DEFAULT 0
  COMMENT '1 only for wildcard selectors written by a wildcard-aware API'
"""

_AUTH_POLICY_REVISION_DDL = """
CREATE TABLE IF NOT EXISTS _auth_policy_revision (
  id INT NOT NULL,
  revision BIGINT NOT NULL DEFAULT 0,
  updated_at DATETIME
)
UNIQUE KEY(id)
DISTRIBUTED BY HASH(id) BUCKETS 1
PROPERTIES (
  "replication_num" = "1"
)
"""

_PAT_DDL = """
CREATE TABLE IF NOT EXISTS _pat (
  pat_id VARCHAR(64) NOT NULL COMMENT 'Opaque PAT id (JWT jti)',
  token_hash CHAR(64) NOT NULL COMMENT 'SHA-256 hex of the raw token',
  subject VARCHAR(255) NOT NULL COMMENT 'Owner subject (sub)',
  tenant_id VARCHAR(255) NULL,
  name VARCHAR(255) NOT NULL COMMENT 'Human label',
  claims_json STRING NULL COMMENT 'Snapshot of roles + ABAC attributes',
  created_at DATETIME NOT NULL,
  expires_at DATETIME NOT NULL,
  last_used_at DATETIME NULL,
  revoked TINYINT NOT NULL DEFAULT 0,
  revoked_at DATETIME NULL,
  created_by VARCHAR(255) NOT NULL COMMENT 'creator subject'
)
UNIQUE KEY(pat_id)
DISTRIBUTED BY HASH(pat_id) BUCKETS 1
PROPERTIES ("replication_num" = "1")
"""

_META_OBJECT_TYPE_DDL = """
CREATE TABLE IF NOT EXISTS _meta_object_type (
  object_type_id VARCHAR(255) NOT NULL,
  id BIGINT NOT NULL AUTO_INCREMENT,
  table_name VARCHAR(255) NOT NULL,
  id_column VARCHAR(255) NOT NULL,
  description STRING NULL,
  domain_id VARCHAR(255) NOT NULL
)
UNIQUE KEY(object_type_id)
DISTRIBUTED BY HASH(object_type_id) BUCKETS 1
PROPERTIES ("replication_num" = "1")
"""

_META_OBJECT_TYPE_FIELD_DDL = """
CREATE TABLE IF NOT EXISTS _meta_object_type_field (
  object_type_id VARCHAR(255) NOT NULL,
  field_name VARCHAR(255) NOT NULL,
  id BIGINT NOT NULL AUTO_INCREMENT,
  column_name VARCHAR(255) NOT NULL,
  column_type VARCHAR(255) NOT NULL,
  categorical TINYINT NOT NULL DEFAULT 0,
  description STRING NULL
)
UNIQUE KEY(object_type_id, field_name)
DISTRIBUTED BY HASH(object_type_id) BUCKETS 1
PROPERTIES ("replication_num" = "1")
"""

_META_ALLOCATOR_EVENT_DDL = """
CREATE TABLE IF NOT EXISTS _meta_object_type_id_allocator_event (
  allocator_name VARCHAR(64) NOT NULL,
  event_token VARCHAR(64) NOT NULL,
  event_kind VARCHAR(16) NOT NULL,
  previous_high_watermark BIGINT NOT NULL,
  high_watermark BIGINT NOT NULL,
  range_start BIGINT NOT NULL,
  range_end BIGINT NOT NULL,
  allocation_count BIGINT NOT NULL,
  operation_id VARCHAR(64) NOT NULL,
  created_at DATETIME NOT NULL
)
UNIQUE KEY(allocator_name, event_token)
DISTRIBUTED BY HASH(allocator_name, event_token) BUCKETS 1
PROPERTIES (
  "replication_num" = "1",
  "enable_unique_key_merge_on_write" = "true"
)
"""

_META_SCHEMA_OPERATION_DDL = """
CREATE TABLE IF NOT EXISTS _meta_object_type_schema_operation (
  object_type_id VARCHAR(255) NOT NULL,
  operation_id VARCHAR(64) NOT NULL,
  kind VARCHAR(32) NOT NULL,
  phase VARCHAR(32) NOT NULL,
  old_metadata_json STRING NULL,
  desired_metadata_json STRING NULL,
  old_metadata_hash CHAR(64) NULL,
  desired_metadata_hash CHAR(64) NULL,
  old_table_name VARCHAR(64) NULL,
  target_table_name VARCHAR(64) NULL,
  staging_or_tombstone_table_name VARCHAR(64) NULL,
  old_physical_schema_hash CHAR(64) NULL,
  desired_physical_schema_hash CHAR(64) NULL,
  last_error VARCHAR(4096) NULL,
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL
)
UNIQUE KEY(object_type_id)
DISTRIBUTED BY HASH(object_type_id) BUCKETS 1
PROPERTIES (
  "replication_num" = "1",
  "enable_unique_key_merge_on_write" = "true"
)
"""

_SEED_PARENT_0009 = """
INSERT INTO _meta_object_type_id_allocator_event (
  allocator_name,
  event_token,
  event_kind,
  previous_high_watermark,
  high_watermark,
  range_start,
  range_end,
  allocation_count,
  operation_id,
  created_at
)
SELECT
  'object_type_parent',
  '00000000-0000-4000-8000-000000000901',
  'reservation',
  0,
  legacy.high_watermark,
  1,
  legacy.high_watermark,
  legacy.high_watermark,
  '00000000-0000-4000-8000-000000000900',
  NOW()
FROM (
  SELECT COALESCE(MAX(id), 0) AS high_watermark
  FROM _meta_object_type
) legacy
WHERE legacy.high_watermark > 0
  AND NOT EXISTS (
    SELECT 1
    FROM _meta_object_type_id_allocator_event
    WHERE allocator_name = 'object_type_parent'
  )
"""

_SEED_FIELD_0009 = """
INSERT INTO _meta_object_type_id_allocator_event (
  allocator_name,
  event_token,
  event_kind,
  previous_high_watermark,
  high_watermark,
  range_start,
  range_end,
  allocation_count,
  operation_id,
  created_at
)
SELECT
  'object_type_field',
  '00000000-0000-4000-8000-000000000902',
  'reservation',
  0,
  legacy.high_watermark,
  1,
  legacy.high_watermark,
  legacy.high_watermark,
  '00000000-0000-4000-8000-000000000900',
  NOW()
FROM (
  SELECT COALESCE(MAX(id), 0) AS high_watermark
  FROM _meta_object_type_field
) legacy
WHERE legacy.high_watermark > 0
  AND NOT EXISTS (
    SELECT 1
    FROM _meta_object_type_id_allocator_event
    WHERE allocator_name = 'object_type_field'
  )
"""

_INSERT_SCHEMA_OP_SQL = (
    "INSERT INTO _meta_object_type_schema_operation "
    "(operation_id, object_type_id, kind, phase, old_metadata_json, desired_metadata_json, "
    "old_metadata_hash, desired_metadata_hash, old_table_name, target_table_name, "
    "staging_or_tombstone_table_name, old_physical_schema_hash, desired_physical_schema_hash, "
    "last_error, created_at, updated_at) "
    "SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NOW(), NOW() "
    "WHERE NOT EXISTS (SELECT 1 FROM _meta_object_type_schema_operation WHERE object_type_id = ?)"
)

_POLICY_RELOAD_SQL = (
    "SELECT policy_id, tenant_id, resource_kind, resource_id, resource_id_is_wildcard, "
    "resource_part, field_name, action, effect, principal_json, condition_json, priority, enabled "
    "FROM _auth_policy WHERE enabled = 1"
)

_POLICY_INSERT_SQL = (
    "INSERT INTO _auth_policy "
    "(policy_id, tenant_id, resource_kind, resource_id, resource_id_is_wildcard, "
    "resource_part, field_name, action, effect, principal_json, condition_json, priority, enabled, description) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)

_POLICY_DELETE_SQL = "DELETE FROM _auth_policy WHERE policy_id = ?"

_POLICY_BUMP_REVISION_SQL = (
    "UPDATE _auth_policy_revision SET revision = revision + 1, updated_at = NOW() WHERE id = 1"
)

_MIGRATION_0005_QUARANTINE_SQL = """
UPDATE _auth_policy
SET enabled = 0
WHERE TRIM(resource_id) = '*'
   OR TRIM(resource_id) = ''
   OR LENGTH(resource_id) <> LENGTH(TRIM(resource_id))
"""

_MIGRATION_0006_QUARANTINE_SQL = """
UPDATE _auth_policy
SET enabled = 0
WHERE (resource_id = '*' AND resource_id_is_wildcard = 0)
   OR resource_id = ''
   OR LEFT(HEX(resource_id), 2) IN ('09', '0A', '0B', '0C', '0D', '20')
   OR RIGHT(HEX(resource_id), 2) IN ('09', '0A', '0B', '0C', '0D', '20')
   OR LEFT(HEX(resource_id), 4) IN ('C285', 'C2A0')
   OR RIGHT(HEX(resource_id), 4) IN ('C285', 'C2A0')
   OR LEFT(HEX(resource_id), 6) IN (
     'E19A80',
     'E28080', 'E28081', 'E28082', 'E28083', 'E28084', 'E28085',
     'E28086', 'E28087', 'E28088', 'E28089', 'E2808A',
     'E280A8', 'E280A9', 'E280AF', 'E2819F', 'E38080'
   )
   OR RIGHT(HEX(resource_id), 6) IN (
     'E19A80',
     'E28080', 'E28081', 'E28082', 'E28083', 'E28084', 'E28085',
     'E28086', 'E28087', 'E28088', 'E28089', 'E2808A',
     'E280A8', 'E280A9', 'E280AF', 'E2819F', 'E38080'
   )
"""


def _escape_abac_contains(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _create_ontology_schema(session: DorisSession) -> None:
    for ddl in (
        """
        CREATE TABLE plant (
          id BIGINT NOT NULL,
          name VARCHAR(128) NOT NULL,
          region VARCHAR(64) NOT NULL,
          tenant_id VARCHAR(64) NULL,
          tags VARCHAR(255) NULL,
          code VARCHAR(64) NULL
        ) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1
        """,
        """
        CREATE TABLE line (
          id BIGINT NOT NULL,
          plant_code VARCHAR(64) NOT NULL,
          name VARCHAR(128) NOT NULL,
          status VARCHAR(32) NOT NULL
        ) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1
        """,
        """
        CREATE TABLE machine (
          id BIGINT NOT NULL,
          line_id BIGINT NOT NULL,
          name VARCHAR(128) NOT NULL,
          fault_rate DOUBLE NOT NULL,
          tenant_id VARCHAR(64) NULL
        ) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1
        """,
        """
        CREATE TABLE sensor (
          id BIGINT NOT NULL,
          machine_id BIGINT NOT NULL,
          kind VARCHAR(64) NOT NULL,
          reading DOUBLE NOT NULL
        ) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1
        """,
        """
        CREATE TABLE plant_to_line (
          id BIGINT NOT NULL,
          src_id BIGINT NOT NULL,
          dst_id BIGINT NOT NULL,
          tenant_id VARCHAR(64) NULL,
          weight DOUBLE NULL
        ) UNIQUE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1
        """,
        """
        CREATE TABLE line_to_machine (
          id BIGINT NOT NULL,
          src_id BIGINT NOT NULL,
          dst_id BIGINT NOT NULL,
          tenant_id VARCHAR(64) NULL
        ) UNIQUE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1
        """,
        """
        CREATE TABLE machine_to_sensor (
          id BIGINT NOT NULL,
          src_id BIGINT NOT NULL,
          dst_id BIGINT NOT NULL,
          tenant_id VARCHAR(64) NULL
        ) UNIQUE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1
        """,
    ):
        session.execute(ddl)


def _seed_ontology_data(session: DorisSession) -> None:
    session.execute(
        "INSERT INTO plant (id, name, region, tenant_id, tags, code) VALUES "
        "(1, 'Alpha Plant', 'north', 't-a', '100%_safe\\\\v1', 'P-A'), "
        "(2, 'Beta Plant', 'south', 't-b', '100X_safe/v1', 'P-B'), "
        "(3, 'Gamma Plant', 'north', NULL, 'normal_tag', 'P-C'), "
        "(4, 'Delta Plant', 'east', 't-a', 'urgent 100%Xsafe', 'P-D')"
    )
    session.execute(
        "INSERT INTO line (id, plant_code, name, status) VALUES "
        "(10, 'P-A', 'Line A1', 'active'), "
        "(11, 'P-A', 'Line A2', 'idle'), "
        "(12, 'P-B', 'Line B1', 'active'), "
        "(13, 'P-C', 'Line C1', 'active')"
    )
    session.execute(
        "INSERT INTO machine (id, line_id, name, fault_rate, tenant_id) VALUES "
        "(100, 10, 'M-100', 0.1, 't-a'), "
        "(101, 10, 'M-101', 0.5, 't-a'), "
        "(102, 11, 'M-102', 0.9, 't-a'), "
        "(103, 12, 'M-103', 0.2, 't-b'), "
        "(104, 13, 'M-104', 0.4, NULL)"
    )
    session.execute(
        "INSERT INTO sensor (id, machine_id, kind, reading) VALUES "
        "(1000, 100, 'temp', 70.0), "
        "(1001, 101, 'temp', 82.0), "
        "(1002, 102, 'vib', 3.5), "
        "(1003, 103, 'temp', 65.0)"
    )
    session.execute(
        "INSERT INTO plant_to_line (id, src_id, dst_id, tenant_id, weight) VALUES "
        "(1, 1, 10, 't-a', 1.0), "
        "(2, 1, 11, 't-a', 2.0), "
        "(3, 2, 12, 't-b', 1.5), "
        "(4, 3, 13, 't-a', 0.5)"
    )
    # Include a duplicate dst link from two different lines (via extra link to 100)
    # to test COUNT(DISTINCT count_source.`id`).
    session.execute(
        "INSERT INTO line_to_machine (id, src_id, dst_id, tenant_id) VALUES "
        "(10, 10, 100, 't-a'), "
        "(11, 10, 101, 't-a'), "
        "(12, 11, 100, 't-a'), "
        "(13, 11, 102, 't-a'), "
        "(14, 12, 103, 't-b'), "
        "(15, 13, 104, 't-a')"
    )
    session.execute(
        "INSERT INTO machine_to_sensor (id, src_id, dst_id, tenant_id) VALUES "
        "(100, 100, 1000, 't-a'), "
        "(101, 101, 1001, 't-a'), "
        "(102, 102, 1002, 't-a'), "
        "(103, 103, 1003, 't-b')"
    )


class UslAbacFixturesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.session = DorisSession(self.conn)
        self.session.execute("CREATE DATABASE ontology")
        self.session.execute("USE ontology")
        self.session.execute(_AUTH_POLICY_DDL)
        self.session.execute(_AUTH_POLICY_ALTER_0005)
        self.session.execute(_AUTH_POLICY_REVISION_DDL)
        self.session.execute(
            "INSERT INTO _auth_policy_revision (id, revision, updated_at) VALUES (1, 0, NOW())"
        )
        _create_ontology_schema(self.session)
        _seed_ontology_data(self.session)

    def tearDown(self) -> None:
        self.conn.close()

    def test_policy_crud_and_reload_thirteen_columns(self) -> None:
        params = [
            "pol-1", "t-a", "objectType", "plant", 0, "data", None,
            "read", "allow", '{"rolesAny":["analyst"]}', '{"op":"eq"}', 10, 1, "plant read",
        ]
        self.session.execute(_POLICY_INSERT_SQL, parameters=params)
        self.session.execute(_POLICY_BUMP_REVISION_SQL)

        rev = self.session.execute("SELECT id, revision FROM _auth_policy_revision WHERE id = 1")
        self.assertEqual(rev.rows, [(1, 1)])

        reloaded = self.session.execute(_POLICY_RELOAD_SQL)
        self.assertEqual(len(reloaded.columns), 13)
        self.assertEqual(reloaded.rows, [tuple(params[:13])])

        self.session.execute(_POLICY_DELETE_SQL, parameters=["pol-1"])
        self.session.execute(_POLICY_BUMP_REVISION_SQL)
        self.assertEqual(self.session.execute(_POLICY_RELOAD_SQL).rows, [])
        self.assertEqual(
            self.session.execute("SELECT revision FROM _auth_policy_revision WHERE id = 1").rows,
            [(2,)],
        )

    def test_compiled_abac_where_and_like_escape(self) -> None:
        sql = (
            "SELECT id FROM plant AS t1 "
            "WHERE (t1.`tenant_id` = ? OR t1.`tenant_id` IS NULL) "
            "AND t1.`region` IN (?, ?) "
            "AND NOT (t1.`tags` IS NULL) "
            "AND t1.`tags` LIKE ? ESCAPE '\\\\' "
            "ORDER BY t1.`id`"
        )
        self.assertEqual(
            self.session.execute(
                sql, parameters=["t-a", "north", "east", _escape_abac_contains("100%_safe\\v1")]
            ).rows,
            [(1,)],
        )
        # Ensure literal % and _ do not match '100%Xsafe' or '100X_safe'.
        self.assertEqual(
            self.session.execute(
                sql, parameters=["t-a", "north", "east", _escape_abac_contains("100%_safe")]
            ).rows,
            [(1,)],
        )
        self.assertEqual(
            self.session.execute(
                "SELECT id FROM plant AS t1 WHERE t1.`tenant_id` IS NOT NULL "
                "AND t1.`tags` LIKE ? ESCAPE '\\\\' ORDER BY t1.`id`",
                parameters=[_escape_abac_contains("100%")],
            ).rows,
            [(1,), (4,)],
        )

    def test_migration_0005_and_0006_hex_whitespace_quarantine(self) -> None:
        pre_0005_rows = [
            ("p-wild-legacy", "*", 0, 1),
            ("p-empty", "", 0, 1),
            ("p-space-end", "plant ", 0, 1),
            ("p-clean", "plant", 0, 1),
        ]
        for pid, res_id, is_wild, enabled in pre_0005_rows:
            self.session.execute(
                _POLICY_INSERT_SQL,
                parameters=[
                    pid, None, "objectType", res_id, is_wild, "data", None,
                    "read", "allow", None, None, 0, enabled, None,
                ],
            )
        self.session.execute(_MIGRATION_0005_QUARANTINE_SQL)

        # Post-0005 rows: opt-in wildcard plus ASCII/Unicode whitespace boundaries.
        post_0005_rows = [
            ("p-wild-optin", "*", 1, 1),
            ("p-tab", "\tplant", 0, 1),
            ("p-nbsp", "\u00a0plant", 0, 1),
            ("p-ideographic", "plant\u3000", 0, 1),
        ]
        for pid, res_id, is_wild, enabled in post_0005_rows:
            self.session.execute(
                _POLICY_INSERT_SQL,
                parameters=[
                    pid, None, "objectType", res_id, is_wild, "data", None,
                    "read", "allow", None, None, 0, enabled, None,
                ],
            )
        self.session.execute(_MIGRATION_0006_QUARANTINE_SQL)
        self.session.execute(_POLICY_BUMP_REVISION_SQL)

        enabled_ids = [
            r[0]
            for r in self.session.execute(
                "SELECT policy_id FROM _auth_policy WHERE enabled = 1 ORDER BY policy_id"
            ).rows
        ]
        self.assertEqual(enabled_ids, ["p-clean", "p-wild-optin"])


class UslRelationTraversalFixturesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.session = DorisSession(self.conn)
        self.session.execute("CREATE DATABASE ontology")
        self.session.execute("USE ontology")
        _create_ontology_schema(self.session)
        _seed_ontology_data(self.session)

    def tearDown(self) -> None:
        self.conn.close()

    def test_non_guided_search_around_with_interleaved_abac_params(self) -> None:
        sql = (
            "SELECT obj_t2.* "
            "FROM (SELECT * FROM plant AS t1 WHERE t1.`tenant_id` = ? AND t1.`region` = ?) AS t1 "
            "JOIN plant_to_line AS lk_t2 ON lk_t2.`src_id` = t1.`id` "
            "JOIN line AS obj_t2 ON obj_t2.`id` = lk_t2.`dst_id` "
            "WHERE lk_t2.`tenant_id` = ? AND obj_t2.`status` = ? "
            "ORDER BY obj_t2.`id`"
        )
        rows = self.session.execute(sql, parameters=["t-a", "north", "t-a", "active"]).rows
        self.assertEqual([r[0] for r in rows], [10])

    def test_flat_join_chain_aggregate_with_abac_on_clauses(self) -> None:
        sql = (
            "SELECT obj_t2.`status`, COUNT(DISTINCT obj_t3.`id`) AS machine_cnt "
            "FROM (SELECT * FROM plant AS t1 WHERE t1.`tenant_id` = ?) AS t1 "
            "JOIN plant_to_line AS lk_t2 "
            "  ON lk_t2.`src_id` = t1.`id` "
            "  AND lk_t2.`tenant_id` = ? "
            "JOIN line AS obj_t2 "
            "  ON obj_t2.`id` = lk_t2.`dst_id` "
            "JOIN line_to_machine AS lk_t3 "
            "  ON lk_t3.`src_id` = obj_t2.`id` "
            "  AND lk_t3.`tenant_id` = ? "
            "JOIN machine AS obj_t3 "
            "  ON obj_t3.`id` = lk_t3.`dst_id` "
            "  AND obj_t3.`tenant_id` = ? "
            "GROUP BY obj_t2.`status` "
            "ORDER BY obj_t2.`status`"
        )
        rows = self.session.execute(sql, parameters=["t-a", "t-a", "t-a", "t-a"]).rows
        self.assertEqual(rows, [("active", 2), ("idle", 2)])

    def test_correlated_exists_has_links_to(self) -> None:
        sql = (
            "SELECT t1.`id`, t1.`name` "
            "FROM plant AS t1 "
            "WHERE EXISTS ( "
            "  SELECT 1 FROM plant_to_line _lnk "
            "  JOIN (SELECT * FROM line AS t2 WHERE t2.`status` = ?) AS t2 "
            "    ON t2.`id` = _lnk.`dst_id` "
            "  WHERE _lnk.`src_id` = t1.`id` AND _lnk.`tenant_id` = ? "
            ") "
            "ORDER BY t1.`id`"
        )
        rows = self.session.execute(sql, parameters=["idle", "t-a"]).rows
        self.assertEqual(rows, [(1, "Alpha Plant")])

    def test_bitmap_guided_scan_over_derived_table(self) -> None:
        sql = (
            "SELECT obj_t2.`id`, obj_t2.`name` "
            "FROM ("
            "  SELECT lk_bm.* "
            "  FROM plant_to_line AS lk_bm, "
            "       (SELECT bitmap_agg(`id`) AS bm FROM ("
            "         SELECT * FROM plant AS t1 WHERE t1.`region` = ?"
            "       ) _bm_inner) AS _hop_bm "
            "  WHERE bitmap_contains(_hop_bm.bm, lk_bm.`src_id`) "
            "    AND lk_bm.`tenant_id` = ?"
            ") AS lk_t2 "
            "JOIN line AS obj_t2 ON obj_t2.`id` = lk_t2.`dst_id` "
            "ORDER BY obj_t2.`id`"
        )
        rows = self.session.execute(sql, parameters=["north", "t-a"]).rows
        self.assertEqual(rows, [(10, "Line A1"), (11, "Line A2"), (13, "Line C1")])

    def test_multi_cte_feature_flatten_with_nested_with_ranked(self) -> None:
        sql = """
WITH base AS (
  SELECT t1.*
  FROM (SELECT * FROM plant AS t1 WHERE t1.`region` = ?) AS t1
),
feat_line_cnt AS (
  SELECT b.`id` AS entity_id, COUNT(lk1.`dst_id`) AS `line_count`
  FROM base b
  JOIN plant_to_line lk1 ON lk1.`src_id` = b.`id`
  GROUP BY b.`id`
),
feat_top_fault AS (
  WITH ranked AS (
    SELECT
      b.`id` AS entity_id,
      ent_agg.`fault_rate` AS _val,
      ROW_NUMBER() OVER (
        PARTITION BY b.`id`
        ORDER BY ent_agg.`fault_rate` DESC
      ) AS rn
    FROM base b
    JOIN plant_to_line lk1 ON lk1.`src_id` = b.`id`
    JOIN line_to_machine lk2 ON lk2.`src_id` = lk1.`dst_id`
    JOIN machine ent_agg ON ent_agg.`id` = lk2.`dst_id`
  )
  SELECT entity_id, AVG(_val) AS `top2_fault_avg`
  FROM ranked
  WHERE rn <= 2
  GROUP BY entity_id
)
SELECT
  b.`id`,
  feat_line_cnt.`line_count`,
  feat_top_fault.`top2_fault_avg`
FROM base b
LEFT JOIN feat_line_cnt ON feat_line_cnt.entity_id = b.`id`
LEFT JOIN feat_top_fault ON feat_top_fault.entity_id = b.`id`
ORDER BY b.`id`
"""
        rows = self.session.execute(sql, parameters=["north"]).rows
        self.assertEqual(rows, [(1, 2, 0.7), (3, 1, 0.4)])

    def test_correlated_insert_into_link_where_not_exists_idempotent(self) -> None:
        self.session.execute(
            "INSERT INTO plant (id, name, region, tenant_id, tags, code) "
            "VALUES (5, 'Epsilon Plant', 'west', 't-a', 'new', 'P-E')"
        )
        self.session.execute(
            "INSERT INTO line (id, plant_code, name, status) "
            "VALUES (14, 'P-E', 'Line E1', 'active')"
        )
        self.session.execute(
            "CREATE TABLE link_auto ("
            "  src_id BIGINT NOT NULL, "
            "  dst_id BIGINT NOT NULL"
            ") DUPLICATE KEY(src_id, dst_id) DISTRIBUTED BY HASH(src_id) BUCKETS 1"
        )
        inner_join_sql = (
            "INSERT INTO link_auto (`src_id`, `dst_id`) "
            "SELECT src.`id`, dst.`id` "
            "FROM plant src "
            "INNER JOIN line dst ON dst.`plant_code` = src.`code` "
            "WHERE src.`id` = ? "
            "AND NOT EXISTS ( "
            "  SELECT 1 FROM link_auto lk "
            "  WHERE lk.`src_id` = src.`id` AND lk.`dst_id` = dst.`id` "
            ")"
        )
        self.session.execute(inner_join_sql, parameters=[5])
        self.session.execute(inner_join_sql, parameters=[5])
        self.assertEqual(
            self.session.execute("SELECT src_id, dst_id FROM link_auto").rows,
            [(5, 14)],
        )

        comma_join_sql = (
            "INSERT INTO link_auto (`src_id`, `dst_id`) "
            "SELECT src.`id`, dst.`id` "
            "FROM plant src, line dst "
            "WHERE src.`code` = ? "
            "AND dst.`plant_code` = ? "
            "AND NOT EXISTS ( "
            "  SELECT 1 FROM link_auto lk "
            "  WHERE lk.`src_id` = src.`id` AND lk.`dst_id` = dst.`id` "
            ")"
        )
        self.session.execute(comma_join_sql, parameters=["P-A", "P-A"])
        self.session.execute(comma_join_sql, parameters=["P-A", "P-A"])
        self.assertEqual(
            self.session.execute(
                "SELECT src_id, dst_id FROM link_auto ORDER BY src_id, dst_id"
            ).rows,
            [(1, 10), (1, 11), (5, 14)],
        )


class UslMigrationSeedFixturesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.session = DorisSession(self.conn)
        self.session.execute("CREATE DATABASE ontology")
        self.session.execute("USE ontology")
        self.session.execute(_META_OBJECT_TYPE_DDL)
        self.session.execute(_META_OBJECT_TYPE_FIELD_DDL)
        self.session.execute(_META_ALLOCATOR_EVENT_DDL)
        self.session.execute(_META_SCHEMA_OPERATION_DDL)

    def tearDown(self) -> None:
        self.conn.close()

    def test_migration_0009_seed_empty_then_populated_then_idempotent(self) -> None:
        # Empty legacy tables: nothing inserted.
        self.session.execute(_SEED_PARENT_0009)
        self.session.execute(_SEED_FIELD_0009)
        self.assertEqual(
            self.session.execute("SELECT COUNT(*) FROM _meta_object_type_id_allocator_event").rows,
            [(0,)],
        )

        # Populate legacy metadata tables with gaps.
        self.session.execute(
            "INSERT INTO _meta_object_type (object_type_id, id, table_name, id_column, description, domain_id) "
            "VALUES ('plant', 3, 'plant', 'id', NULL, 'd1'), ('line', 7, 'line', 'id', NULL, 'd1')"
        )
        self.session.execute(
            "INSERT INTO _meta_object_type_field (object_type_id, field_name, id, column_name, column_type, categorical, description) "
            "VALUES ('plant', 'name', 12, 'name', 'VARCHAR(128)', 0, NULL)"
        )

        self.session.execute(_SEED_PARENT_0009)
        self.session.execute(_SEED_FIELD_0009)
        # Re-running is idempotent even after higher IDs appear.
        self.session.execute(
            "INSERT INTO _meta_object_type (object_type_id, id, table_name, id_column, description, domain_id) "
            "VALUES ('machine', 99, 'machine', 'id', NULL, 'd1')"
        )
        self.session.execute(_SEED_PARENT_0009)
        self.session.execute(_SEED_FIELD_0009)

        rows = self.session.execute(
            "SELECT allocator_name, event_token, previous_high_watermark, high_watermark, "
            "range_start, range_end, allocation_count "
            "FROM _meta_object_type_id_allocator_event ORDER BY allocator_name"
        ).rows
        self.assertEqual(
            rows,
            [
                ("object_type_field", "00000000-0000-4000-8000-000000000902", 0, 12, 1, 12, 12),
                ("object_type_parent", "00000000-0000-4000-8000-000000000901", 0, 7, 1, 7, 7),
            ],
        )

    def test_from_less_insert_schema_operation_where_not_exists(self) -> None:
        params = [
            "op-1", "plant", "create", "prepared",
            None, '{"id":"plant"}', None, "hash-1",
            None, "plant", None, None, "phash-1", None, "plant",
        ]
        self.session.execute(_INSERT_SCHEMA_OP_SQL, parameters=params)
        second = list(params)
        second[0] = "op-2"
        self.session.execute(_INSERT_SCHEMA_OP_SQL, parameters=second)

        rows = self.session.execute(
            "SELECT object_type_id, operation_id, kind, phase FROM _meta_object_type_schema_operation"
        ).rows
        self.assertEqual(rows, [("plant", "op-1", "create", "prepared")])


class UslCountQueryFixturesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.session = DorisSession(self.conn)
        self.session.execute("CREATE DATABASE ontology")
        self.session.execute("USE ontology")
        _create_ontology_schema(self.session)
        _seed_ontology_data(self.session)
        self.session.execute(_META_OBJECT_TYPE_DDL)
        self.session.execute(_PAT_DDL)

    def tearDown(self) -> None:
        self.conn.close()

    def test_load_count_and_count_distinct_over_multi_hop_derived_query(self) -> None:
        simple_load = "SELECT t1.* FROM plant AS t1 WHERE t1.`tenant_id` = ?"
        self.assertEqual(
            self.session.execute(
                f"SELECT COUNT(*) AS cnt FROM ({simple_load}) AS count_source",
                parameters=["t-a"],
            ).rows,
            [(2,)],
        )

        # Plant 1 -> Lines 10 & 11 -> both link to Machine 100 (duplicate id=100).
        multi_hop_load = (
            "SELECT obj_t3.* "
            "FROM ("
            "  SELECT obj_t2.* "
            "  FROM (SELECT * FROM plant AS t1 WHERE t1.`id` = ?) AS t1 "
            "  JOIN plant_to_line AS lk_t2 ON lk_t2.`src_id` = t1.`id` "
            "  JOIN line AS obj_t2 ON obj_t2.`id` = lk_t2.`dst_id`"
            ") AS t2 "
            "JOIN line_to_machine AS lk_t3 ON lk_t3.`src_id` = t2.`id` "
            "JOIN machine AS obj_t3 ON obj_t3.`id` = lk_t3.`dst_id`"
        )
        self.assertEqual(
            self.session.execute(
                f"SELECT COUNT(*) AS cnt FROM ({multi_hop_load}) AS count_source",
                parameters=[1],
            ).rows,
            [(4,)],
        )
        self.assertEqual(
            self.session.execute(
                f"SELECT COUNT(DISTINCT count_source.`id`) AS cnt FROM ({multi_hop_load}) AS count_source",
                parameters=[1],
            ).rows,
            [(3,)],
        )

    def test_outgoing_and_incoming_relation_counts(self) -> None:
        outgoing = (
            "SELECT COUNT(*) AS cnt FROM plant_to_line AS lk_plant_to_line "
            "INNER JOIN line AS tgt_plant_to_line ON tgt_plant_to_line.`id` = lk_plant_to_line.`dst_id` "
            "WHERE lk_plant_to_line.`src_id` = ? "
            "AND lk_plant_to_line.`tenant_id` = ? "
            "AND tgt_plant_to_line.`status` = ?"
        )
        self.assertEqual(
            self.session.execute(outgoing, parameters=[1, "t-a", "active"]).rows,
            [(1,)],
        )
        incoming = (
            "SELECT COUNT(*) AS cnt FROM line_to_machine AS lk_line_to_machine "
            "INNER JOIN line AS tgt_line_to_machine ON tgt_line_to_machine.`id` = lk_line_to_machine.`src_id` "
            "WHERE lk_line_to_machine.`dst_id` = ? "
            "AND lk_line_to_machine.`tenant_id` = ? "
            "AND tgt_line_to_machine.`status` = ?"
        )
        self.assertEqual(
            self.session.execute(incoming, parameters=[100, "t-a", "active"]).rows,
            [(1,)],
        )

    def test_search_count_case_insensitive_like(self) -> None:
        sql = (
            "SELECT COUNT(*) AS total FROM plant AS t "
            "WHERE (LOWER(CAST(`name` AS CHAR)) LIKE LOWER(?) "
            "OR LOWER(CAST(`region` AS CHAR)) LIKE LOWER(?)) "
            "AND t.`tenant_id` = ?"
        )
        self.assertEqual(
            self.session.execute(sql, parameters=["%ALPHA%", "%NORTH%", "t-a"]).rows,
            [(1,)],
        )

    def test_metadata_duplicate_id_check(self) -> None:
        dup_sql = "SELECT id FROM _meta_object_type GROUP BY id HAVING COUNT(*) > 1 LIMIT 1"
        self.session.execute(
            "INSERT INTO _meta_object_type (object_type_id, id, table_name, id_column, description, domain_id) "
            "VALUES ('plant', 1, 'plant', 'id', NULL, 'd1'), ('line', 2, 'line', 'id', NULL, 'd1')"
        )
        self.assertEqual(self.session.execute(dup_sql).rows, [])
        self.session.execute(
            "INSERT INTO _meta_object_type (object_type_id, id, table_name, id_column, description, domain_id) "
            "VALUES ('machine', 1, 'machine', 'id', NULL, 'd1')"
        )
        self.assertEqual(self.session.execute(dup_sql).rows, [(1,)])

    def test_active_pat_count(self) -> None:
        self.session.execute(
            "INSERT INTO _pat (pat_id, token_hash, subject, tenant_id, name, claims_json, "
            "created_at, expires_at, last_used_at, revoked, revoked_at, created_by) VALUES "
            "('pat-1', 'h1', 'alice', 't-a', 'active', NULL, NOW(), TIMESTAMPADD(DAY, 1, NOW()), NULL, 0, NULL, 'admin'), "
            "('pat-2', 'h2', 'alice', 't-a', 'revoked', NULL, NOW(), TIMESTAMPADD(DAY, 1, NOW()), NULL, 1, NOW(), 'admin'), "
            "('pat-3', 'h3', 'alice', 't-a', 'expired', NULL, TIMESTAMPADD(DAY, -2, NOW()), TIMESTAMPADD(DAY, -1, NOW()), NULL, 0, NULL, 'admin'), "
            "('pat-4', 'h4', 'bob', 't-a', 'other', NULL, NOW(), TIMESTAMPADD(DAY, 1, NOW()), NULL, 0, NULL, 'admin')"
        )
        sql = "SELECT COUNT(*) FROM _pat WHERE subject = ? AND revoked = 0 AND expires_at > NOW()"
        self.assertEqual(self.session.execute(sql, parameters=["alice"]).rows, [(1,)])


class UslPreparedProtocolFixturesTest(unittest.TestCase):
    def test_key_usl_queries_over_mysql_prepared_protocol(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE ontology")
                client.init_db("ontology")
                client.query(_AUTH_POLICY_DDL)
                client.query(_AUTH_POLICY_ALTER_0005)
                client.query(_AUTH_POLICY_REVISION_DDL)
                client.query(
                    "INSERT INTO _auth_policy_revision (id, revision, updated_at) VALUES (1, 0, NOW())"
                )
                client.query(_META_SCHEMA_OPERATION_DDL)
                client.query(
                    "CREATE TABLE plant ("
                    "  id BIGINT NOT NULL, name VARCHAR(128) NOT NULL, region VARCHAR(64) NOT NULL, "
                    "  tenant_id VARCHAR(64) NULL, tags VARCHAR(255) NULL, code VARCHAR(64) NULL"
                    ") DUPLICATE KEY(id)"
                )
                client.query(
                    "CREATE TABLE line ("
                    "  id BIGINT NOT NULL, plant_code VARCHAR(64) NOT NULL, "
                    "  name VARCHAR(128) NOT NULL, status VARCHAR(32) NOT NULL"
                    ") DUPLICATE KEY(id)"
                )
                client.query(
                    "CREATE TABLE plant_to_line ("
                    "  id BIGINT NOT NULL, src_id BIGINT NOT NULL, dst_id BIGINT NOT NULL, tenant_id VARCHAR(64) NULL"
                    ") UNIQUE KEY(id)"
                )
                client.query(
                    "INSERT INTO plant (id, name, region, tenant_id, tags, code) VALUES "
                    "(1, 'Alpha Plant', 'north', 't-a', '100%_safe\\\\v1', 'P-A'), "
                    "(2, 'Beta Plant', 'south', 't-a', '100X_safe', 'P-B')"
                )
                client.query(
                    "INSERT INTO line (id, plant_code, name, status) VALUES "
                    "(10, 'P-A', 'Line A1', 'active')"
                )
                client.query(
                    "INSERT INTO plant_to_line (id, src_id, dst_id, tenant_id) VALUES "
                    "(1, 1, 10, 't-a')"
                )

                # Policy CRUD over prepared protocol.
                stmt_ins, count = client.prepare(_POLICY_INSERT_SQL)
                self.assertEqual(count, 14)
                client.execute(stmt_ins, [
                    "pol-1", "t-a", "objectType", "plant", 0, "data", None,
                    "read", "allow", None, None, 0, 1, "desc",
                ])
                self.assertEqual(len(client.query(_POLICY_RELOAD_SQL).rows), 1)
                stmt_del, count = client.prepare(_POLICY_DELETE_SQL)
                self.assertEqual(count, 1)
                client.execute(stmt_del, ["pol-1"])
                self.assertEqual(client.query(_POLICY_RELOAD_SQL).rows, [])

                # LIKE ? ESCAPE '\\' over prepared protocol.
                stmt_like, count = client.prepare(
                    "SELECT id FROM plant AS t1 WHERE t1.`tenant_id` = ? "
                    "AND t1.`tags` LIKE ? ESCAPE '\\\\' ORDER BY t1.`id`"
                )
                self.assertEqual(count, 2)
                self.assertEqual(
                    client.execute(stmt_like, ["t-a", _escape_abac_contains("100%_safe\\v1")]).rows,
                    [[1]],
                )

                # Non-guided SearchAround with interleaved ABAC bindings.
                stmt_sa, count = client.prepare(
                    "SELECT obj_t2.`id` "
                    "FROM (SELECT * FROM plant AS t1 WHERE t1.`tenant_id` = ? AND t1.`region` = ?) AS t1 "
                    "JOIN plant_to_line AS lk_t2 ON lk_t2.`src_id` = t1.`id` "
                    "JOIN line AS obj_t2 ON obj_t2.`id` = lk_t2.`dst_id` "
                    "WHERE lk_t2.`tenant_id` = ? AND obj_t2.`status` = ?"
                )
                self.assertEqual(count, 4)
                self.assertEqual(client.execute(stmt_sa, ["t-a", "north", "t-a", "active"]).rows, [[10]])

                # Search count with LOWER(CAST(... AS CHAR)) LIKE LOWER(?).
                stmt_cnt, count = client.prepare(
                    "SELECT COUNT(*) AS total FROM plant AS t "
                    "WHERE (LOWER(CAST(`name` AS CHAR)) LIKE LOWER(?) "
                    "OR LOWER(CAST(`region` AS CHAR)) LIKE LOWER(?)) "
                    "AND t.`tenant_id` = ?"
                )
                self.assertEqual(count, 3)
                self.assertEqual(client.execute(stmt_cnt, ["%ALPHA%", "%SOUTH%", "t-a"]).rows, [[2]])

                # Multi-CTE feature flatten with nested WITH ranked AS (...) over prepared protocol.
                stmt_cte, count = client.prepare("""
WITH base AS (
  SELECT t1.* FROM (SELECT * FROM plant AS t1 WHERE t1.`region` = ?) AS t1
),
feat_top AS (
  WITH ranked AS (
    SELECT b.`id` AS entity_id,
           ROW_NUMBER() OVER (PARTITION BY b.`id` ORDER BY lk.`dst_id` DESC) AS rn
    FROM base b
    JOIN plant_to_line lk ON lk.`src_id` = b.`id`
  )
  SELECT entity_id, COUNT(*) AS `cnt` FROM ranked WHERE rn <= 2 GROUP BY entity_id
)
SELECT b.`id`, feat_top.`cnt` FROM base b LEFT JOIN feat_top ON feat_top.entity_id = b.`id`
""")
                self.assertEqual(count, 1)
                self.assertEqual(client.execute(stmt_cte, ["north"]).rows, [[1, 1]])

                # Correlated comma-join INSERT ... WHERE NOT EXISTS over prepared protocol.
                client.query(
                    "CREATE TABLE link_auto (src_id BIGINT NOT NULL, dst_id BIGINT NOT NULL) "
                    "DUPLICATE KEY(src_id, dst_id)"
                )
                stmt_lk, count = client.prepare(
                    "INSERT INTO link_auto (`src_id`, `dst_id`) "
                    "SELECT src.`id`, dst.`id` FROM plant src, line dst "
                    "WHERE src.`code` = ? AND dst.`plant_code` = ? "
                    "AND NOT EXISTS ("
                    "  SELECT 1 FROM link_auto lk WHERE lk.`src_id` = src.`id` AND lk.`dst_id` = dst.`id`"
                    ")"
                )
                self.assertEqual(count, 2)
                client.execute(stmt_lk, ["P-A", "P-A"])
                client.execute(stmt_lk, ["P-A", "P-A"])
                self.assertEqual(
                    client.query("SELECT src_id, dst_id FROM link_auto").rows,
                    [["1", "10"]],
                )

                # FROM-less INSERT ... SELECT ... WHERE NOT EXISTS over prepared protocol.
                stmt_op, count = client.prepare(_INSERT_SCHEMA_OP_SQL)
                self.assertEqual(count, 15)
                op_params = [
                    "op-1", "plant", "create", "prepared",
                    None, "{}", None, "h1", None, "plant", None, None, "p1", None, "plant",
                ]
                client.execute(stmt_op, op_params)
                op_params[0] = "op-2"
                client.execute(stmt_op, op_params)
                self.assertEqual(
                    client.query(
                        "SELECT operation_id FROM _meta_object_type_schema_operation"
                    ).rows,
                    [["op-1"]],
                )
            finally:
                client.close()


class UslCommaJoinRegressionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.session = DorisSession(self.conn)
        self.session.execute("CREATE DATABASE ontology")
        self.session.execute("USE ontology")
        self.session.execute(
            "CREATE TABLE a (id BIGINT NOT NULL, name VARCHAR(32) NOT NULL) DUPLICATE KEY(id)"
        )
        self.session.execute(
            "CREATE TABLE b (id BIGINT NOT NULL, a_id BIGINT NOT NULL, val BIGINT NOT NULL) "
            "DUPLICATE KEY(id)"
        )
        self.session.execute(
            "CREATE TABLE c (id BIGINT NOT NULL, code VARCHAR(32) NOT NULL) DUPLICATE KEY(id)"
        )
        self.session.execute("INSERT INTO a VALUES (1, 'Alpha')")
        self.session.execute("INSERT INTO b VALUES (10, 1, 99)")
        self.session.execute("INSERT INTO c VALUES (1, 'C-1')")

    def tearDown(self) -> None:
        self.conn.close()

    def test_comma_join_after_join_on_using_and_join_variants(self) -> None:
        for sql, expected in (
            (
                "SELECT a.id, b.val, c.code FROM a JOIN b ON a.id = b.a_id, c WHERE c.id = a.id",
                [(1, 99, "C-1")],
            ),
            (
                ("SELECT a.id, b.val, c.code FROM a LEFT JOIN b ON COALESCE(a.id, 0) = b.a_id, c "
                 "WHERE c.id = a.id"),
                [(1, 99, "C-1")],
            ),
            (
                "SELECT a.id, b.val, c.code FROM a CROSS JOIN b, c WHERE c.id = a.id",
                [(1, 99, "C-1")],
            ),
            (
                "SELECT a.id, b.val, c.code FROM a JOIN c USING (id), b WHERE b.a_id = a.id",
                [(1, 99, "C-1")],
            ),
            (
                "SELECT a.id, c.code FROM a NATURAL JOIN c",
                [(1, "C-1")],
            ),
            (
                "SELECT a.id, b.val, c.code FROM a NATURAL JOIN c, b WHERE b.a_id = a.id",
                [(1, 99, "C-1")],
            ),
            (
                ("SELECT a.id, b.val, c.code FROM a JOIN b "
                 "ON LEFT(a.name, 1) = 'A' AND a.id = b.a_id, c WHERE c.id = a.id"),
                [(1, 99, "C-1")],
            ),
            (
                ("SELECT a.id, b.val, c.code FROM a JOIN b "
                 "ON RIGHT(a.name, 1) = 'a' AND a.id = b.a_id, c WHERE c.id = a.id"),
                [(1, 99, "C-1")],
            ),
        ):
            with self.subTest(sql=sql):
                self.assertEqual(self.session.execute(sql).rows, expected)

    def test_cte_after_memory_block_tvf_comma_join(self) -> None:
        sql = 'WITH c AS (SELECT 1 AS id) SELECT * FROM memory_block("session_id" = "s", "name" = "n"), c'
        indexes = _cte_relation_indexes(sql)
        self.assertEqual(len(indexes), 1)
        idx = next(iter(indexes))
        self.assertTrue(sql.endswith(", c"))
        self.assertGreater(idx, 0)

    def test_infer_projection_types_for_comma_joined_cte(self) -> None:
        result = self.session.execute(
            "WITH cx AS (SELECT id, code FROM c) "
            "SELECT a.id, cx.code FROM a, cx WHERE cx.id = a.id"
        )
        self.assertEqual(result.rows, [(1, "C-1")])
        self.assertEqual(result.column_types, ["BIGINT", "VARCHAR(32)"])

    def test_database_qualified_columns_with_comma_join(self) -> None:
        result = self.session.execute(
            "SELECT ontology.a.id, ontology.b.val "
            "FROM ontology.a, ontology.b "
            "WHERE ontology.a.id = ontology.b.a_id"
        )
        self.assertEqual(result.rows, [(1, 99)])

    def test_trim_and_substring_from_not_treated_as_table_clause(self) -> None:
        sql = "SELECT TRIM('A' FROM name), SUBSTRING(name FROM 1, 5) FROM a"
        tokens = _tokens(sql)
        positions = _relation_positions(tokens, {"FROM", "JOIN"})
        self.assertEqual(
            [(kw, tokens[idx].value) for kw, idx in positions],
            [("FROM", "a")],
        )


if __name__ == "__main__":
    unittest.main()
