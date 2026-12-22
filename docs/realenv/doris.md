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
