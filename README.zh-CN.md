# CartridgeDB

[English](README.md) | **简体中文**

[![Version](https://img.shields.io/badge/version-1.1.0-blue)](server/version.py)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12%2B%20stdlib-yellow)](main.py)
[![Dependencies](https://img.shields.io/badge/server%20deps-zero-brightgreen)](main.py)

**一个 Python 进程 + 几个 SQLite 文件，顶掉本地开发要装的 13 种中间件。**

CartridgeDB 监听**真实协议端口**（握手、帧格式、错误码都按真实实现来，不是函数级 mock），每种中间件的数据落在各自的 SQLite WAL 文件里。官方客户端一行代码都不用改，内置离线 Web 控制台（支持 `zh-CN` / `en`）按需启停，并支持多项目端口与数据目录隔离。

![CartridgeDB Web 控制台](docs/server.png)

## 安装与运行

### 1. 桌面版（免装 Python）

从 [Releases](https://github.com/qiaoxun/CartridgeDB/releases) 下载对应平台产物：

- **Windows**：`CartridgeDB-vX.Y.Z.exe`
- **macOS**：`CartridgeDB-vX.Y.Z-arm64.dmg`（Apple Silicon）或 `CartridgeDB-vX.Y.Z-x86_64.dmg`（Intel）

双击启动后为原生窗口 + 系统托盘（等价于 `serve --window`）。关闭窗口只是隐藏，服务照常运行；通过**托盘 → 退出**才会停止所有服务。首次启动会在 Windows 的 `.exe` 同目录、macOS 的 `~/Library/Application Support/CartridgeDB/` 下自动生成 `config.jsonc`、`data/` 与 `logs/`。

> **macOS 提示：** 当前发布包未做签名与公证，首次打开需右键 →「打开」，或执行 `xattr -cr /Applications/CartridgeDB.app`。详见 [docs/desktop.md](docs/desktop.md)。

### 2. 源码运行

服务端核心**只依赖 Python 标准库 + SQLite**，无需 `pip install`。

```bash
python main.py serve
```

`serve` 默认**只启动 Web 控制台**（`http://127.0.0.1:8080/`）以及 `config.jsonc` 中 `"enabled": true` 的自启动服务。其他中间件在控制台「设置 → 服务与端口」中按需启停。

| 参数 / 环境变量 | 说明 |
| --- | --- |
| `--config FILE` | 指定 JSONC 配置文件（默认 `config.jsonc`，缺失时自动生成） |
| `--ui PORT` | 临时覆盖 Web 控制台端口（不写回配置） |
| `--force` | 控制台端口被占时先结束占用进程（仅作用于控制台） |
| `--window` | 桌面窗口 + 托盘模式（需先 `pip install -r requirements-desktop.txt`） |
| `--no-window` | 禁用窗口模式（源码运行默认；适合 CI / 无桌面环境） |
| `--version` / `-V` | 打印版本号并退出 |
| `SQLITEANY_NO_BROWSER=1` | 启动时不自动打开系统浏览器 |
| `SQLITEANY_NO_WINDOW=1` | 覆盖打包产物的默认窗口模式 |

### 3. Docker

```bash
docker build -t cartridgedb .
docker run --rm -p 8090:8090 -p 5432:5432 -p 9030:9030 \
  -v "$(pwd)/config:/config" -v "$(pwd)/data:/data" \
  cartridgedb
```

`Dockerfile` 暴露 `5432`、`9030`、`8090` 并执行 `python main.py serve --config /config/config.jsonc`。请确保挂载的 `config.jsonc` 中 `"bind"` 设为 `"0.0.0.0"`，且服务端口与映射端口一致。

## 支持的中间件

状态口径见 [docs/completeness.md](docs/completeness.md)（`full` = 常用客户端可观察行为已覆盖；`partial` = 核心路径可用，存在已登记边界）。

| 中间件 | 默认端口 | 状态 | 实测客户端 | 文档 |
| --- | ---: | :---: | --- | --- |
| Redis | `6379` | `full` | `redis-py` | [docs/redis.md](docs/redis.md) |
| MongoDB | `27017` | `full` | `pymongo` | [docs/mongo.md](docs/mongo.md) |
| Elasticsearch | `9200` | `full` | `elasticsearch-py`、`curl` | [docs/es.md](docs/es.md) |
| Neo4j | `7687` | `full` | `neo4j` 驱动 | [docs/neo4j.md](docs/neo4j.md) |
| PostgreSQL（pgwire） | `5432` | `full` | `psycopg`、Prisma 7、SQLAlchemy、Alembic | [docs/pgwire.md](docs/pgwire.md) |
| MySQL 5.7 | `3307` | `partial` | `pymysql`、JDBC、`mysql` CLI | [docs/mysql.md](docs/mysql.md) |
| MySQL 8.0 | `3306` | `partial` | `pymysql`、JDBC、`mysql` CLI | [docs/mysql.md](docs/mysql.md) |
| Apache Doris（DorisCompat v1） | `9030` | `partial` | `pymysql`、`dbt-doris` | [docs/doris.md](docs/doris.md) |
| Qdrant（向量） | `6333` | `full` | `qdrant-client`、`curl` | [docs/vector.md](docs/vector.md) |
| S3 / MinIO | `9000` | `full` | `boto3`、`curl`（预签名） | [docs/s3.md](docs/s3.md) |
| Kafka | `9092` | `full` | `kafka-python` | [docs/kafka.md](docs/kafka.md) |
| MQTT | `1883` | `full` | `paho-mqtt`、原始 socket | [docs/mqtt.md](docs/mqtt.md) |
| Nacos | `8848` | `partial` | `curl` / Python HTTP（仅 v1，无 gRPC） | [docs/nacos.md](docs/nacos.md) |
| Web 控制台 | `8080` | `full` | 浏览器（`zh-CN` / `en`，离线可用） | [ui/README.md](ui/README.md) |

## 快速上手

先在控制台启动对应服务（或在 `config.jsonc` 中将 `"enabled"` 设为 `true`），再用官方驱动直连：

```python
import psycopg
import pymysql
import pymongo
import redis

# Redis
r = redis.Redis(host="127.0.0.1", port=6379)
r.set("user:1", "alice")

# MongoDB
mongo = pymongo.MongoClient("mongodb://127.0.0.1:27017")
mongo.demo.users.insert_one({"name": "alice"})

# PostgreSQL（默认 trust 认证、库名 postgres；支持按需开启多库与多用户）
with psycopg.connect("postgresql://postgres@127.0.0.1:5432/postgres") as conn:
    print(conn.execute("SELECT 1").fetchone())

# Apache Doris（本机 loopback 默认免密）
with pymysql.connect(host="127.0.0.1", port=9030, user="root") as conn:
    with conn.cursor() as cur:
        cur.execute("SELECT 1")
        print(cur.fetchone())
```

客户端库只需在你的应用或测试环境安装，CartridgeDB 服务端本身始终零依赖。每个控制台页面右上角都提供**载入示例 / 清空示例**按钮，空库也能直接体验。

## 架构与特性

```text
                      ┌─────────────────────────────────────────────────┐
  浏览器 ───────────▶ │ 主控进程 (python main.py serve)                  │
                      │  ├─ Web 控制台与管理 API                :8080    │
  官方客户端 ───────▶ │  ├─ 协议服务 (:6379, :27017, :5432 ...)          │
                      │  └─ 生命周期、配置与多项目隔离                     │
                      └────────────────────────┬────────────────────────┘
                                               │ 每个中间件一个 WAL SQLite 文件
                                               ▼
                      data/<project>/redis.db  mongo.db  pgwire.db  ...
```

- **真协议而非 mock**：按官方协议实现握手、帧格式与错误码，切回真实中间件时业务代码无需改动。
- **核心零依赖**：服务端仅用 Python 标准库 + SQLite（桌面模式的 `pywebview` / `pystray` / `Pillow` 仅在 `requirements-desktop.txt` 中按需安装）。
- **一服务一库，WAL 落盘**：停服后直接拷走项目数据目录即可完成备份与迁移。
- **多项目隔离**：单进程可同时运行多套互不干扰的端口与数据目录；服务停止后对应数据接口返回 `503 ServiceNotRunning`，不会绕过生命周期直接读写 `.db`。
- **离线双语控制台**：无构建步骤的原生 ES Module SPA，支持 `zh-CN` / `en` 即时切换、离线图标、实时性能监控及各中间件管理页（含 pgwire 多库/建库建表/用户管理与升级后的 MySQL / Doris 控制台）。

## 能力边界与适用范围

CartridgeDB 面向**本地开发、CI 集成测试、演示、教学、离线环境及轻量单机内部工具**，不替代核心生产组件。

- **单进程、单写者**：写操作串行化，发布订阅/游标等状态仅存内存、重启清空；无集群、副本与高可用。
- **常用子集**：未实现的命令明确返回错误码，不会静默假装成功。各中间件缺口见对应文档第 5 节。
- **规模上限**：适合中小规模数据与百级/千级 QPS；深分页与复杂查询明显慢于原生引擎。详见 [docs/e2e-report.md](docs/e2e-report.md)。
- **默认无 TLS、控制台无登录**：默认只监听 `127.0.0.1`，**请勿直接暴露到公网**（Doris 支持按需启用 TLSv1.2+）。
- **备份语义**：无 RDB/AOF/oplog；备份方式为停服后拷贝 SQLite 文件。

## 测试与参与贡献

```bash
python -m unittest discover -s tests -t .        # 全量单元与协议用例
python -m unittest discover -s tests/e2e -t .    # 真客户端黑盒 E2E
python -m unittest discover -s tests/redis -t .  # 单个中间件
python run_tests.py                              # 用例 + 覆盖率
```

真实环境对照测试（同一份用例对比真实 Docker 容器与 CartridgeDB）：

```bash
docker compose -f realenv/docker-compose.yml up -d
python -m tests.realenv.run_compare --json realenv/compare.json
```

参与贡献请遵循三条约定：

1. **保持服务端零依赖**：仅用标准库 + SQLite（客户端库用于示例/测试，桌面依赖放 `requirements-desktop.txt`）。
2. **未实现能力显式报错**：不要静默返回假成功。
3. **配套同步提交**：代码、`tests/<service>/`、`tests/e2e/`、相关 `realenv/` 对照、`ui/` 以及 `docs/` 与 `docs/completeness.json`。

## 文档索引

| 文档 | 内容 |
| --- | --- |
| [docs/config.md](docs/config.md) | `config.jsonc`、多项目、服务选项与配置迁移 |
| [docs/desktop.md](docs/desktop.md) | 桌面窗口与托盘、CLI 开关、Gatekeeper、平台数据目录 |
| [docs/completeness.md](docs/completeness.md) | 能力完整度与边界一览（机器可读 `completeness.json`） |
| [docs/e2e-report.md](docs/e2e-report.md) | E2E 功能与性能验收报告及选型建议 |
| [docs/doris-benchmark.md](docs/doris-benchmark.md) | DorisCompat v1 报告型性能基准 |
| [docs/realenv/SUMMARY.md](docs/realenv/SUMMARY.md) | 真实环境 Docker 对照总结（[方法说明](docs/realenv/README.md)） |
| [docs/release.md](docs/release.md) | Windows `.exe` / macOS `.dmg` 打包、版本与冒烟检查 |
| [ui/README.md](ui/README.md) | Web 控制台目录、API 约定、i18n 与离线图标 |
| [notebooks/README.md](notebooks/README.md) | 各中间件动手练习 Notebook |

## 许可与致谢

基于 [MIT License](LICENSE) 开源。

本项目衍生自 [topcss/SQLiteAnything](https://github.com/topcss/SQLiteAnything)（MIT），在其基础上扩展了 PostgreSQL / Doris 协议兼容层、Prisma 7 支持、桌面版打包、双语 Web 控制台及更完整的测试与对照体系。感谢原作者 topcss 的出色工作。
