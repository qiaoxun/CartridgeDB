# Apache Doris 兼容服务（DorisCompat v1）

CartridgeDB 提供一个本地 Doris 兼容子集，使用 MySQL 文本协议监听端口 **9030**，数据存入每个项目自己的 `data/<项目>/doris.db`。它不是 Doris 集群，也不包含 FE/BE、分布式存储、Stream Load 或完整的 Doris SQL 引擎。DorisCompat 服务要求 **Python 3.11+**，以便在 SQLite 边界强制单值长度上限。

Doris 的 MySQL 协议查询端口默认是 9030；客户端连接示例见 [Doris 官方连接文档](https://doris.apache.org/docs/4.x/connection-integration/mysql-proto/)。

## Memory-block BE HTTP compatibility

The memory-block HTTP listener is disabled unless both `memory_block_port` and a non-empty `memory_block_auth_token` are configured. An enabled port with an empty token is rejected at startup. The listener always binds to `127.0.0.1`, even if the Doris server uses a non-loopback `server.bind`, because this transport has no TLS. It accepts only the USL endpoints `PUT /api/memory_block/{session_id}/{block_name}`, `DELETE /api/memory_block/{session_id}/{block_name}`, and `DELETE /api/memory_block/{session_id}`. Send the token in `Auth-Token`; comparison is exact and constant-time, and omitted or incorrect tokens return 401.

Remote or container USL memory-block integration is not supported directly. If it is explicitly required, put a trusted local TLS tunnel or proxy in front of the loopback listener and keep the token secret. Session IDs share this token-protected local trust domain; they are not per-principal identities.

## FE bootstrap and local backend compatibility

Set `fe_http_port` to enable the separate, loopback-only FE health listener. It defaults to port 8030 when configured in `config.jsonc`; use `0` for an ephemeral test port. The listener exposes exactly `GET /api/bootstrap` and returns `{"status":"OK","msg":"Success"}`. It is deliberately unauthenticated because it returns only this static health body; no token is required. It does not expose console assets, a general FE REST API, or management endpoints. Because there is no native TLS, startup rejects `fe_http_port` whenever the Doris protocol bind is not loopback.

```jsonc
"doris": {
  "enabled": true,
  "port": 9030,
  "fe_http_port": 8030,
  "backend_port": 9050
}
```

`SHOW BACKENDS` always reports one deterministic virtual local backend (`BackendId=1`, `127.0.0.1`, `Alive=true`, `NodeRole=MIX`, `LastHeartbeat=NULL`, `Status={"local":true}`). No real BE process is launched, even when the FE listener is enabled. `ALTER SYSTEM ADD BACKEND '127.0.0.1:9050'` is accepted as an idempotent local no-op; `localhost` and IPv6 loopback spellings are also accepted for the configured `backend_port`. `ADMIN SET FRONTEND CONFIG ('force_olap_table_replication_num' = '1')` is accepted as a single-node no-op; any value other than `'1'`, other `ADMIN` keys/commands, remote backend hosts, different ports, backend lists, DROP/DECOMMISSION, and every other `ALTER SYSTEM` form return error 1235. Replica placement, heartbeats, and distributed scheduling are strictly local-only and no cluster state is persisted.

## Catalog administration and live PostgreSQL catalogs (Task 7.3)

DorisCompat supports the catalog statements emitted by `doris-fe-entrypoint.sh`:

- `CREATE CATALOG [IF NOT EXISTS] <name> PROPERTIES ('type'='jdbc', 'user'=..., 'password'=..., 'jdbc_url'='jdbc:postgresql://host[:port]/db', ['driver_class'='org.postgresql.Driver'], ['driver_url'=...])`
- `DROP CATALOG [IF EXISTS] <name>`
- `SHOW CATALOGS [LIKE '<pattern>']`
- `SHOW CREATE CATALOG <name>`
- `REFRESH CATALOG <name>`

`SWITCH <catalog>`, non-`jdbc` catalog types, non-PostgreSQL `driver_class`, and unknown properties return error 1235. `driver_url` is **never fetched** (SSRF protection); only its scheme/host/path are retained for display. Startup JSONL snapshot catalogs take precedence on name conflict (`CREATE CATALOG IF NOT EXISTS` is a no-op; `DROP CATALOG` and `REFRESH CATALOG` refuse to mutate snapshot catalogs).

Live PostgreSQL reads use a minimal stdlib-only PostgreSQL v3 wire client (trust, cleartext, MD5, and SCRAM-SHA-256; plain TCP only — no TLS, zero third-party dependencies). Outbound connections are restricted by `services.doris.allowed_pg_hosts` (defaults to loopback-only: `127.0.0.1`, `localhost`, `::1`). Connectivity is lazy (first query or `REFRESH CATALOG`). Referenced `catalog.schema.table` relations are fetched read-only into connection-local SQLite temp tables under `100,000`-row, `64 MiB`, and `30s` limits, then executed locally in SQLite; cached temp tables are cleared on `REFRESH CATALOG`, `DROP CATALOG`, and session reset. Writes and DDL against external catalog tables return error `1044 HY000`.

Catalog passwords are **never written** to `doris.db`, `SHOW CREATE CATALOG`, `information_schema`, logs, or error messages (replaced with `***`). Live passwords reside only in `DorisMiddleware` process memory; after a restart, metadata remains redacted and queries return error `1045` until `CREATE CATALOG IF NOT EXISTS` is re-run with matching host/port/database/user. `jdbc_url` rejects embedded userinfo and query parameters.

Blocks accept JSON with exactly `columns`, `types`, and `data`; session IDs and block names are ASCII-safe and at most 128 UTF-8 bytes each. Types are `BIGINT`, `DOUBLE`, `STRING`, or `BOOLEAN`, and input is bounded. Quotas include serialized block contents, identifier bytes, and a conservative 128-byte record overhead. Blocks are project-isolated in `doris.db`, are cleared whenever the Doris service starts (including restart), and are not durable across restarts. SQL supports only the fixed read relation `memory_block("session_id" = "...", "name" = "...")`, such as `SELECT BITMAP_AGG(entity_id) FROM memory_block("session_id" = "s1", "name" = "candidates")`. It does not implement a general BE HTTP API, TTL, or arbitrary table-valued functions.

## 1. 启动与连接

在设置页「服务与端口」启动 Apache Doris 服务，或在配置中启用自启动：

```jsonc
{
  "projects": [{
    "id": "default",
    "name": "默认项目",
    "data": "data",
    "services": {
      "doris": { "enabled": true, "port": 9030 }
    }
  }]
}
```

PyMySQL 示例：

```python
import pymysql

conn = pymysql.connect(
    host="127.0.0.1", port=9030, user="root", password="",
    charset="utf8mb4", autocommit=True,
)
try:
    with conn.cursor() as cur:
        cur.execute("CREATE DATABASE analytics")
        cur.execute("USE analytics")
        cur.execute(
            "CREATE TABLE events (event_id BIGINT, category VARCHAR(32), amount DOUBLE) "
            "DUPLICATE KEY(event_id) DISTRIBUTED BY HASH(event_id) BUCKETS 2")
        cur.executemany(
            "INSERT INTO events VALUES (%s, %s, %s)",
            [(1, "beam", 13.6), (2, "analysis", 42.0)])
        cur.execute("SELECT category, SUM(amount) FROM events GROUP BY category")
        print(cur.fetchall())
finally:
    conn.close()
```

示例使用 `autocommit=True`。服务也支持 MySQL 会话的 `AUTOCOMMIT=0`、`BEGIN` / `START TRANSACTION`、`COMMIT` 和 `ROLLBACK`。`SET NAMES` 与 `SET CHARACTER SET` 接受 ASCII 字母、数字、下划线组成的引号或未引号字符集名，以及同样校验的可选 `COLLATE` 名称；名称仅作词法校验，不检查是否实际存在。这些语句是兼容 no-op，DorisCompat 不改变内部编码或排序语义。其他字符、未闭合引号和多余语法尾部会被拒绝，名称不会拼入 SQL。关闭 autocommit 后，DML 和 SELECT 使用当前 SQLite 事务；断开连接或 `COM_RESET_CONNECTION` 会回滚未提交的 DML 更改。与 MySQL/Doris 一致，DDL 语句（`CREATE/DROP DATABASE`、`CREATE/DROP/TRUNCATE/ALTER TABLE`，含 CTAS）会先隐式提交当前活动事务，并在独立的 SQLite 原子写事务中执行：成功时立即提交并保持 `autocommit=0` 不变（`SERVER_STATUS_IN_TRANS` 清零，其他连接立即可见）；失败时完整回滚，不留部分 schema 或数据变更。事务只覆盖本地单个 `doris.db`，不提供 Doris FE/BE 分布式事务语义。

安装了 MySQL 命令行客户端时，可以连接并执行文本 SQL：

```bash
mysql --protocol=TCP -h 127.0.0.1 -P 9030 -u root --skip-password
```

服务通过 MySQL 协议发送版本串 `5.7.99-DorisCompat-v1-...`，以兼容会解析数值版本前缀的 MySQL 客户端；它不表示兼容某个完整 Doris 或 MySQL 发行版。`SELECT VERSION()` 返回 DorisCompat 标识。

为让未修改的 `mysql_async` 0.34.2 能完成 TCP 启动探测，DorisCompat 只支持 `@@socket`、`@@max_allowed_packet` 和 `@@wait_timeout`，并接受 `@@session.` / `@@global.` 前缀。`socket` 返回 `NULL`，避免客户端尝试 Unix socket；`max_allowed_packet` 返回 `16,776,192`，不超过 16 MiB 协议响应预算；`wait_timeout` 返回并匹配协议的 8 小时命令空闲超时。这些表达式在文本和预处理结果中保留 VARCHAR/BIGINT MySQL 列类型。字面量、注释和标识符中的 `@` 不会改写。其他 `@@` 或用户 `@` 变量，以及 `SET @@...`，明确返回错误而不会交给 SQLite。

## 2. 配置与安全

默认只监听 `127.0.0.1`，默认不鉴权。Doris 配置与项目共用全局 `server.bind`；若绑定到非 loopback 地址，Doris 必须设置带非空密码的 `auth`：

```jsonc
"doris": {
  "enabled": true,
  "port": 9030,
  "auth": "root:change-me",
  "timezone_offset": "+08:00"
}
```

`timezone_offset` 是 `±HH:MM` 格式的固定 UTC 偏移，范围不超过 `±14:00`，默认 `+08:00`。DorisCompat 不读取 `DORIS_TIMEZONE_OFFSET` 环境变量或主机时区。无时区的输入按此偏移对应的墙上时间解释，生成的 DATETIME 结果仍是不带时区后缀的字符串。

服务仅支持 `mysql_native_password` 风格的单用户鉴权（与 USL/dbt 均使用单一 `root` 账号一致），不提供多用户/角色/GRANT 或压缩、LDAP、Kerberos、分布式 RBAC。支持通过 `tls_cert` 与 `tls_key` 启用可选的 MySQL `CLIENT_SSL`（TLSv1.2+，基于 Python 标准库 `ssl`）；未配置证书时不宣称安全用于不可信网络。控制台没有登录鉴权，也应保持本机监听。数据库、表和列标识符上限为 256 UTF-8 字节。

### 可配置限制与单写者并发（Milestone 8）

Doris 服务在 `services.doris` 中支持以下可选限制（默认值与原有上限一致）：`max_protocol_rows`（100,000）、`max_response_bytes`（16 MiB − 1 KiB）、`max_query_bytes`（1 MiB）、`query_timeout_seconds`（30.0）、`max_result_columns`（256，在 `COM_QUERY` 与 `COM_STMT_PREPARE`/`describe_select` 两侧均强制执行）、`max_sql_tokens`（4,096）、`max_sql_nesting`（32）、`max_prepared_statements`（256）、`sqlite_busy_timeout_ms`（5,000）、`max_concurrent_writers`（1，范围 1–64）和 `writer_wait_timeout_seconds`（5.0）。实测 USL `dw/dbt_ontology/target/compiled` 280 份 SQL 最大为 5,152 字节、596 token、6 层嵌套、约 96 列，默认值均保留充足余量。

并发写入采用 SQLite WAL + 每实例有界写入准入信号量（默认 1 个并发写语句，`COMMIT`/`ROLLBACK` 不占写锁避免自死锁）。排队超时或 SQLite `database is locked`/`busy` 统一映射为 MySQL 错误 `1205`（`HY000`）。SQLite 单文件写入仅提供本地单写者吞吐，不承诺 Doris FE/BE 分布式并发或横向扩展能力。

## 3. 本地快照外部目录（Task 5.3）

可为**单个项目**的 Doris 服务设置 `snapshot_import_root` 与 `snapshot_manifest`。相对 `snapshot_import_root` 按项目 `data` 目录解析。服务启动时只从该本地根目录导入 JSONL，不会连接 PostgreSQL、JDBC 或任何网络服务。两个选项必须一起设置；导入失败会阻止服务启动，并保留已有数据库文件中的上一份成功快照。

```jsonc
"doris": {
  "enabled": true,
  "port": 9030,
  "snapshot_import_root": "imports/salesforce",
  "snapshot_manifest": "manifest.json"
}
```

`manifest.json` 必须是 UTF-8 JSON，格式如下。`database` 是逻辑快照命名空间；USL 保持使用未改写的三段关系名 `catalog.schema.table`，例如 `pg_salesforce.00112233-4455-6677-8899-aabbccddeeff.staging_department`。UUID-like schema 名也可不加引号。

```json
{"version":1,"catalogs":[{"name":"pg_salesforce","database":"snapshot","schemas":[{"name":"00112233-4455-6677-8899-aabbccddeeff","tables":[{"name":"staging_department","snapshot":"department.jsonl","format":"jsonl","columns":[{"name":"id","type":"BIGINT"},{"name":"name","type":"VARCHAR"}]}]}]}]}
```

每个 JSONL 行必须是 UTF-8 JSON 对象，字段集与 `columns` 完全一致，值必须匹配声明类型。导入拒绝绝对路径、`..` traversal、符号链接、非法标识符、畸形 JSON/JSONL、超过 64 MiB 或 100,000 行的快照。数据先写入 staging 表，在同一 SQLite savepoint 中原子替换；失败不会替换最后一份成功快照。当前只实现 JSONL，CSV 尚未实现。

外部表只读，可用于 SELECT、JOIN、prepared 参数、CTE、集合、已支持的窗口查询，以及写入本地目标表的 `CREATE TABLE ... AS SELECT` 只读源。INSERT、UPDATE、DELETE、DROP、ALTER 和以外部表为目标的 DDL（包括以已注册外部快照目录表为目标的 CTAS）返回 Doris 只读错误（`1044 HY000`）。`information_schema.tables`/`columns` 显示逻辑 schema/table/column，并将表类型标为 `LOCAL SNAPSHOT`、注释为刷新提示；不会公开 `_doris_ext_*` 物理表名。它不声称或模拟 live JDBC、PostgreSQL 连通性、远端 schema discovery、增量同步、权限映射或事务。

## 4. DorisCompat v1 支持范围

### 数据库与表

- 多个逻辑数据库共存在一个项目的 `doris.db` 中；不同项目使用不同文件。
- 支持 `CREATE/DROP DATABASE`、`SHOW DATABASES`、`USE`。未选库时访问未限定表名返回错误。
- 支持 `DUPLICATE KEY` 和 `UNIQUE KEY` 表。Duplicate Key 的键列仅保留在元数据中，不作为唯一约束，重复键行都保留。Unique Key 仅接受标量键列：显式声明 `NULL` 会报错 1235，省略可空性时会与 Doris 一致按 `NOT NULL` 处理；普通 `INSERT` 对相同键执行本地 SQLite 原子整行替换。后续插入省略的非键列会取 SQLite 默认值或 `NULL`，不会保留旧行的值。
- **本地 implicit-default 兼容行为：**仅对带显式目标列列表的 `INSERT ... VALUES` 与 `INSERT ... SELECT`，DorisCompat 会在 SQLite 执行前为被省略、无声明 `DEFAULT`、非 nullable 且非 `AUTO_INCREMENT` 的列补充确定性本地值：文本类（`VARCHAR`/`CHAR`/`STRING`/`TEXT`/`JSON*`/IP/`VARIANT`/`TIME`）为空字符串，整数/布尔/`YEAR` 为 `0`，浮点为 `0.0`，`DECIMAL*`/`LARGEINT` 为文本 `'0'`。`DATE`/`DATETIME` 或其他不能安全推断的必填类型会在写入前返回错误，不会写入部分行。显式列中的 `DEFAULT` 或 `NULL` 不会被改写；声明 DEFAULT、nullable、AUTO_INCREMENT 与 Unique Key 的既有行为不变。这是为未修改 USL 初始化脚本添加的 CartridgeDB 本地兼容层，并不声称是通用 Doris 默认值规则。官方 Doris INSERT 语法允许目标列列表、`VALUES`（其中表达式可为 `DEFAULT`）和查询源；该层只在上述受限缺列情形补齐本地值，语义说明已据 [Doris INSERT 文档](https://doris.apache.org/docs/3.x/sql-manual/sql-statements/data-modification/DML/INSERT/) 转述。
- 支持 `CREATE TABLE [IF NOT EXISTS] ... [ENGINE=OLAP] [DUPLICATE|UNIQUE KEY(...)] [COMMENT '...'] [DISTRIBUTED ...] [PROPERTIES(...)] AS SELECT`，CTAS 从 SELECT 输出推断列名/类型并在 catalog 中保存独立于查询的 CREATE 定义；未指定键模型时使用首列作为 Duplicate Key，Unique Key 列强制 NOT NULL，源数据违反键约束会回滚表和 catalog 创建。
- 支持完整列序或完整显式列列表（含重排）的 `INSERT OVERWRITE [TABLE] target [(col1, ...)] SELECT ...`。先物化源查询再替换目标数据，因此支持安全自覆盖；Unique Key 仍整行替换，命名约束和 AUTO_INCREMENT 高水位保留，整个替换遵循 SQLite savepoint/外层事务回滚。prepared INSERT 可绑定源 SELECT 参数，按文本顺序传递。部分列覆盖、重复/未知列、非 SELECT 源、Doris 分区/tablet overwrite 会明确报错；分布式副本/分区语义不模拟。
- 支持外层圆括号包裹的查询源写入（`INSERT INTO tbl [(cols)] (SELECT ...)` / `(WITH ... SELECT ...)`），并在 `SHOW CREATE TABLE` 中以 Doris 风格换行输出 `\nUNIQUE KEY(...)` / `\nDUPLICATE KEY(...)`。
- 支持每表一个标量整数 `AUTO_INCREMENT` 列（`TINYINT`、`SMALLINT`、`INT`、`INTEGER`、`BIGINT`、`INT1/2/4/8`、`YEAR`）。省略列、插入 `NULL` 或默认模式下插入 `0` 时由 DorisCompat 从私有 SQLite catalog 高水位分配 ID；显式非零整数 ID 会按插入顺序推进后续分配。高水位与行处于同一 SQLite 写事务，重启后保留，回滚会撤销未提交分配；SQLite 写锁负责并发分配。文本和 prepared INSERT 的 OK 包返回本次插入第一条生成 ID（若本次全为显式非零值则返回第一行 ID），`LAST_INSERT_ID()` 返回当前连接最近一次含该列插入的对应 ID。`DESC`、`SHOW CREATE TABLE` 和 `information_schema.columns.EXTRA` 显示 `auto_increment`。DUPLICATE KEY 表不会因 AUTO_INCREMENT 列增加唯一约束；UNIQUE KEY 仍只按声明的唯一键执行替换。
- 支持 `CREATE/DROP/TRUNCATE TABLE`、`ALTER TABLE ... RENAME [TO] ...`，以及添加/删除/重命名普通列；这些操作会保留 AUTO_INCREMENT 元数据和序列。若 `ALTER TABLE ... ADD [COLUMN]` 重复添加的列名（不区分大小写）已有完全相同的已规范化声明类型、NULL 性、DEFAULT、AUTO_INCREMENT 标记和 COMMENT，DorisCompat 返回 `affected_rows=0` 的本地 no-op。任一属性不同仍返回 1060（SQLState `42S21`，消息为 `Column '<name>' already exists`），且不会改变表或 catalog；此窄规则不改变 SQLite、非 DorisCompat 路径或未支持的预处理 DDL 行为。
- 支持同一逻辑数据库内的 `ALTER TABLE [db.]target REPLACE WITH TABLE [db.]staging PROPERTIES('swap'='False'|'True')`。在当前 SQLite savepoint/事务内：`'swap'='False'` 将 staging 的物理表、数据和索引移到 target 的物理名，转移列定义、键模型、命名 UNIQUE 约束与 AUTO_INCREMENT 高水位，并删除旧 target 与 staging 目录项（提交后 staging 可安全执行 `DROP TABLE IF EXISTS`）；`'swap'='True'` 原子交换两张表的物理表、列定义、键模型、命名 UNIQUE 约束与 AUTO_INCREMENT 高水位，两张表均保留。失败及外层事务回滚会恢复两张表。跨库、分区/tablet 子句、未知属性和 `'true'`/`'false'` 以外的 `swap` 值明确报错。
- 支持 `ALTER TABLE ... MODIFY [COLUMN] <column> <type> [NULL|NOT NULL] [DEFAULT <literal>] [COMMENT <text>]`。通过原子 SQLite 表重建支持可证明安全的同存储类型放宽（例如 `VARCHAR(20)` 到 `VARCHAR(80)`、`INT` 到 `BIGINT`）、默认值更新和可空性变更；未显式给出的默认值与注释会保留。写入前检查已有 NULL，只有无 NULL 行时才能改为 `NOT NULL`。重建保留行、键模型、AUTO_INCREMENT 高水位、命名 UNIQUE 索引和列元数据，任何 SQLite/catalog 失败都会回滚。
- 支持 `ALTER TABLE ... ADD CONSTRAINT <name> UNIQUE (<columns>)`。与表现有 `UNIQUE KEY` 列相同的约束只记录命名元数据，不重复建索引；额外约束由本地 SQLite 唯一索引强制，并显示在 `SHOW CREATE TABLE` 中。重复数据时报 MySQL duplicate-key 错误 1062，索引与 catalog 元数据在同一 SQLite 事务中回滚。约束可使用已支持的标量列；不支持其他约束种类。该行为仅是本地唯一性校验，不代表 Doris 分布式索引。
- 支持 `UPDATE` 和 `DELETE FROM` 单表目标，含 `database.table`、可选目标别名和本地事务；UPDATE 支持绑定参数与表达式赋值，DELETE 支持 `WHERE` 条件和绑定谓词。两者均返回 SQLite 匹配行数，prepared UPDATE/DELETE 可用；Duplicate Key 删除所有匹配行，Unique Key 删除匹配键行。
- `DELETE` 拒绝 `information_schema` 写入、多表/USING/JOIN、PARTITION 和 `RETURNING` 语法；prepared DELETE 参数经 MySQL 二进制协议解码后仍以绑定参数传给 SQLite，不会拼接进 SQL。
- AUTO_INCREMENT 仅属于 CartridgeDB 的 DorisCompat 层；没有修改 USL 仓库或启用 USL 写入。
- 支持常见 `ENGINE=OLAP`、`DISTRIBUTED BY ... BUCKETS <n|AUTO>`、`PARTITION BY RANGE ...` 和 `PROPERTIES(...)` 建表选项的语法解析；这些物理设置不会在 SQLite 中生效。

### 查询与类型

- `SELECT` 支持 `WHERE`、常见 JOIN、`GROUP BY`、`HAVING`、`ORDER BY`、`LIMIT`，以及 `database.table.column` 限定列名；引用外部快照表时也支持四段列限定名 `catalog.schema.table.column`。支持 SQLite 可执行的 `WITH cte AS (SELECT ...) SELECT ...`、逗号分隔 CTE、有界 `WITH RECURSIVE`（含顶层、嵌套子查询、`CTAS`、`INSERT INTO ... WITH RECURSIVE`、`INSERT OVERWRITE`、自引用与 `UNION` / `UNION DISTINCT` / `UNION ALL` 递归成员）、派生表、标量子查询、`EXISTS` / `NOT EXISTS`、`IN (SELECT ...)` 与相关引用；同一 `WITH` 列表中的 CTE 名称按 SQLite 可见性解析，包含前向引用和自引用，嵌套 CTE 可局部遮蔽外层名称，CTE 名称优先于同名逻辑表。CTE 与嵌套 SQL 中的逻辑基础表名（含锚点与递归成员）按词法 token 重写，prepared 参数仍按 SQL 文本顺序绑定。prepared metadata 会沿依赖/前向/递归 CTE 传播可知列类型；无法推断的计算输出按 `VARCHAR` 传输，保证 PREPARE 与 EXECUTE 类型一致。`max_rows` / `max_bytes` 仅限制返回结果集；对于不收敛的递归 `UNION ALL` 以及 `CTAS` / `INSERT OVERWRITE` 物化过程，依赖 SQL 执行超时（`set_progress_handler` → 错误码 `3024`）及 `MAX_SQL_TOKENS = 4096`、`MAX_SQL_NESTING = 32` 兜底中止并回滚事务。
- 集合查询支持 `UNION`（去重）、`UNION ALL`（保留重复）、`INTERSECT` 和 `EXCEPT`，以及三种操作符的显式 `DISTINCT` 修饰符，按 SQLite 规则执行；结果列名与 prepared 列类型取第一分支，最终 `ORDER BY` / `LIMIT` 作用于整个集合。集合分支可出现在 CTE 或派生表中，所有分支的逻辑表名都会重写，prepared 占位符按 SQL 文本顺序绑定。仅接受 SQLite 与 Doris 顺序一致的查询；暂不支持 `INTERSECT ALL`、`EXCEPT ALL`、同一未嵌套集合链中混合 `INTERSECT` 与 `UNION` / `EXCEPT`，以及 `GROUPING SETS`。分支列数不一致时返回 SQLite 语法错误。集合查询继续受 SQL token、嵌套、行数、响应字节和执行时间限制。
- 窗口函数支持 `ROW_NUMBER() OVER (...)`、`DENSE_RANK() OVER (...)` 和单参数 `FIRST_VALUE(<expr>) OVER (...)`，窗口规范支持必需的 `ORDER BY ...` 与可选 `PARTITION BY ... ORDER BY ...`。窗口和行号按 SQLite 执行，因此 `CASE` 排序表达式、`NULLS FIRST/LAST` 及 SQLite 默认 NULL 排序均保留；`ROW_NUMBER()` 和 `DENSE_RANK()` 的 prepared 结果列类型报告为 `BIGINT`，`FIRST_VALUE(<expr>)` 推断自其参数表达式。支持 `QUALIFY <predicate>`（含 CTE、派生表、`UNION` 分支、CTAS、`INSERT OVERWRITE` 与 prepared `?` 参数保序重写），辅助列不会泄漏到输出列；`QUALIFY` 后的 `ORDER BY` 支持输出列别名或未限定投影列名（不支持 `t.col` 限定名或未投影列）；`SELECT * ... QUALIFY ...` 暂不支持并返回错误 1235。其他窗口函数（如 `RANK()`/`LAG()`/`LEAD()`/`SUM() OVER`）、缺少 `ORDER BY` 的窗口、命名窗口和显式 frame 子句会明确返回不支持错误。
- 字符串字面量按常见 MySQL 反斜杠转义解码；
- 字符串比较与 `LIKE` 区分大小写（与 Doris 一致；MySQL 默认排序规则如 `utf8mb4_general_ci` 不区分大小写，二者不同）。`'a' LIKE 'A'`、`'abc' LIKE 'A%'` 与 `'A' LIKE 'a%'` 均为假，`'abc' LIKE 'a%'` 为真，`NOT LIKE` 同样区分大小写；字符串等值比较本就区分大小写。非 ASCII 字符没有大小写折叠：`'Ä' LIKE 'ä'` 为假，中文等模式的匹配行为不受影响（如 `'中文' LIKE '中%'` 为真）。该行为由 DorisSession 连接上的 SQLite `PRAGMA case_sensitive_like = ON` 实现，只作用于 DorisCompat 会话的连接，不改变 SQLite 或其它中间件的默认行为。
- 跨类型比较谓词的隐式转换与真实 Doris 4.1.5 对齐（改写后仍以绑定参数执行，`?` 数量与次序不变；以下均实测验证）：
  - **文本列（VARCHAR/CHAR/STRING/TEXT）× 数值**：按 Doris 的 `CAST(vc AS decimalv3(38,6))` 语义（EXPLAIN 实测）：字符串整串严格解析（只接受 ASCII 数字；允许前后空白、正负号、小数、指数；十六进制/下划线/全角与其它非 ASCII 数字/符号后空白等失败为 NULL，失败行不参与任何比较，含 `<>`/`!=`），并 ROUND_HALF_UP 舍入到 6 位小数后精确比较：`'0.9999999994' = 1`、`'0.10000000001' = 0.1`、`'0.123456789' = 0.123457` 均命中，`vc = 9007199254740992` 不会命中存储 `'9007199254740993'` 的行（6 位小数下精确）。数值字面量整数部分超过 32 位时溢出：33 位整数字面量、`5e37`、`9.99e37` 等 |值| < 1e38 的字面量规划期恒假（`=` 与 `<>` 均无行，EXPLAIN 二分实测）；字面量 |值| ≥ 1e38（如 `1e38`、`-1e38`、`1.2e38`、`1e127`）时 Doris 转 double 语义（EXPLAIN：`CAST(vc AS double)`），兼容层同步。绑定参数按运行时类型：int/float 数值化、str 保持文本比较、bytes 按 UTF-8 解码为文本、None 为 NULL；float 参数 |值| ≥ 1e38 时转 double（协议级实测命中），超出 double 表示范围的 float 参数恒不命中。
  - **IN / NOT IN / BETWEEN**：IN 列表出现数值元素（数值字面量或 int/float 参数/数值列）时整列表数值化，不可转换/溢出的元素为 NULL 并使 `NOT IN` 无命中（实测 `IN (1, 1e32)` 计划为 `IN (1.000000, NULL)`）；列表含 |值| ≥ 1e38 的元素时整列表转 double（实测 `IN (1, 1e38)`/`IN ('1', 1e38)` 计划为 `CAST(vc AS double) IN (1, 1e38)` 并命中两行；`IN (1, 9.99e37)` 计划为 `decimalv3(38,6) IN (1.000000, NULL)`，溢出元素行不命中）；纯字符串列表保持文本比较。BETWEEN 展开为 `(col >= lo) AND (col <= hi)`，两侧按各自操作数对独立转换（实测 `vc BETWEEN 1 AND '2'` 与 `vc BETWEEN '1' AND 2` 结果不同）。
  - **DATE/DATETIME 列 × 字面量/参数/列**：双方都归一化为可比较的日期时间键（DATE 提升为当天零点；与 DOUBLE/LARGEINT 列比较时对方按 datetimev2 紧凑数字解释，EXPLAIN 实测）。整数只接受恰好 8 位（yyyymmdd）或 14 位（yyyymmddhhmmss）的紧凑形式，其余（`2024`、`202401`、`0`、负数、10/12 位）失败为 NULL；字符串接受 `-`/`/`/`.`/空格分隔符、单位数月日时分秒、`T` 分隔、可省略秒、两位年份（`24-01-02` → 2024）与小数秒（比较时截断，不四舍五入，因此 DATETIME(3) 的 `'.5'` 与 `'.500'` 相等、`'.4999'` 不等）；`'abc'`/`''`/`NULL` 失败为 NULL。带数字时区偏移（`+08:00`/`+08`/`+0800`）或零偏移时区词（`Z`/`UTC`/`GMT`，大小写不敏感，`Z` 可无空白前缀）的字符串，实测先按字面偏移换算到会话时区再与列值比较（默认 UTC 会话与 `SET time_zone='Asia/Shanghai'` 两组探针；DorisCompat 对应其固定偏移配置 `timezone_offset`，默认 `+08:00`，无夏令时，模型下可精确表达）：例如会话偏移 +08:00 时 `dtt = '2024-01-01 19:04:05+00:00'` 命中本地 `'2024-01-02 03:04:05'`。白名单以外的尾部词（如 `FOO`）解析失败为 NULL；|偏移| ≥ 24 小时（`+24:00`/`+2400`）或分钟非法（`+99:99`）的字符串实测解析失败为 NULL。
  - **BOOLEAN 列 × 字符串**：trim 后不区分大小写的词表 `1/0/t/f/true/false/yes/no/on/off` 映射为 1/0，其余（`'01'`、`'+1'`、`'1.0'`、`'2'`、`''`）失败为 NULL；与数值/数值列比较不变。
  - **FLOAT/DOUBLE 列**：与数值字面量/参数/整数/LARGEINT 列比较时双方转 DOUBLE（`dbl = 9007199254740993` 命中存储 `9007199254740992.0` 的行）；FLOAT 列与字符串比较时字符串按 32 位 FLOAT 解析（实测 `flt = '16777217'` 命中 16777216），DOUBLE 列与字符串比较时按 DOUBLE 解析。
  - **LARGEINT 列**：与整数字面量、int 参数、整数列比较无 cast，按精确 128 位整数比较（实测 `li <> bi` 对 2^127-1 行仍命中）；与字符串、decimal/float 字面量比较时双方 cast `decimalv3(38,6)`（实测 `li = '1.0000004'` 命中 li=1，2^127-1 行因 cast 溢出对 `li <> '1.5'` 不命中）；与 DOUBLE 列比较转 DOUBLE。
  - **明确报错（报错方向与 Doris 一致，错误码不同：Doris 1105，兼容层 1235）**：JSON/JSONB 列作为比较谓词（`=`/`<>`/`<`/`>`/`<=`/`>=`/BETWEEN）任一操作数、或 IN 谓词的字符串元素时报错；IPV4/IPV6 列与数值操作数（数值字面量、int/float 参数、数值列）比较或出现在 IN 数值列表时报错。`IS NULL` / `IS NOT NULL`、IPV4 与字符串比较、JSON IN 数值列表不受影响。
  - 以上改写覆盖 WHERE/JOIN ON/HAVING/CASE WHEN/窗口 PARTITION BY 与 ORDER BY/投影表达式，以及 UPDATE/DELETE 的 WHERE 与 SET 表达式（赋值号本身不是比较谓词，SET 内的比较如 `SET bi = CASE WHEN vc = 1 THEN 9 ELSE 0 END` 按数值转换语义改写，实测裸 CASE 与带括号 CASE 一致）、`INSERT ... SELECT`、CTAS 与 INSERT OVERWRITE 的查询部分；PREPARE 语句按每次 EXECUTE 的实际参数类型重新改写。投影列表中被改写的比较表达式（含嵌于 CASE WHEN/窗口/COALESCE 等表达式内部的情形）会追加带引号的别名（别名为改写前的投影项原文），使结果列标签与列类型推断保持与 HEAD 和真实 Doris 一致（`SELECT vc = 1` 的列名仍为 `vc = 1`）；WHERE/HAVING/ON 等位置的改写不追加别名。
  - **未处理的情形（仍是 SQLite 语义）**：操作数类型未知的比较不做改写——表达式/函数包裹的列（`UPPER(vc) = 'ABC'`、`vc + 0 = 1`）、`CAST(vc AS BIGINT)`、子查询与派生表输出（`vc IN (SELECT 1)`）、CTE 输出列、`memory_block` 关系；INSERT 时宽松日期字面量仍按原样存储，SELECT 输出的表示可能与 Doris 的规范格式不同（如存储/输出 `'2024-1-3'` 而非 `'2024-01-03'`）；DECIMAL 列与字符串/其它列的比较依赖精确的 DECIMAL 排序规则，不在改写范围内（与 Doris `decimalv3(38,6)` 舍入语义在超出 6 位小数时可能不同）；简单 CASE（`CASE vc WHEN 1 THEN ... END`）的 WHEN 值比较保留 SQLite 语义，不做数值转换——实测 Doris 会把 WHEN 值与列做类型转换（如 `UPDATE u SET bi = CASE vc WHEN 1 THEN 2 ELSE 3 END WHERE vc = 1` 中 `vc='01'` 的行在 Doris 得到 bi=2，兼容层得到 bi=3），如需按 Doris 语义请改写为搜索式 CASE（`CASE WHEN vc = 1 THEN ... END`，该形态已按数值转换改写）。
- 常用聚合：`COUNT`、`COUNT(DISTINCT ...)`、`SUM`、`AVG`、`MIN`、`MAX`。
- 字符与标量函数：SQLite 内建的 `LOWER`、`CAST(... AS CHAR)`、`COALESCE`、`NULLIF`、`HEX`、`TRIM`、`FLOOR` 和 `CASE` 可直接执行。Doris `LENGTH` 按 UTF-8 字节数计算（含嵌入的 NUL）；SQLite 原生字符串 `LENGTH` 按字符计数且在 NUL 处停止，因此兼容层覆盖了该函数。SQLite 的 `LOWER` 只转换 ASCII 字母，非 ASCII 大小写转换仍有差异。
- `LEFT(str, len)` / `RIGHT(str, len)` 对文本按 Unicode 码点截取，对 BLOB 按字节截取；NULL 传播，零或负长度返回空值。prepared 结果元数据按输入表达式声明为字符串或二进制类型。
- `MURMUR_HASH3_64(str, ...)` 使用纯 Python MurmurHash3 x64_64；首个种子为 0，后续输入使用前一次结果的无符号 64 位值作种子，最后按有符号 BIGINT 返回。任何输入为 NULL 时返回 NULL；prepared 结果声明为 BIGINT。官方回归向量包括 `MURMUR_HASH3_64('hello') = -3215607508166160593`、`MURMUR_HASH3_64('hello', 'world') = 3583109472027628045` 和 `MURMUR_HASH3_64('hello', 'world', '!') = 1887828212617890932`。算法与回归向量参考 [Apache Doris `murmur_hash3_64` 函数文档](https://github.com/apache/doris/blob/38baec0c8aab34cdf813cdebbc2d987d26d2d7aa/docs/en/docs/sql-manual/sql-functions/hash-functions/murmur_hash3_64.md) 和 [Apache Doris 实现 PR #14636](https://github.com/apache/doris/pull/14636)；说明文字已转述，Python 实现独立编写。
- 日期时间：`NOW()`、`CURRENT_TIMESTAMP` / `CURRENT_TIMESTAMP()`、`UNIX_TIMESTAMP([datetime])`、`YEAR(datetime)`、`FROM_UNIXTIME(seconds[, format])`、`TIMESTAMPDIFF(unit, start, end)`、`TIMESTAMPADD(unit, amount, datetime)`、Doris 参数顺序 `DATE_TRUNC(datetime, unit)`。`UNIX_TIMESTAMP()` 无参时返回与 `NOW()` 一致的整秒 Unix 时间戳（单语句稳定），单参时按配置偏移将无时区输入解释为墙上时间，多余参数、无效值或 `NULL` 返回 `NULL`；`YEAR()` 返回 `INT`（无效或 `NULL` 返回 `NULL`）。单位仅支持 SECOND、MINUTE、HOUR、DAY、WEEK、MONTH、QUARTER；月份加法在目标月末截断，周从周一开始。`FROM_UNIXTIME` 的 format 使用 MySQL 子集 `%Y %y %m %c %d %e %H %k %h %I %l %i %s %S %f %p %T %r %%`，不支持的格式指令返回 `NULL`。无效/超出 Python datetime 范围的输入和 NULL 参数返回 `NULL`。
- 比较函数：`GREATEST(arg, ...)` 在任意参数为 `NULL` 或无参数时返回 `NULL`，支持数值/字符串/混合类型安全比较并保留原始值类型；遇到无法直接比较的混合类型时，若全部参数均可解析为有限数值则按数值比较，否则退回 UTF-8 字符串比较（并列最大值保留首个匹配输入的值与类型）。`DECIMAL(p, s)` 参数会按 `DECIMAL(max(p-s)+max(s), max(s))` 扩宽推断类型（超过 38 位或形状不兼容时回退为未知类型）。
- `NOW()` 与 current timestamp 在每条 SQL 执行开始时取一次时间，同一语句所有调用相同，精度为整秒；Unix 时间和 `TIMESTAMPADD` 按配置偏移产生 Doris 风格无时区后缀的墙上时间字符串，保留非零微秒。`DATE_TRUNC(..., SECOND)` 会去掉小数秒。`TIMESTAMPDIFF` 对 SECOND 到 WEEK 按完整经过单位向零截断，MONTH/QUARTER 按完整日历月计算。
- 支持常见整数、浮点、DECIMAL（最大精度 38）、布尔、字符、日期/时间类型；不支持的类型会明确报错。
- `LARGEINT`、`JSONB`、`IPV4`、`IPV6`、`VARIANT`、`TIMEV2` 和 `DECIMAL32/64/128/256` 保留声明类型、精度/小数位和 NULL 属性，catalog 元数据在重启和支持的 ALTER 后保留。它们都使用 SQLite `TEXT` 存储；DECIMAL 另使用 `DORIS_DECIMAL` 数值比较排序规则，数值型 INSERT 字面量先以原始十进制文本保存。LARGEINT 使用本地检查函数验证每次写入的值落在有符号 128 位范围内，并以数值排序规则比较/排序；涉及 LARGEINT 或 DECIMAL 列的算术表达式明确报不支持，避免静默转为 SQLite 浮点数。
- `DECIMAL32`、`DECIMAL64`、`DECIMAL128`、`DECIMAL256` 声明精度上限分别为 9、18、38、76，声明 scale 不能大于 precision；`TIMEV2` 声明小数秒精度范围为 0–6。SQLite 不强制这些 DECIMAL 的每个值符合声明精度/scale，也不模拟宽度溢出或自动舍入；`SUM`/`AVG` 使用本地高精度十进制聚合，但其他 Doris DECIMAL 运算仍有限制。
- `JSONB`、`VARIANT`、`IPV4`、`IPV6` 和 `TIMEV2` 仅以文本保存，不提供 JSONB 二进制格式、VARIANT 动态类型、IP 地址族/格式校验或规范化、TIMEV2 值范围/格式校验和专用运算。JSONB/VARIANT 不自动校验或规范化 JSON。上述类型名用于元数据兼容，不表示 SQLite 原生实现其 Doris 语义。
- `HLL` 和 `QUANTILE_STATE` 仍明确拒绝。`BITMAP` 使用本地 SQLite BLOB：`SABM1` 魔数/版本、4 字节大端条目数、按升序去重的 64 位大端非负 ID。该确定性序列化**不是** Doris 的二进制 BITMAP 格式，不能与 Doris 文件、网络值或外部工具交换。`BITMAP_AGG(id)` 忽略 NULL 并对无输入返回 NULL；`BITMAP_CONTAINS(bitmap, id)` 在任一参数为 NULL 时返回 NULL，并接受严格的 ASCII 非负整数字符串（兼容 USL `VARCHAR` 数字 ID 与 `memory_block` 的 `BIGINT` 位图连接），仍拒绝小数、负数、空白、非数字与非 ASCII 数字。ID 限制为 0 到 `2^63-1`，损坏/非规范编码、超出 8 MiB 序列化上限或超过 `100,000` 项本地条目上限（`parse_bitmap` 与 `BITMAP_AGG` 共同使用）均返回稳定 Doris 错误（错误码 `1105`），不会静默匹配。
- ARRAY、MAP、STRUCT 和 JSON 以 JSON 文本保存。基础操作包括数组下标（ARRAY 从 1 开始，JSON 路径下标从 0 开始）、`ARRAY_CONTAINS`、`ARRAY_LENGTH`、`SIZE`、Map 下标、一级 Struct 字段访问、`JSON_EXTRACT`、`GET_JSON_INT`、`GET_JSON_STRING`。
- 支持 `SHOW DATABASES [LIKE pattern]`、`SHOW TABLES [FROM|IN database] [LIKE pattern]`、`SHOW FULL TABLES [FROM|IN database] [LIKE pattern]`、`SHOW TABLE STATUS [FROM|IN database] [LIKE pattern]`、`SHOW [FULL] COLUMNS|FIELDS`、`DESC`、`SHOW CREATE TABLE` 和 `SHOW INDEX/INDEXES/KEYS FROM [database.]table`。SHOW LIKE 模式使用 `%` 匹配任意长度、`_` 匹配单字符，反斜杠转义下一个字符；例如 `SHOW TABLES LIKE 'event\\_%'` 匹配名称以 `event_` 开头的表。SHOW … LIKE 匹配区分大小写（与 Doris 一致）：`SHOW DATABASES LIKE 'ANAL%'` 不会命中小写的 `analytics`，模式须与库名/表名/目录名的实际大小写一致。模式作为字面量解析并安全匹配，不会拼入 SQL。FULL TABLES 用 `BASE TABLE` / `SYSTEM VIEW` 区分逻辑表与系统视图；TABLE STATUS 提供常见 MySQL 字段，未统计的行数/大小/时间等返回 NULL，Engine 仅报告本地 `OLAP` / `SYSTEM` 标签。
- 本地 metadata 子集还提供 `information_schema.schemata`、`statistics`、`table_constraints`、`key_column_usage`、`views` 和 `routines`。`views` 是空的合成系统视图，因为 CREATE VIEW 未实现；`routines` 每次刷新仅列出当前 DorisSession 实际注册的 SQL 函数名，不伪造函数定义、签名或确定性信息。`TABLE_ROWS` 固定为 `NULL`，不统计数据行；`TABLE_COMMENT` 从 catalog 保存的 CREATE TABLE 注释读取，无注释时为 `NULL`，`TABLE_OWNER` 始终为 `NULL`。information_schema 系统视图的 `TABLE_COMMENT` 为空字符串、`TABLE_OWNER` 为 `NULL`。SCHEMATA 提供 `def` catalog、逻辑 schema 名和 UTF-8 默认字符集/排序规则；statistics 使用常见 MySQL 字段子集并报告 Doris `UNIQUE KEY` 为 `PRIMARY`、命名本地 UNIQUE 约束及可表示的显式 SQLite 列索引。只有完整列索引会显示；部分索引和表达式索引省略。information_schema 的字符串列（`TABLE_SCHEMA`、`TABLE_NAME`、`COLUMN_NAME`、`SCHEMA_NAME` 等）按 Doris 做二进制比较，`=`、`IN`、`LIKE`、`ORDER BY`、`DISTINCT` 均区分大小写：`TABLE_SCHEMA = 'ANALYTICS'` 不会命中实际名为 `analytics` 的库（与 Doris 一致，与 MySQL 默认排序规则不同）。Doris `DUPLICATE KEY` 不作为唯一索引/约束报告，内部 SQLite autoindex 与私有 catalog 表不公开。此映射仅描述本地兼容层，不声明 Doris 分布式索引、基数或存储行为。
- information_schema 快照每次查询前从逻辑 catalog 重建，包含 `information_schema` 本身的八个兼容视图，不包含私有 SQLite 元数据表。实测 Doris 4.1.5 中这些系统视图行以小写名出现：`information_schema.tables` 里 `TABLE_SCHEMA = 'information_schema'` 各行的 `TABLE_NAME` 为 `tables`、`columns` 等小写值（`SHOW TABLES FROM information_schema`、`SHOW FULL TABLES FROM information_schema` 与 `SHOW CREATE TABLE information_schema.tables` 的表名列同样输出小写），大写 `'TABLES'` 不命中；而 `information_schema.columns` 系统行的 `COLUMN_NAME` 保持大写（`TABLE_SCHEMA` 命中、`table_schema` 不命中），`DESC` 的 Field 列亦为大写。视图/表的标识符解析不区分大小写：`FROM INFORMATION_SCHEMA.TABLES`、`Information_Schema.Tables`、`USE INFORMATION_SCHEMA` 均可用。`information_schema.columns` 额外提供 `CHARACTER_MAXIMUM_LENGTH`、`NUMERIC_PRECISION`、`NUMERIC_SCALE`（从声明类型解析，未声明时为 `NULL`）。快照总计最多 100,000 行 / 64 MiB，超过上限返回明确错误；SELECT 与 SHOW 结果仍分别遵守协议行数和字节预算。SHOW INDEX 的列为 `Table, Non_unique, Key_name, Seq_in_index, Column_name, Collation, Cardinality, Sub_part, Packed, Null, Index_type, Comment, Index_comment, Visible, Expression`；未统计的基数、表达式等字段返回 `NULL`，方向、可见性及 BTREE 仅按可观察到的本地 SQLite 元数据填写。

服务端预处理语句支持 `COM_STMT_PREPARE/EXECUTE/RESET/CLOSE` 和 `COM_STMT_SEND_LONG_DATA` 的 SELECT/INSERT/UPDATE/DELETE 以及无参数 `DESC`/`DESCRIBE` 子集，参数经 MySQL 二进制协议解码后仍以绑定参数传给 SQLite；结果集使用二进制行。`LEFT`/`RIGHT` 的预处理列元数据为字符串，`MURMUR_HASH3_64` 为有符号 BIGINT。DELETE 仅支持带 WHERE 的单表目标，不支持 RETURNING、多表删除和分区删除。游标、批量迭代执行和多结果集不支持。每条 SQL 最多 4,096 个词法单元，圆括号最多嵌套 32 层；DECIMAL 聚合右侧比较的字符扫描每条语句最多 4 Mi 字符；超限会明确报错，以限制解析耗时和内存。未实现语法不会静默假装成功。协议握手/认证包最多 64 KiB，响应需在 5 秒内收完；命令空闲 8 小时后关闭；命令包从首字节开始需在 10 秒内收完。协议 SQL 单条最多 1 MiB，控制台 SQL 单条最多 16 KiB；协议查询单次最多 100,000 行、响应 16 MiB、单值 8 MiB，并有 30 秒执行限制；SHOW/DESC 结果也遵守行数和字节上限。控制台查询只允许只读语句，SQL 结果和序列化后的 JSON 响应各不超过 4 MiB，最多返回 500 行，并有 5 秒执行限制；概览页最多列出 500 个数据库和 500 张表。有界 `SELECT` 查询（含普通投影、筛选、连接、分组、排序、CTE、集合查询、窗口函数、计算表达式或重复投影列）最多返回 256 列；行数、响应字节、8 MiB 单值、协议 30 秒及控制台 5 秒执行限制仍继续生效。由于 SQLite 的 8 MiB 限制按单值而非单行计算，单条含大量大值计算列的宽行在被 `_fetch_rows` 截断前仍可能先分配较高内存；超出响应预算的行会截断而不保留。information_schema 的本地快照最多 100,000 行 / 64 MiB.

## 4. 明确不支持

- Aggregate Key、HLL、QUANTILE_STATE，以及与 Apache Doris 二进制格式兼容的原生 BITMAP 存储；Unique Key 不支持 partial updates、sequence columns、delete signs 或完整 Merge-on-Write 行为。
- AUTO_INCREMENT 不支持多列、非整数/复合类型、列 DEFAULT、建表后 ADD/DROP AUTO_INCREMENT 列，或直接修改 AUTO_INCREMENT 列；其他列重建时保留其序列元数据。`MODIFY COLUMN` 拒绝键列和命名 UNIQUE 约束列、缩窄/跨 SQLite 存储类型的变更及无法证明等价的类型转换；不支持通过 MODIFY 删除列或移除 DEFAULT。单机 `REPLACE WITH TABLE ... PROPERTIES('swap'='True'|'False')` 已支持原子表替换与交换，但不模拟分布式 FE/BE schema-change 作业或跨进程崩溃恢复。自动分配值单调递增；显式重复 ID 仍遵循表的键模型，DUPLICATE KEY 允许重复，UNIQUE KEY 按声明的键约束处理。AUTO_INCREMENT INSERT 不允许显式指定 SQLite 隐藏 `rowid` / `_rowid_` / `oid` 列名；若表声明了全部三个名称，则无法分配并会返回 Doris 错误。序列使用 SQLite 有符号 64 位范围，不模拟较窄 Doris 整数类型的溢出边界；零值始终表示生成 ID，不支持 `NO_AUTO_VALUE_ON_ZERO`。
- Stream Load、分区管理、分桶/副本实际分布、Doris Bitmap/倒排/Bloom 索引与 Rollup；ADD CONSTRAINT 的唯一索引仅为 SQLite 本地行为。
- `DELETE` 仅支持单表 `DELETE FROM [database.]table [alias] WHERE ...`；拒绝谓词子查询、多表 / USING / JOIN、分区和 `RETURNING` 形式。SELECT 支持上述 CTE（含受超时保护的有界 `WITH RECURSIVE`）、受限窗口函数（`ROW_NUMBER`/`DENSE_RANK`/`FIRST_VALUE`）、SQLite 等价嵌套查询和有限集合查询；不兼容的集合操作、`GROUPING SETS`、其他窗口函数与 frame 子句、游标与多结果集、压缩、完整系统变量与完整 catalog 不支持。TLS 仅提供可选的 stdlib TLSv1.2+ 升级（`tls_cert` / `tls_key`）。不设独立的递归深度硬上限；无限递归依赖执行超时（错误码 `3024`）中断（SQLite 中断会回滚当前整个事务），且超时前在 `CTAS` / `INSERT OVERWRITE` 物化期间可能短暂消耗内存。
- 事务是单个 SQLite 文件内的本地事务，不模拟 Doris FE/BE 的分布式事务、两阶段提交或副本协调。
- 不内置 USL `storage-api` 服务本身；`memory_block` 仅提供受 `Auth-Token` 保护、绑定 `127.0.0.1` 的本地无 TLS HTTP 子集，不支持通用 BE HTTP API、TTL 或任意 TVF。
- DECIMAL 聚合比较只支持数值/字符串字面量；`50 + 1` 等运算式及函数包裹的聚合会明确报错。HAVING / ORDER BY 中暂不支持比较 `COALESCE` 等标量函数包裹的聚合别名。
- 跨类型比较的隐式转换只作用于操作数类型可静态确定的裸列/字面量/绑定参数；表达式与子查询操作数（`CAST(vc AS BIGINT)`、`vc + 0`、`vc IN (SELECT 1)`）保留 SQLite 语义，与 Doris 的严格转换不同。INSERT 的宽松日期字面量按原样存储，输出表示可能与 Doris 规范格式不同。JSON 列 IN 数值列表、IPV4 与字符串比较按 Doris 行为放行，但 JSON 列的比较/BETWEEN 与 IPV4 的数值比较会同样报错（Doris 错误码 1105，兼容层为 1235）。
- `LIKE` 在 COM_QUERY 中仅支持字符串字面量模式；prepared SELECT 可使用 `LIKE ?` 和 `LIKE LOWER(?)`，绑定值始终作为参数传给 SQLite。prepared 绑定模式可用显式单字符 `ESCAPE '\\'` 转义 `%` / `_`；带反斜杠转义的 LIKE 字面量不支持。动态拼接模式（例如 `LIKE column || '%'` 或 `LIKE ? || '%'`）仍会明确报错。`LIKE` / `NOT LIKE` 与 `SHOW … LIKE`、`information_schema` 字符串列查询均区分大小写（与 Doris 一致，与 MySQL 默认排序规则不同）：`'abc' LIKE 'A%'`、`SHOW DATABASES LIKE 'ANAL%'`（实际库名为小写）和 `TABLE_SCHEMA = 'ANALYTICS'` 都返回空/不命中。
- Doris FE/BE 集群能力、分布式查询、高可用、生产级吞吐。

项目定位是本地开发、测试和演示替身。以万级行数据为目标，性能脚本只报告环境和结果，不设硬性延迟门槛。

## 5. 测试与控制台

协议、目录隔离、SQL、类型、元数据与错误路径测试位于 `tests/doris/`；PyMySQL 子进程 E2E 位于 `tests/e2e/test_doris.py`。如果本机安装了 `mysql` 命令行客户端，另有可选客户端测试。`tests/console/test_doris.py` 覆盖表预览、只读查询和示例清理保护。

控制台 Doris 页面提供逻辑数据库选择、表结构和数据预览、只读 SQL 试跑以及示例数据。真实 Doris 对照环境和 10k 行基准为可选任务，不属于默认测试启动依赖。
