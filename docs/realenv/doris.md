# Doris 真实环境对照（可选）

Doris 对照环境不属于默认 `realenv` 启动集合。它使用独立 FE/BE 容器，内存占用明显高于普通开发服务；如果容器无法通过健康检查，需要提高 Docker VM 可用内存。镜像固定为 Apache Doris `3.0.8`，与 [Doris 官方 Docker 快速部署说明](https://doris.apache.org/docs/3.x/gettingStarted/quick-start/)一致。

## 启动与停止

```bash
docker compose -f realenv/docker-compose.yml --profile doris up -d doris-fe doris-be
python realenv/health.py --only doris
```

真实查询端口映射到 `127.0.0.1:19030`，避免与模拟层默认 `9030` 冲突。停止 Doris 容器但保留 Docker 容器文件层：

```bash
docker compose -f realenv/docker-compose.yml --profile doris stop doris-fe doris-be
```

这套容器只用于临时对照，不用于保存重要数据。需要重建时再按 Docker 管理策略清理 Doris 容器。

## 运行对照

同一组 `tests/realenv/test_doris.py` 用 PyMySQL 分别连接模拟层和真实 Doris：

```bash
# 只比较 Doris，需先启动上面的真实容器
python -m tests.realenv.run_compare --only doris --json realenv/doris-compare.json

# 单独运行真实目标
SQLITEANY_E2E_TARGET=real python -m unittest tests.realenv.test_doris -v
```

用例只断言本项目 DorisCompat v1 明确支持的 Duplicate Key 建表、多行插入、重复键保留、`COUNT` 和分组查询。它不代表完整 Doris SQL 一致性；分区/分桶/副本配置只用于兼容建表语法，不验证实际分布效果。真实目标不可用时会按 `ParityCase` 规则跳过。

## USL 真实客户端端到端验收（2026-12）

除了可选的真实 Apache Doris 容器对照外，已用只读挂载的未修改 USL 客户端针对临时干净 `doris.db` 实例实测通过以下路径（详见 [`docs/plans/2026-12-22-usl-doris-compat-todo.md`](../plans/2026-12-22-usl-doris-compat-todo.md)）：

- **`DorisSync`**（`universal-semantic-layer-dw-api:latest`）：配合 `pgwire` 完成 schema 发现、建表、批量写入与幂等重跑（`synced=1, failed=0, rows=3`）。
- **`storage-api` (`ontology-api`)**（`universal-semantic-layer-storage-api:latest`，重复两次干净卷启动）：通过 `init.sql`、migrations `0001`–`0009`、JWKS/PAT、authz、schema 生命周期、CRUD，以及高级工作流（`search`、`load`、`aggregate`、`relationCounts`、`score` 含 `linkedFactors`、`features/flatten`、`cross-verify`；34/34 探针通过）。*注：未运行 Rust 崩溃状态机 `schema_recovery_test.rs`；`useGuidedScan: true` + `searchAround` 与 `BIGINT` ID 的 `linkedFactors` 匹配受未修改 USL 既有 bug 影响，已记录于 TODO 文档。*
- **`dbt-doris`**（`tests/usl/run_dbt_ontology_smoke.py`，重复两次干净卷验证）：`20/20` 模型（`0.80s`–`0.86s`）+ `--full-refresh` swap（`0.42s`）与持久化行数核对通过。*注：首次紧随 `storage-api` 退出后运行出现一次无摘要行提前退出，随后两次独立干净卷重跑均稳定通过。*
