"""Run the supported unchanged USL dbt_ontology slice against SQLiteAnything."""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_USL_ROOT = Path("/Users/joeyqiao/bot/projects/universal-semantic-layer")
DEFAULT_IMAGE = "universal-semantic-layer-dw-api:latest"
DEFAULT_DATABASE = "ontology"
START_TIMEOUT = 30.0
DBT_TIMEOUT = 300

ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
SUMMARY_RE = re.compile(
    r"Done\.\s+PASS=(\d+)\s+WARN=(\d+)\s+ERROR=(\d+)\s+SKIP=(\d+)(?:\s+NO-OP=(\d+))?\s+TOTAL=(\d+)"
)

PRECREATED_DATABASES = (
    "ontology",
    "ontology_dw",
    "wf_a3c48d43_bronze",
    "wf_a3c48d43_silver",
    "wf_a3c48d43_gold",
)

SMOKE_MODELS = (
    "a3c48d43_dtc_customer",
    "a3c48d43_pos_customer",
    "a3c48d43_b2b_customer",
    "a3c48d43_dtc_orders",
    "a3c48d43_pos_tickets",
    "a3c48d43_b2b_contracts",
    "e80ce2d8_ontology_department",
    "a3c48d43_dtc_valid_sales",
    "a3c48d43_pos_valid_sales",
    "a3c48d43_b2b_valid_sales",
    "a3c48d43_bronze_dtc_orders",
    "a3c48d43_bronze_pos_tickets",
    "a3c48d43_bronze_b2b_contracts",
    "a3c48d43_silver_dtc_customer",
    "a3c48d43_silver_pos_customer",
    "a3c48d43_silver_b2b_customer",
    "a3c48d43_silver_dtc_sales",
    "a3c48d43_silver_pos_sales",
    "a3c48d43_silver_b2b_sales",
    "mg_a3c48d43_customer_matching",
)

REFRESH_MODEL = "mg_a3c48d43_customer_matching"

A3C48D43_SCHEMA = "a3c48d43-4426-4830-9d1e-c573859a0962"
E80CE2D8_SCHEMA = "e80ce2d8-558b-40dc-bfb6-42f394d62ef3"

EXPECTED_PERSISTED_COUNTS = (
    ("ontology_dw.a3c48d43_dtc_customer", 2),
    ("wf_a3c48d43_silver.silver_pos_sales", 1),
    ("ontology_dw.mg_a3c48d43_customer_matching", 6),
)

_SNAPSHOT_TABLES = (
    (
        A3C48D43_SCHEMA,
        "stg_dtc_users",
        "stg_dtc_users.jsonl",
        (
            {"name": "user_id", "type": "VARCHAR"},
            {"name": "name", "type": "VARCHAR"},
            {"name": "phone", "type": "VARCHAR"},
            {"name": "city", "type": "VARCHAR"},
        ),
        (
            {"user_id": "u1", "name": "Alice", "phone": "13800138000", "city": "Shanghai"},
            {"user_id": "u2", "name": "Bob", "phone": "13900139000", "city": "Beijing"},
        ),
    ),
    (
        A3C48D43_SCHEMA,
        "stg_pos_members",
        "stg_pos_members.jsonl",
        (
            {"name": "card_no", "type": "VARCHAR"},
            {"name": "name", "type": "VARCHAR"},
            {"name": "phone", "type": "VARCHAR"},
            {"name": "city", "type": "VARCHAR"},
        ),
        (
            {"card_no": "c1", "name": "Alice POS", "phone": "13800138000", "city": "Shanghai"},
        ),
    ),
    (
        A3C48D43_SCHEMA,
        "stg_b2b_companies",
        "stg_b2b_companies.jsonl",
        (
            {"name": "company_id", "type": "VARCHAR"},
            {"name": "company_name", "type": "VARCHAR"},
            {"name": "contact_phone", "type": "VARCHAR"},
            {"name": "city", "type": "VARCHAR"},
        ),
        (
            {"company_id": "b1", "company_name": "Acme", "contact_phone": "13800138000", "city": "Shanghai"},
        ),
    ),
    (
        A3C48D43_SCHEMA,
        "stg_dtc_orders",
        "stg_dtc_orders.jsonl",
        (
            {"name": "order_id", "type": "VARCHAR"},
            {"name": "user_id", "type": "VARCHAR"},
            {"name": "order_date", "type": "DATE"},
            {"name": "amount", "type": "DOUBLE"},
            {"name": "status", "type": "VARCHAR"},
            {"name": "pay_type", "type": "VARCHAR"},
        ),
        (
            {"order_id": "o1", "user_id": "u1", "order_date": "2026-01-10", "amount": 120.5, "status": "paid", "pay_type": "card"},
            {"order_id": "o2", "user_id": "u2", "order_date": "2026-01-11", "amount": 50.0, "status": "cancelled", "pay_type": "cash"},
        ),
    ),
    (
        A3C48D43_SCHEMA,
        "stg_pos_tickets",
        "stg_pos_tickets.jsonl",
        (
            {"name": "ticket_no", "type": "VARCHAR"},
            {"name": "card_no", "type": "VARCHAR"},
            {"name": "ticket_date", "type": "DATE"},
            {"name": "amount", "type": "DOUBLE"},
            {"name": "settled", "type": "INT"},
            {"name": "store_name", "type": "VARCHAR"},
            {"name": "pay_type", "type": "VARCHAR"},
        ),
        (
            {"ticket_no": "t1", "card_no": "c1", "ticket_date": "2026-01-12", "amount": 80.0, "settled": 1, "store_name": "Flagship", "pay_type": "card"},
            {"ticket_no": "t2", "card_no": "c1", "ticket_date": "2026-01-13", "amount": 25.0, "settled": 0, "store_name": "Flagship", "pay_type": "cash"},
        ),
    ),
    (
        A3C48D43_SCHEMA,
        "stg_b2b_contracts",
        "stg_b2b_contracts.jsonl",
        (
            {"name": "contract_no", "type": "VARCHAR"},
            {"name": "company_id", "type": "VARCHAR"},
            {"name": "sign_date", "type": "DATE"},
            {"name": "amount", "type": "DOUBLE"},
            {"name": "status", "type": "VARCHAR"},
            {"name": "first_payment_received", "type": "INT"},
        ),
        (
            {"contract_no": "k1", "company_id": "b1", "sign_date": "2026-01-14", "amount": 5000.0, "status": "signed", "first_payment_received": 1},
            {"contract_no": "k2", "company_id": "b1", "sign_date": "2026-01-15", "amount": 2000.0, "status": "draft", "first_payment_received": 0},
        ),
    ),
    (
        E80CE2D8_SCHEMA,
        "staging_department",
        "staging_department.jsonl",
        (
            {"name": "id", "type": "INT"},
            {"name": "name", "type": "VARCHAR"},
            {"name": "code_c", "type": "VARCHAR"},
        ),
        (
            {"id": 1, "name": "Engineering", "code_c": "ENG"},
            {"id": 2, "name": "Sales", "code_c": "SLS"},
        ),
    ),
)


def free_port() -> int:
    """Return a currently free local TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from log output."""
    return ANSI_RE.sub("", text)


def redact_secrets(text: str, secrets_to_hide: tuple[str, ...] | list[str]) -> str:
    """Replace any non-empty secret value in text with [REDACTED]."""
    redacted = text
    for secret in secrets_to_hide:
        if secret:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def write_snapshot_fixture(snapshot_dir: Path) -> Path:
    """Write the minimal throwaway pg_salesforce JSONL snapshot and manifest."""
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    schemas: dict[str, list[dict]] = {}
    for schema_name, table_name, filename, columns, rows in _SNAPSHOT_TABLES:
        payload = "\n".join(json.dumps(row, separators=(",", ":")) for row in rows) + "\n"
        (snapshot_dir / filename).write_text(payload, encoding="utf-8")
        schemas.setdefault(schema_name, []).append({
            "name": table_name,
            "format": "jsonl",
            "columns": list(columns),
            "snapshot": filename,
        })

    manifest = {
        "version": 1,
        "catalogs": [
            {
                "name": "pg_salesforce",
                "database": "snapshot",
                "schemas": [
                    {"name": schema_name, "tables": tables}
                    for schema_name, tables in schemas.items()
                ],
            }
        ],
    }
    manifest_path = snapshot_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest_path


def classify_dbt_output(output: str, returncode: int, *, expected_pass: int) -> tuple[bool, str | None]:
    """Verify dbt completed cleanly with the expected PASS count and zero errors."""
    cleaned = strip_ansi(output)
    matches = SUMMARY_RE.findall(cleaned)
    if not matches:
        return False, "missing dbt summary line (Done. PASS=... ERROR=... TOTAL=...)"
    passed, _warned, errored, skipped, _noop, total = (
        int(value) if value else 0 for value in matches[-1]
    )
    if returncode != 0:
        return False, f"dbt exited with status {returncode}"
    if errored != 0 or skipped != 0:
        return False, f"unexpected dbt errors/skips: ERROR={errored} SKIP={skipped}"
    if passed != expected_pass or total != expected_pass:
        return False, f"expected PASS={expected_pass} TOTAL={expected_pass}, got PASS={passed} TOTAL={total}"
    return True, None


def build_docker_command(
    *,
    image: str,
    project_dir: Path,
    doris_port: int,
    cid_file: Path,
    models: tuple[str, ...] = SMOKE_MODELS,
    full_refresh: bool = False,
    database: str = DEFAULT_DATABASE,
) -> list[str]:
    """Build docker run argv for dbt_ontology without embedding secret values."""
    command = [
        "docker", "run", "--rm", "--network", "bridge",
        "--cidfile", str(cid_file),
        "--mount", f"type=bind,source={project_dir},target=/usl/dbt_ontology,readonly",
        "--entrypoint", "dbt",
        "--env", "DORIS_HOST=host.docker.internal",
        "--env", f"DORIS_PORT={doris_port}",
        "--env", "DORIS_USER=root",
        "--env", "DORIS_PASSWORD",
        "--env", f"DORIS_DATABASE={database}",
        "--env", "DBT_TARGET_PATH=/tmp/dbt-target",
        "--env", "DBT_LOG_PATH=/tmp/dbt-logs",
        image,
        "--log-path", "/tmp/dbt-logs",
        "run",
        "--target", "ontology",
        "--target-path", "/tmp/dbt-target",
        "--project-dir", "/usl/dbt_ontology",
        "--profiles-dir", "/usl/dbt_ontology",
    ]
    if full_refresh:
        command.append("--full-refresh")
    if models:
        command.append("--select")
        command.extend(models)
    return command


def _git_status_porcelain(repo: Path) -> str | None:
    if not repo.is_dir():
        return None
    result = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain", "--", "dw/dbt_ontology"],
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=15,
        check=False,
    )
    if result.returncode != 0:
        return None
    return result.stdout


def _tcp_ready(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _wait_ready(process: subprocess.Popen, port: int, log_path: Path) -> None:
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(
                f"SQLiteAnything exited with status {process.returncode}.\n"
                f"{log_path.read_text(encoding='utf-8', errors='replace')}"
            )
        if _tcp_ready(port):
            return
        time.sleep(0.1)
    raise TimeoutError(
        f"Timed out waiting for Doris on 127.0.0.1:{port}.\n"
        f"{log_path.read_text(encoding='utf-8', errors='replace')}"
    )


def _create_databases(port: int, password: str) -> None:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from tests.mysql.helper import MyClient

    client = MyClient("127.0.0.1", port, user="root", password=password)
    try:
        client.handshake()
        for database in PRECREATED_DATABASES:
            client.query(f"CREATE DATABASE IF NOT EXISTS `{database}`")
    finally:
        client.close()


def _verify_persisted_tables(port: int, password: str) -> list[tuple[str, int]]:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from tests.mysql.helper import MyClient

    verified: list[tuple[str, int]] = []
    client = MyClient("127.0.0.1", port, user="root", password=password)
    try:
        client.handshake()
        for qualified_name, expected in EXPECTED_PERSISTED_COUNTS:
            database, table = qualified_name.split(".", 1)
            result = client.query(f"SELECT COUNT(*) FROM `{database}`.`{table}`")
            if not result.ok:
                raise RuntimeError(
                    f"Persisted row count query failed for {qualified_name}: {result.info}"
                )
            rows = result.rows
            count = int(rows[0][0]) if rows else -1
            if count != expected:
                raise RuntimeError(
                    f"Persisted row count mismatch for {qualified_name}: expected {expected}, got {count}"
                )
            verified.append((qualified_name, count))
    finally:
        client.close()
    return verified


def _write_config(
    path: Path, data_dir: Path, port: int, password: str, snapshot_dir: Path
) -> None:
    config = {
        "version": 1,
        "server": {"bind": "0.0.0.0", "log": "", "verbose": False},
        "ui": {"enabled": False, "port": 8080},
        "activeProject": "usl-dbt-ontology-smoke",
        "projects": [
            {
                "id": "usl-dbt-ontology-smoke",
                "name": "USL dbt_ontology smoke check",
                "data": str(data_dir),
                "services": {
                    "doris": {
                        "enabled": True,
                        "port": port,
                        "auth": f"root:{password}",
                        "timezone_offset": "+08:00",
                        "snapshot_import_root": str(snapshot_dir),
                        "snapshot_manifest": "manifest.json",
                    }
                },
            }
        ],
    }
    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def _remove_container(cid_file: Path) -> None:
    if not cid_file.is_file():
        return
    container_id = cid_file.read_text(encoding="utf-8").strip()
    if not container_id:
        return
    result = subprocess.run(
        ["docker", "rm", "--force", container_id],
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=30,
        check=False,
    )
    if (
        result.returncode
        and "No such container" not in result.stderr
        and "already in progress" not in result.stderr
    ):
        raise RuntimeError(
            f"Could not remove temporary dbt container {container_id}: {result.stderr}"
        )


def _stop_process(process: subprocess.Popen | None) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _run_dbt(
    command: list[str],
    cid_file: Path,
    environment: dict[str, str],
    timeout: int = DBT_TIMEOUT,
) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            command,
            env=environment,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    finally:
        _remove_container(cid_file)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run supported unchanged USL dbt_ontology models against a temporary Doris service."
    )
    parser.add_argument(
        "--usl-root", type=Path, default=DEFAULT_USL_ROOT,
        help=f"USL checkout (default: {DEFAULT_USL_ROOT})",
    )
    parser.add_argument(
        "--image", default=DEFAULT_IMAGE,
        help=f"Existing DW API image containing dbt-doris (default: {DEFAULT_IMAGE})",
    )
    parser.add_argument(
        "--port", type=int, default=None,
        help="Local Doris port; choose a random free port by default",
    )
    return parser


def run(args: argparse.Namespace) -> int:
    usl_root = args.usl_root.expanduser().resolve()
    project_dir = usl_root / "dw" / "dbt_ontology"
    if not (project_dir / "dbt_project.yml").is_file() or not (project_dir / "profiles.yml").is_file():
        print(f"USL dbt_ontology project/profile not found under {project_dir}", file=sys.stderr)
        return 2
    if args.port is not None and not 1 <= args.port <= 65535:
        print("--port must be between 1 and 65535", file=sys.stderr)
        return 2
    if shutil.which("docker") is None:
        print("docker CLI was not found", file=sys.stderr)
        return 2

    before_status = _git_status_porcelain(usl_root)
    port = args.port if args.port is not None else free_port()
    password = secrets.token_urlsafe(24)
    secrets_to_hide = (password,)
    exit_code = 0
    cleanup_errors: list[str] = []

    with tempfile.TemporaryDirectory(prefix="sqliteanything-usl-dbt-ontology-") as temp:
        temp_dir = Path(temp)
        data_dir = temp_dir / "data"
        snapshot_dir = temp_dir / "snapshots"
        data_dir.mkdir()
        write_snapshot_fixture(snapshot_dir)
        config_path = temp_dir / "config.jsonc"
        process_log = temp_dir / "process.log"
        cid_files: list[Path] = []
        _write_config(config_path, data_dir, port, password, snapshot_dir)

        server_env = os.environ.copy()
        server_env["SQLITEANY_NO_BROWSER"] = "1"
        server_env["PYTHONUNBUFFERED"] = "1"

        dbt_env = os.environ.copy()
        dbt_env["DORIS_PASSWORD"] = password

        server_process: subprocess.Popen | None = None
        try:
            with process_log.open("w", encoding="utf-8") as log:
                server_process = subprocess.Popen(
                    [sys.executable, "main.py", "serve", "--config", str(config_path)],
                    cwd=ROOT,
                    env=server_env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
                _wait_ready(server_process, port, process_log)
                _create_databases(port, password)

                steps = (
                    ("initial 20-model run", SMOKE_MODELS, False, len(SMOKE_MODELS)),
                    ("full-refresh swap run", (REFRESH_MODEL,), True, 1),
                )
                for index, (label, models, full_refresh, expected_pass) in enumerate(steps, 1):
                    cid_file = temp_dir / f"dbt-ontology-{index}.id"
                    cid_files.append(cid_file)
                    command = build_docker_command(
                        image=args.image,
                        project_dir=project_dir,
                        doris_port=port,
                        cid_file=cid_file,
                        models=models,
                        full_refresh=full_refresh,
                        database=DEFAULT_DATABASE,
                    )
                    result = _run_dbt(command, cid_file, dbt_env)
                    output = redact_secrets(result.stdout + result.stderr, secrets_to_hide)
                    print(f"=== Step {index}: {label} ===")
                    print(output, end="" if output.endswith("\n") else "\n")
                    ok, reason = classify_dbt_output(
                        output, result.returncode, expected_pass=expected_pass
                    )
                    if not ok:
                        print(f"Step {index} ({label}) failed: {reason}", file=sys.stderr)
                        exit_code = 1
                        break

                if exit_code == 0:
                    verified = _verify_persisted_tables(port, password)
                    for name, count in verified:
                        print(f"Persisted check OK: {name} COUNT(*)={count}")
                    print(
                        f"dbt_ontology smoke check passed on local port {port} "
                        f"({len(SMOKE_MODELS)}/{len(SMOKE_MODELS)} + full-refresh swap)."
                    )
        except (OSError, RuntimeError, TimeoutError, subprocess.TimeoutExpired) as exc:
            print(
                redact_secrets(f"Smoke check failed: {exc}", secrets_to_hide),
                file=sys.stderr,
            )
            if process_log.exists():
                details = process_log.read_text(encoding="utf-8", errors="replace")
                if details:
                    print(
                        redact_secrets(f"SQLiteAnything log:\n{details}", secrets_to_hide),
                        file=sys.stderr,
                    )
            exit_code = 1
        finally:
            for cid_file in cid_files:
                try:
                    _remove_container(cid_file)
                except Exception as exc:  # noqa: BLE001 - ensure server stops
                    cleanup_errors.append(
                        redact_secrets(f"Cleanup step failed (remove container): {exc}", secrets_to_hide)
                    )
            try:
                _stop_process(server_process)
            except Exception as exc:  # noqa: BLE001 - report cleanup failure cleanly
                cleanup_errors.append(
                    redact_secrets(f"Cleanup step failed (stop SQLiteAnything server): {exc}", secrets_to_hide)
                )

            if before_status is not None:
                try:
                    after_status = _git_status_porcelain(usl_root)
                except Exception as exc:  # noqa: BLE001 - report instead of masking prior result
                    cleanup_errors.append(
                        redact_secrets(f"USL git status check failed: {exc}", secrets_to_hide)
                    )
                else:
                    if after_status is None:
                        cleanup_errors.append(
                            f"USL git status could not be re-read after smoke check at {usl_root}"
                        )
                    elif after_status != before_status:
                        diff = "".join(
                            difflib.unified_diff(
                                before_status.splitlines(keepends=True),
                                after_status.splitlines(keepends=True),
                                fromfile="usl-status-before",
                                tofile="usl-status-after",
                            )
                        )
                        cleanup_errors.append(
                            f"USL git status changed during smoke check at {usl_root}!\n{diff}"
                        )

    if cleanup_errors:
        for err in cleanup_errors:
            print(err, file=sys.stderr)
        return 1
    return exit_code


def main() -> int:
    return run(_parser().parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
