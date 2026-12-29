# CartridgeDB

**English** | [简体中文](README.zh-CN.md)

[![Version](https://img.shields.io/badge/version-1.1.0-blue)](server/version.py)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12%2B%20stdlib-yellow)](main.py)
[![Dependencies](https://img.shields.io/badge/server%20deps-zero-brightgreen)](main.py)

**One Python process and a handful of SQLite files — replacing an entire local stack of 13 middleware services.**

CartridgeDB listens on **real wire protocols** (handshakes, framing, error codes — not function-level mocks) and persists each service in its own SQLite WAL file. Keep using your official drivers with zero code changes, toggle services from the built-in offline Web console (`zh-CN` / `en`), and isolate multiple projects with separate ports and data directories.

![CartridgeDB Web Console](docs/server.png)

## Install & Run

### 1. Desktop Release (no Python required)

Download the build for your platform from [Releases](https://github.com/qiaoxun/CartridgeDB/releases):

- **Windows**: `CartridgeDB-vX.Y.Z.exe`
- **macOS**: `CartridgeDB-vX.Y.Z-arm64.dmg` (Apple Silicon) or `CartridgeDB-vX.Y.Z-x86_64.dmg` (Intel)

Launching opens a native window + system tray icon (`serve --window`). Closing the window hides it while services keep running; use **Tray → Quit** to stop everything cleanly. First run creates `config.jsonc`, `data/`, and `logs/` next to the `.exe` on Windows, or in `~/Library/Application Support/CartridgeDB/` on macOS.

> **macOS note:** Release builds are currently unsigned. On first launch, right-click → **Open**, or run `xattr -cr /Applications/CartridgeDB.app`. See [docs/desktop.md](docs/desktop.md).

### 2. From Source

The core server requires **only the Python standard library + SQLite** — no `pip install` needed.

```bash
python main.py serve
```

By default, `serve` starts **only the Web console** (`http://127.0.0.1:8080/`) plus any service with `"enabled": true` in `config.jsonc`. Start or stop other services on demand from **Settings → Services & Ports**.

| Flag / Env | Description |
| --- | --- |
| `--config FILE` | Path to JSONC config (default: `config.jsonc`, auto-created if missing) |
| `--ui PORT` | Temporarily override the Web console port |
| `--force` | Kill the process occupying the console port before starting (console only) |
| `--window` | Open native desktop window + tray (requires `pip install -r requirements-desktop.txt`) |
| `--no-window` | Disable window mode (default for source runs; useful for CI / headless setups) |
| `--version` / `-V` | Print version and exit |
| `SQLITEANY_NO_BROWSER=1` | Do not auto-open the system browser on startup |
| `SQLITEANY_NO_WINDOW=1` | Override the frozen build's default window mode |

### 3. Docker

```bash
docker build -t cartridgedb .
docker run --rm -p 8090:8090 -p 5432:5432 -p 9030:9030 \
  -v "$(pwd)/config:/config" -v "$(pwd)/data:/data" \
  cartridgedb
```

`Dockerfile` exposes `5432`, `9030`, and `8090` and starts `python main.py serve --config /config/config.jsonc`. Make sure your mounted `config.jsonc` sets `"bind": "0.0.0.0"` and matches the ports you publish.

## Supported Services

Status follows [docs/completeness.md](docs/completeness.md) (`full` = common client-observable behavior covered; `partial` = core paths work with documented gaps).

| Service | Default Port | Status | Tested Clients | Docs |
| --- | ---: | :---: | --- | --- |
| Redis | `6379` | `full` | `redis-py` | [docs/redis.md](docs/redis.md) |
| MongoDB | `27017` | `full` | `pymongo` | [docs/mongo.md](docs/mongo.md) |
| Elasticsearch | `9200` | `full` | `elasticsearch-py`, `curl` | [docs/es.md](docs/es.md) |
| Neo4j | `7687` | `full` | `neo4j` driver | [docs/neo4j.md](docs/neo4j.md) |
| PostgreSQL (pgwire) | `5432` | `full` | `psycopg`, Prisma 7, SQLAlchemy, Alembic | [docs/pgwire.md](docs/pgwire.md) |
| MySQL 5.7 | `3307` | `partial` | `pymysql`, JDBC, `mysql` CLI | [docs/mysql.md](docs/mysql.md) |
| MySQL 8.0 | `3306` | `partial` | `pymysql`, JDBC, `mysql` CLI | [docs/mysql.md](docs/mysql.md) |
| Apache Doris (DorisCompat v1) | `9030` | `partial` | `pymysql`, `dbt-doris` | [docs/doris.md](docs/doris.md) |
| Qdrant (vector) | `6333` | `full` | `qdrant-client`, `curl` | [docs/vector.md](docs/vector.md) |
| S3 / MinIO | `9000` | `full` | `boto3`, `curl` (presigned) | [docs/s3.md](docs/s3.md) |
| Kafka | `9092` | `full` | `kafka-python` | [docs/kafka.md](docs/kafka.md) |
| MQTT | `1883` | `full` | `paho-mqtt`, raw socket | [docs/mqtt.md](docs/mqtt.md) |
| Nacos | `8848` | `partial` | `curl` / Python HTTP (v1 only; no gRPC) | [docs/nacos.md](docs/nacos.md) |
| Web Console | `8080` | `full` | Browser (`zh-CN` / `en`, offline) | [ui/README.md](ui/README.md) |

## Quick Start

Start the services you need in the Web console (or set `"enabled": true` in `config.jsonc`), then connect with standard drivers:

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

# PostgreSQL (default: trust auth, database "postgres"; opt-in multi-DB & users supported)
with psycopg.connect("postgresql://postgres@127.0.0.1:5432/postgres") as conn:
    print(conn.execute("SELECT 1").fetchone())

# Apache Doris (default loopback: no auth)
with pymysql.connect(host="127.0.0.1", port=9030, user="root") as conn:
    with conn.cursor() as cur:
        cur.execute("SELECT 1")
        print(cur.fetchone())
```

Client libraries are only needed in your app or tests — CartridgeDB's server itself stays zero-dependency. Each console page also includes **Load Demo / Clear Demo** buttons so you can explore with sample data immediately.

## Architecture & Highlights

```text
                      ┌─────────────────────────────────────────────────┐
  Browser ──────────▶ │ Supervisor Process (python main.py serve)       │
                      │  ├─ Web Console & Management API       :8080    │
  Official Clients ─▶ │  ├─ Protocol Servers (:6379, :27017, :5432 ...) │
                      │  └─ Lifecycle, Config & Multi-Project Isolation │
                      └────────────────────────┬────────────────────────┘
                                               │ one WAL SQLite DB per service
                                               ▼
                      data/<project>/redis.db  mongo.db  pgwire.db  ...
```

- **Real protocols, not mocks**: Wire framing, handshakes, and error codes match official clients so switching back to real infrastructure requires no application changes.
- **Zero-dependency core**: Pure Python standard library + SQLite (`pywebview` / `pystray` / `Pillow` are optional desktop-only dependencies in `requirements-desktop.txt`).
- **One `.db` per service, WAL mode**: Back up or migrate a project by stopping services and copying its data directory.
- **Multi-project isolation**: Run multiple projects in one process, each with its own ports and data directory. Stopped services return `503 ServiceNotRunning` from console data APIs instead of bypassing the lifecycle.
- **Offline bilingual console**: Built-in no-build ES-module SPA with live `zh-CN` / `en` switching, embedded icons, live metrics, and dedicated explorers (including multi-DB/user management for pgwire and upgraded MySQL/Doris consoles).

## Boundaries & What It Is Not

CartridgeDB is designed for **local development, CI integration tests, demos, teaching, offline environments, and small single-node internal tools** — not core production.

- **Single process, single writer**: Writes are serialized; pub/sub and cursor state live in memory and reset on restart. No clustering, replication, or HA.
- **Practical command subsets**: Unsupported commands return explicit error codes instead of silently pretending to succeed. See section 5 of each service doc.
- **Scale envelope**: Built for small-to-medium datasets and modest QPS; deep pagination and complex scans are slower than native engines. See [docs/e2e-report.md](docs/e2e-report.md).
- **No TLS by default & no console login**: Binds to `127.0.0.1` by default — **do not expose it directly to the public internet**. (Doris supports opt-in TLSv1.2+.)
- **Backup semantics**: No RDB/AOF/oplog; back up by copying SQLite files after stopping services.

## Testing & Contributing

```bash
python -m unittest discover -s tests -t .        # Full unit & protocol suite
python -m unittest discover -s tests/e2e -t .    # Black-box E2E with real clients
python -m unittest discover -s tests/redis -t .  # Single service
python run_tests.py                              # Tests + coverage
```

Real-environment parity suite (runs the same cases against real Docker containers and CartridgeDB):

```bash
docker compose -f realenv/docker-compose.yml up -d
python -m tests.realenv.run_compare --json realenv/compare.json
```

When contributing:

1. **Keep the server zero-dependency** — stdlib + SQLite only (client libraries belong in tests/examples; desktop-only deps in `requirements-desktop.txt`).
2. **Return explicit errors** for unimplemented commands or options — never fake success.
3. **Ship changes together**: code, `tests/<service>/`, `tests/e2e/`, `realenv/` parity where applicable, `ui/`, and `docs/` + `docs/completeness.json`.

## Documentation

| Doc | Contents |
| --- | --- |
| [docs/config.md](docs/config.md) | `config.jsonc`, multi-project setup, service options, migration |
| [docs/desktop.md](docs/desktop.md) | Desktop window + tray, CLI flags, Gatekeeper, platform data dirs |
| [docs/completeness.md](docs/completeness.md) | Feature completeness and boundaries (`completeness.json`) |
| [docs/e2e-report.md](docs/e2e-report.md) | E2E functional & performance benchmarks and sizing guidance |
| [docs/doris-benchmark.md](docs/doris-benchmark.md) | DorisCompat v1 reporting benchmark |
| [docs/realenv/SUMMARY.md](docs/realenv/SUMMARY.md) | Real-environment Docker parity summary ([method](docs/realenv/README.md)) |
| [docs/release.md](docs/release.md) | Packaging Windows `.exe` / macOS `.dmg`, versioning, smoke checks |
| [ui/README.md](ui/README.md) | Web console layout, API contract, i18n, offline icons |
| [notebooks/README.md](notebooks/README.md) | Hands-on Jupyter notebooks per service |

## License & Credits

Released under the [MIT License](LICENSE).

Derived from [topcss/SQLiteAnything](https://github.com/topcss/SQLiteAnything) (MIT), extended with PostgreSQL/Doris compatibility layers, Prisma 7 support, desktop packaging, a bilingual Web console, and expanded test/parity suites. Thanks to topcss for the original project.
