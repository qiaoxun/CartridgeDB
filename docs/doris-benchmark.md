# DorisCompat v1 基准测试

此脚本通过 PyMySQL 和真实 MySQL 协议连接当前 Doris 服务，默认写入约 10k 行，再执行一次分组聚合。它只输出结果，不设硬性门槛，也不会碰默认数据库；脚本会在随机命名的 `bench_doris_<随机值>` 数据库中运行并在结束时清理。

```bash
python scripts/bench_doris.py --host 127.0.0.1 --port 9030 --rows 10000 --batch-size 500
```

如配置了鉴权，使用 `--user` / `--password` 指定客户端账号。PyMySQL 只需安装在运行基准脚本的客户端环境，不是服务端依赖。基准 JSON 会包含服务版本、系统/架构、Python、SQLite、PyMySQL 版本、行数、批大小、写入耗时、写入速率和聚合查询耗时。

## 参考运行

2026-12-14 在 macOS 26.6.2 / x86_64、Python 3.12.9、SQLite 3.45.3、PyMySQL 1.4.6 上，经 `python main.py serve` 子进程运行一次：10,000 行、每批 500 行，写入 **1.1802 秒**（约 **8,472.9 行/秒**），100 组聚合查询耗时 **0.0045 秒**。这是单机单次测量，不是性能承诺。

结果受 CPU、存储、Python、SQLite 和 Docker/虚拟机配置影响。建议在同一台机器、相同客户端参数下重跑并比较；本项目不把这些数值作为 CI 性能门槛。
