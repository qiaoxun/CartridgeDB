"""Run the unchanged USL dbt Doris connection check against SQLiteAnything."""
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
START_TIMEOUT = 30.0
DBT_TIMEOUT = 240


def free_port() -> int:
    """Return a currently free local TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def classify_output(output: str, returncode: int) -> tuple[bool, str | None]:
    """Require the dbt profile, project, and Doris connection checks to pass."""
    output = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
    required = (
        "profiles.yml file [OK found and valid]",
        "dbt_project.yml file [OK found and valid]",
        "Connection test: [OK connection ok]",
    )
    if any(marker not in output for marker in required):
        return False, None

    errors = [line for line in output.splitlines() if "[ERROR" in line]
    git_errors = [
        line for line in errors
        if re.search(
            r"(?:^|\s)(?:-\s*)?git\s+\[ERROR(?: not found)?\]\s*$",
            line.strip(),
        )
    ]
    missing_git_report = bool(
        re.search(
            r"Error from git --help: Could not find command.*git", output, re.IGNORECASE
        )
    )
    if any(line not in git_errors for line in errors):
        return False, None
    if git_errors and "[ERROR]" in git_errors[0] and not missing_git_report:
        return False, None
    if git_errors:
        return True, "dbt could not find git; connection compatibility passed."
    if returncode == 0:
        return True, None
    return False, None


def _tcp_ready(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _git_status_porcelain(repo: Path) -> str | None:
    if not repo.is_dir():
        return None
    result = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain", "--", "dw/dbt_project"],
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


def _wait_ready(process: subprocess.Popen, port: int, log_path: Path) -> None:
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(
                f"SQLiteAnything exited with status {process.returncode}.\n"
                f"{log_path.read_text(errors='replace')}"
            )
        if _tcp_ready(port):
            return
        time.sleep(0.1)
    raise TimeoutError(
        f"Timed out waiting for Doris on 127.0.0.1:{port}.\n"
        f"{log_path.read_text(errors='replace')}"
    )


def _create_database(port: int, password: str) -> None:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from tests.mysql.helper import MyClient

    client = MyClient("127.0.0.1", port, user="root", password=password)
    try:
        client.handshake()
        client.query("CREATE DATABASE IF NOT EXISTS salesforce_bronze")
    finally:
        client.close()


def _write_config(path: Path, data_dir: Path, port: int, password: str) -> None:
    config = {
        "version": 1,
        "server": {"bind": "0.0.0.0", "log": "", "verbose": False},
        "ui": {"enabled": False, "port": 8080},
        "activeProject": "usl-dbt-debug",
        "projects": [
            {
                "id": "usl-dbt-debug",
                "name": "USL dbt Doris connection check",
                "data": str(data_dir),
                "services": {
                    "doris": {
                        "enabled": True,
                        "port": port,
                        "auth": f"root:{password}",
                        "timezone_offset": "+00:00",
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
        capture_output=True,
        timeout=30,
        check=False,
    )
    if result.returncode and "No such container" not in result.stderr:
        raise RuntimeError(f"Could not remove temporary dbt container {container_id}: {result.stderr}")


def _run_dbt(command: list[str], cid_file: Path,
             environment: dict[str, str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            command,
            env=environment,
            text=True,
            capture_output=True,
            timeout=DBT_TIMEOUT,
            check=False,
        )
    finally:
        _remove_container(cid_file)


def _dbt_command(
    image: str, project_dir: Path, port: int, password: str, cid_file: Path
) -> list[str]:
    return [
        "docker", "run", "--rm", "--network", "bridge",
        "--cidfile", str(cid_file),
        "--mount", f"type=bind,source={project_dir},target=/usl/dbt_project,readonly",
        "--entrypoint", "dbt",
        "--env", "DORIS_HOST=host.docker.internal",
        "--env", f"DORIS_PORT={port}",
        "--env", "DORIS_USER=root",
        "--env", "DORIS_PASSWORD",
        "--env", "DBT_TARGET_PATH=/tmp/dbt-target",
        "--env", "DBT_LOG_PATH=/tmp/dbt-logs",
        image,
        "--log-path", "/tmp/dbt-logs",
        "debug", "--target", "doris",
        "--project-dir", "/usl/dbt_project",
        "--profiles-dir", "/usl/dbt_project",
    ]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run unchanged USL dbt debug against a temporary local Doris service."
    )
    parser.add_argument(
        "--usl-root", type=Path, default=DEFAULT_USL_ROOT,
        help=f"USL checkout (default: {DEFAULT_USL_ROOT})",
    )
    parser.add_argument(
        "--image", default="universal-semantic-layer-dw-api:latest",
        help="Existing DW API image containing dbt-doris",
    )
    parser.add_argument(
        "--port", type=int, default=None,
        help="Local Doris port; choose a random free port by default",
    )
    return parser


def run(args: argparse.Namespace) -> int:
    usl_root = args.usl_root.expanduser().resolve()
    project_dir = usl_root / "dw" / "dbt_project"
    if not (project_dir / "dbt_project.yml").is_file() or not (project_dir / "profiles.yml").is_file():
        print(f"USL dbt project/profile not found under {project_dir}", file=sys.stderr)
        return 2
    if args.port is not None and not 1 <= args.port <= 65535:
        print("--port must be between 1 and 65535", file=sys.stderr)
        return 2
    if shutil.which("docker") is None:
        print("docker CLI was not found", file=sys.stderr)
        return 2

    port = args.port if args.port is not None else free_port()
    password = secrets.token_urlsafe(24)
    before_status = _git_status_porcelain(usl_root)
    with tempfile.TemporaryDirectory(prefix="sqliteanything-usl-dbt-") as temp:
        temp_dir = Path(temp)
        data_dir = temp_dir / "data"
        data_dir.mkdir()
        config_path = temp_dir / "config.jsonc"
        process_log = temp_dir / "process.log"
        cid_file = temp_dir / "dbt-container.id"
        _write_config(config_path, data_dir, port, password)

        environment = os.environ.copy()
        environment["SQLITEANY_NO_BROWSER"] = "1"
        environment["PYTHONUNBUFFERED"] = "1"
        process = None
        try:
            with process_log.open("w", encoding="utf-8") as log:
                process = subprocess.Popen(
                    [sys.executable, "main.py", "serve", "--config", str(config_path)],
                    cwd=ROOT,
                    env=environment,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
                _wait_ready(process, port, process_log)
                _create_database(port, password)

                dbt_environment = os.environ.copy()
                dbt_environment["DORIS_PASSWORD"] = password
                result = _run_dbt(
                    _dbt_command(args.image, project_dir, port, password, cid_file),
                    cid_file, dbt_environment)
        except (OSError, RuntimeError, TimeoutError, subprocess.TimeoutExpired) as exc:
            print(f"Integration check failed: {exc}", file=sys.stderr)
            if process_log.exists():
                details = process_log.read_text(errors="replace")
                if details:
                    print(f"SQLiteAnything log:\n{details}", file=sys.stderr)
            return 1
        finally:
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            if before_status is not None:
                try:
                    after_status = _git_status_porcelain(usl_root)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    print(f"USL git status check failed: {exc}", file=sys.stderr)
                    return 1
                if after_status is None:
                    print(
                        f"USL git status could not be re-read after check at {usl_root}",
                        file=sys.stderr,
                    )
                    return 1
                if after_status != before_status:
                    diff = "".join(
                        difflib.unified_diff(
                            before_status.splitlines(keepends=True),
                            after_status.splitlines(keepends=True),
                            fromfile="before",
                            tofile="after",
                        )
                    )
                    print(
                        f"USL git status changed during check at {usl_root}!\n{diff}",
                        file=sys.stderr,
                    )
                    return 1

        output = result.stdout + result.stderr
        print(output, end="" if output.endswith("\n") else "\n")
        success, warning = classify_output(output, result.returncode)
        if warning:
            print(f"Environment warning: {warning}", file=sys.stderr)
        if not success:
            print(f"dbt debug failed (exit status {result.returncode})", file=sys.stderr)
            return 1
        print(f"Doris connection compatibility passed on local port {port}.")
        return 0


def main() -> int:
    return run(_parser().parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
