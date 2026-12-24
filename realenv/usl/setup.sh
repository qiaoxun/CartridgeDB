#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

mkdir -p data

if [ ! -f .env ]; then
  POSTGRES_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
  ETL_DB_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
  OOTB_DB_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
  DORIS_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
  DATA_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
  INTERNAL_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
  DATASOURCE_ENCRYPTION_KEY="$(python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
  BETTER_AUTH_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  DOWNLOAD_TICKET_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
  cat > .env <<EOF
USL_ROOT=/Users/joeyqiao/bot/projects/universal-semantic-layer
POSTGRES_PASSWORD=${POSTGRES_PASSWORD}
ETL_DB_PASSWORD=${ETL_DB_PASSWORD}
OOTB_DB_PASSWORD=${OOTB_DB_PASSWORD}
DORIS_PASSWORD=${DORIS_PASSWORD}
DATA_TOKEN=${DATA_TOKEN}
INTERNAL_SECRET=${INTERNAL_SECRET}
DATASOURCE_ENCRYPTION_KEY=${DATASOURCE_ENCRYPTION_KEY}
BETTER_AUTH_SECRET=${BETTER_AUTH_SECRET}
DOWNLOAD_TICKET_SECRET=${DOWNLOAD_TICKET_SECRET}
EOF
  chmod 600 .env
  echo "Generated local dev .env"
else
  grep -q '^INTERNAL_SECRET=' .env || echo "INTERNAL_SECRET=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')" >> .env
  grep -q '^DATASOURCE_ENCRYPTION_KEY=' .env || echo "DATASOURCE_ENCRYPTION_KEY=$(python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')" >> .env
  grep -q '^BETTER_AUTH_SECRET=' .env || echo "BETTER_AUTH_SECRET=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> .env
  grep -q '^DOWNLOAD_TICKET_SECRET=' .env || echo "DOWNLOAD_TICKET_SECRET=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')" >> .env
fi

if [ ! -f pat_signing_key.pem ]; then
  openssl genrsa -out pat_signing_key.pem 2048 >/dev/null 2>&1
  chmod 644 pat_signing_key.pem
  echo "Generated throwaway dev pat_signing_key.pem"
fi

python3 - <<'PY'
import json
from pathlib import Path

env = {}
for line in Path(".env").read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    k, v = line.split("=", 1)
    env[k.strip()] = v.strip()

config = {
    "version": 1,
    "server": {"bind": "0.0.0.0", "log": "", "verbose": False},
    "ui": {"enabled": False, "port": 8080},
    "activeProject": "usl",
    "projects": [
        {
            "id": "usl",
            "name": "USL Local Dev",
            "data": "/data",
            "services": {
                "pgwire": {
                    "enabled": True,
                    "port": 5432,
                    "database": "bi_semantic_dw",
                    "max_message_size": 128 * 1024 * 1024,
                    "databases": [
                        "postgres",
                        "bi_semantic_dw",
                        "usl-web",
                        "etl_metadata",
                        "etl_data",
                        "ootb_catalog",
                        "dw",
                    ],
                    "users": {
                        "postgres": {
                            "password": env["POSTGRES_PASSWORD"],
                            "databases": [
                                "postgres",
                                "bi_semantic_dw",
                                "usl-web",
                                "etl_metadata",
                                "etl_data",
                                "ootb_catalog",
                                "dw",
                            ],
                        },
                        "etl": {
                            "password": env["ETL_DB_PASSWORD"],
                            "databases": ["postgres", "etl_metadata"],
                        },
                        "ootb": {
                            "password": env["OOTB_DB_PASSWORD"],
                            "databases": ["ootb_catalog"],
                        },
                    },
                },
                "doris": {
                    "enabled": True,
                    "port": 9030,
                    "auth": f"root:{env['DORIS_PASSWORD']}",
                    "timezone_offset": "+00:00",
                },
            },
        }
    ],
}

Path("config.jsonc").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
print("Generated config.jsonc")
PY
