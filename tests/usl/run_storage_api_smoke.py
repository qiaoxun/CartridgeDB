"""Run the unchanged USL storage-api (ontology-api) smoke check against SQLiteAnything."""
from __future__ import annotations

import argparse
import difflib
import http.client
import json
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_USL_ROOT = Path("/Users/joeyqiao/bot/projects/universal-semantic-layer")
DEFAULT_IMAGE = "universal-semantic-layer-storage-api:latest"
DEFAULT_CACHE_VOLUME = "sqliteanything-usl-storage-api-target"
DEFAULT_DATABASE = "ontology"
START_TIMEOUT = 30.0
READY_TIMEOUT = 300.0
HTTP_TIMEOUT = 10.0
ERROR_TAIL_LINES = 25
POST_READY_TAIL_LINES = 100

ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

REQUIRED_LOG_MARKERS = (
    "metadata registry loaded; Object Type schema is ready",
    "ontology-api listening on 0.0.0.0:8080",
)

FATAL_LOG_MARKERS = (
    "auto-init failed",
    "migrations failed",
    "Object Type schema recovery or resolver publication failed",
    "fatal: PAT signing key load failed",
    "error: could not compile",
)

EXPECTED_OBJECT_TYPES = ("plant", "line", "machine", "sensor")
EXPECTED_JWKS_STATUS = 503
DEV_READONLY_MOUNTS = ("src", "Cargo.toml", "Cargo.lock", "init.sql", "migrations")
FORBIDDEN_ENV_VARS = ("PAT_SIGNING_KEY_PATH", "JWT_SECRET", "INIT_SQL", "AUTH_DISABLED")


class _BoundedLogTail:
    """Thread-safe bounded buffer for container log lines emitted after readiness."""

    def __init__(self, maxlen: int = POST_READY_TAIL_LINES) -> None:
        self._lines: deque[str] = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def append(self, line: str) -> None:
        with self._lock:
            self._lines.append(line)

    def snapshot(self) -> str:
        with self._lock:
            return "".join(self._lines)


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


def classify_logs(
    output: str,
    *,
    exited: bool = False,
    returncode: int | None = None,
) -> tuple[str, str | None]:
    """Classify storage-api container logs into ('ready' | 'failed' | 'pending', reason)."""
    cleaned = strip_ansi(output)
    for marker in FATAL_LOG_MARKERS:
        if marker in cleaned:
            return "failed", f"fatal log marker detected: {marker}"
    if exited:
        return "failed", f"container exited early with status {returncode}"
    if all(marker in cleaned for marker in REQUIRED_LOG_MARKERS):
        return "ready", None
    return "pending", None


def verify_object_types_response(status_code: int, body: str) -> tuple[bool, str | None]:
    """Verify HTTP 200 JSON array containing the seeded USL object types."""
    if status_code != 200:
        return False, f"expected HTTP 200 from objectTypes endpoint, got {status_code}"
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        return False, f"invalid JSON from objectTypes endpoint: {exc}"
    if not isinstance(payload, list):
        return False, f"expected JSON array from objectTypes endpoint, got {type(payload).__name__}"

    found_ids: set[str] = set()
    for item in payload:
        if not isinstance(item, dict):
            continue
        object_type_id = item.get("objectTypeId") or item.get("object_type_id")
        if isinstance(object_type_id, str):
            found_ids.add(object_type_id)

    missing = [name for name in EXPECTED_OBJECT_TYPES if name not in found_ids]
    if missing:
        return False, f"missing seeded object types: {', '.join(missing)}"
    return True, None


def detect_image_mode(config: dict) -> str:
    """Detect whether a storage-api Docker image Config is 'development' or 'production'."""
    raw_entrypoint = config.get("Entrypoint") or []
    raw_cmd = config.get("Cmd") or []
    entrypoint = [str(part) for part in raw_entrypoint] if isinstance(raw_entrypoint, list) else []
    cmd = [str(part) for part in raw_cmd] if isinstance(raw_cmd, list) else []
    names = [Path(part).name for part in (*entrypoint, *cmd)]

    if "cargo" in names:
        return "development"
    if "ontology-api" in names:
        return "production"
    raise RuntimeError(
        f"Could not determine storage-api image mode from Entrypoint={entrypoint!r} Cmd={cmd!r}"
    )


def build_docker_command(
    *,
    image: str,
    mode: str,
    api_dir: Path | None,
    doris_port: int,
    api_port: int,
    cid_file: Path,
    cache_volume: str = DEFAULT_CACHE_VOLUME,
    database: str = DEFAULT_DATABASE,
    use_usl_mount: bool = True,
) -> list[str]:
    """Build the docker run argv for storage-api without placing secret values in argv."""
    command = [
        "docker", "run", "--rm", "--network", "bridge",
        "--cidfile", str(cid_file),
        "-p", f"127.0.0.1:{api_port}:8080",
    ]

    if mode == "development":
        if use_usl_mount:
            if api_dir is None:
                raise ValueError("api_dir is required when use_usl_mount is True")
            for name in DEV_READONLY_MOUNTS:
                command.extend([
                    "--mount",
                    f"type=bind,source={api_dir / name},target=/app/{name},readonly",
                ])
        command.extend([
            "--mount", f"type=volume,source={cache_volume},target=/app/target",
            "--env", "CARGO_TARGET_DIR=/app/target",
        ])
    elif mode == "production":
        if use_usl_mount:
            if api_dir is None:
                raise ValueError("api_dir is required when use_usl_mount is True")
            command.extend([
                "--mount",
                f"type=bind,source={api_dir / 'migrations'},target=/usl/migrations,readonly",
                "--env", "MIGRATIONS_DIR=/usl/migrations",
            ])
    else:
        raise ValueError(f"unsupported image mode: {mode!r}")

    command.extend([
        "--env", "DORIS_HOST=host.docker.internal",
        "--env", f"DORIS_PORT={doris_port}",
        "--env", "DORIS_USER=root",
        "--env", "DORIS_PASSWORD",
        "--env", f"DORIS_DATABASE={database}",
        "--env", "RUST_LOG=info,ontology_api=debug",
        "--env", "DATA_TOKEN",
    ])

    if mode == "development":
        command.extend([
            "--entrypoint", "cargo",
            image,
            "run", "--offline", "--bin", "ontology-api",
        ])
    else:
        command.append(image)

    return command


def _inspect_image_config(image: str) -> dict:
    result = subprocess.run(
        ["docker", "image", "inspect", image, "--format", "{{json .Config}}"],
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Could not inspect Docker image {image!r}: {result.stderr.strip() or result.stdout.strip()}"
        )
    try:
        config = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid Config JSON from docker image inspect {image!r}: {exc}") from exc
    if not isinstance(config, dict):
        raise TypeError(f"Unexpected Config JSON type from docker image inspect {image!r}")
    return config


def _git_status_porcelain(repo: Path) -> str | None:
    if not repo.is_dir():
        return None
    result = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        text=True,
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
                f"{log_path.read_text(errors='replace')}"
            )
        if _tcp_ready(port):
            return
        time.sleep(0.1)
    raise TimeoutError(
        f"Timed out waiting for Doris on 127.0.0.1:{port}.\n"
        f"{log_path.read_text(errors='replace')}"
    )


def _create_database(port: int, password: str, database: str = DEFAULT_DATABASE) -> None:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from tests.mysql.helper import MyClient

    client = MyClient("127.0.0.1", port, user="root", password=password)
    try:
        client.handshake()
        client.query(f"CREATE DATABASE IF NOT EXISTS `{database}`")
    finally:
        client.close()


def _write_config(path: Path, data_dir: Path, port: int, password: str) -> None:
    config = {
        "version": 1,
        "server": {"bind": "0.0.0.0", "log": "", "verbose": False},
        "ui": {"enabled": False, "port": 8080},
        "activeProject": "usl-storage-api-smoke",
        "projects": [
            {
                "id": "usl-storage-api-smoke",
                "name": "USL storage-api smoke check",
                "data": str(data_dir),
                "services": {
                    "doris": {
                        "enabled": True,
                        "port": port,
                        "auth": f"root:{password}",
                        "timezone_offset": "+08:00",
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
    if (
        result.returncode
        and "No such container" not in result.stderr
        and "already in progress" not in result.stderr
    ):
        raise RuntimeError(
            f"Could not remove temporary storage-api container {container_id}: {result.stderr}"
        )


def _http_get(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: float = HTTP_TIMEOUT,
) -> tuple[int, str]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            return response.status, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, body
    except http.client.HTTPException as exc:
        raise RuntimeError(f"HTTP error requesting {url}: {exc}") from exc


def _drain_stream(
    stream,
    lines_queue: queue.Queue[str | None],
    ready_event: threading.Event,
    post_ready_tail: _BoundedLogTail,
) -> None:
    try:
        for line in stream:
            if ready_event.is_set():
                post_ready_tail.append(line)
            else:
                lines_queue.put(line)
    except Exception as exc:  # noqa: BLE001 - ensure reader never dies silently
        message = f"[log reader error: {exc}]\n"
        if ready_event.is_set():
            post_ready_tail.append(message)
        else:
            lines_queue.put(message)
    finally:
        lines_queue.put(None)


def _format_error_tail(lines: deque[str]) -> str:
    return "".join(lines)


def _wait_for_api_ready(
    process: subprocess.Popen,
    secrets_to_hide: tuple[str, ...],
    timeout: float,
    post_ready_tail: _BoundedLogTail | None = None,
) -> str:
    if process.stdout is None:
        raise RuntimeError("storage-api stdout pipe was not opened")

    tail_buffer = post_ready_tail if post_ready_tail is not None else _BoundedLogTail()
    ready_event = threading.Event()
    lines_queue: queue.Queue[str | None] = queue.Queue()
    reader = threading.Thread(
        target=_drain_stream,
        args=(process.stdout, lines_queue, ready_event, tail_buffer),
        daemon=True,
    )
    reader.start()

    error_tail: deque[str] = deque(maxlen=ERROR_TAIL_LINES)
    seen_required: set[str] = set()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = max(0.0, deadline - time.monotonic())
        try:
            item = lines_queue.get(timeout=min(0.2, remaining))
        except queue.Empty:
            continue

        if item is None:
            try:
                returncode = process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                returncode = process.poll()
            _, reason = classify_logs(
                "".join(error_tail), exited=True, returncode=returncode
            )
            raise RuntimeError(
                redact_secrets(
                    f"storage-api failed before becoming ready: {reason}\n"
                    f"Recent log tail:\n{_format_error_tail(error_tail)}",
                    secrets_to_hide,
                )
            )

        error_tail.append(item)
        safe_line = redact_secrets(item, secrets_to_hide)
        print(safe_line, end="" if safe_line.endswith("\n") else "\n", flush=True)

        cleaned = strip_ansi(item)
        for marker in REQUIRED_LOG_MARKERS:
            if marker in cleaned:
                seen_required.add(marker)

        status, reason = classify_logs(
            item, exited=process.poll() is not None, returncode=process.returncode
        )
        if status == "failed":
            raise RuntimeError(
                redact_secrets(
                    f"storage-api failed before becoming ready: {reason}\n"
                    f"Recent log tail:\n{_format_error_tail(error_tail)}",
                    secrets_to_hide,
                )
            )
        if seen_required == set(REQUIRED_LOG_MARKERS):
            ready_event.set()
            while True:
                try:
                    queued = lines_queue.get_nowait()
                except queue.Empty:
                    break
                if queued is not None:
                    tail_buffer.append(queued)
            return "ready"

    raise TimeoutError(
        redact_secrets(
            f"Timed out after {timeout:.0f}s waiting for storage-api readiness.\n"
            f"Recent log tail:\n{_format_error_tail(error_tail)}",
            secrets_to_hide,
        )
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


def _validate_usl_paths(api_dir: Path, mode: str) -> str | None:
    if mode == "development":
        missing = [name for name in DEV_READONLY_MOUNTS if not (api_dir / name).exists()]
        if missing:
            return f"Missing USL storage-api paths under {api_dir}: {', '.join(missing)}"
    elif mode == "production":
        migrations_dir = api_dir / "migrations"
        if not migrations_dir.is_dir():
            return f"USL migrations directory not found: {migrations_dir}"
    return None


def _print_post_ready_tail(log_tail: _BoundedLogTail, secrets_to_hide: tuple[str, ...]) -> None:
    tail_text = log_tail.snapshot()
    if tail_text:
        print(
            redact_secrets(f"Post-readiness container logs:\n{tail_text}", secrets_to_hide),
            file=sys.stderr,
        )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run unchanged USL storage-api smoke check against a temporary local Doris service."
    )
    parser.add_argument(
        "--usl-root", type=Path, default=DEFAULT_USL_ROOT,
        help=f"USL checkout (default: {DEFAULT_USL_ROOT})",
    )
    parser.add_argument(
        "--image", default=DEFAULT_IMAGE,
        help=f"Existing storage-api image (default: {DEFAULT_IMAGE})",
    )
    parser.add_argument(
        "--cache-volume", default=DEFAULT_CACHE_VOLUME,
        help=f"Docker named volume for /app/target in dev mode (default: {DEFAULT_CACHE_VOLUME})",
    )
    parser.add_argument(
        "--no-usl-mount", action="store_true",
        help="Run the source/migrations baked into the image instead of mounting USL read-only",
    )
    parser.add_argument(
        "--port", type=int, default=None,
        help="Local Doris port; choose a random free port by default",
    )
    parser.add_argument(
        "--api-port", type=int, default=None,
        help="Localhost port mapped to container 8080; choose a random free port by default",
    )
    parser.add_argument(
        "--ready-timeout", type=float, default=READY_TIMEOUT,
        help=f"Seconds to wait for storage-api readiness markers (default: {READY_TIMEOUT:.0f})",
    )
    return parser


def run(args: argparse.Namespace) -> int:
    for flag, value in (("--port", args.port), ("--api-port", args.api_port)):
        if value is not None and not 1 <= value <= 65535:
            print(f"{flag} must be between 1 and 65535", file=sys.stderr)
            return 2
    if args.port is not None and args.api_port is not None and args.port == args.api_port:
        print("--port and --api-port must be different", file=sys.stderr)
        return 2
    if args.ready_timeout <= 0:
        print("--ready-timeout must be positive", file=sys.stderr)
        return 2
    if shutil.which("docker") is None:
        print("docker CLI was not found", file=sys.stderr)
        return 2

    try:
        config = _inspect_image_config(args.image)
        mode = detect_image_mode(config)
    except (OSError, RuntimeError, TypeError, subprocess.TimeoutExpired) as exc:
        print(f"Image inspection failed: {exc}", file=sys.stderr)
        return 2

    usl_root = args.usl_root.expanduser().resolve()
    api_dir: Path | None = None
    use_usl_mount = not args.no_usl_mount
    if use_usl_mount:
        api_dir = usl_root / "ontology-storage" / "ontology-api"
        error = _validate_usl_paths(api_dir, mode)
        if error:
            print(error, file=sys.stderr)
            return 2

    before_status = _git_status_porcelain(usl_root) if use_usl_mount else None
    doris_port = args.port if args.port is not None else free_port()
    api_port = args.api_port if args.api_port is not None else free_port()
    if args.api_port is None:
        while api_port == doris_port:
            api_port = free_port()

    password = secrets.token_urlsafe(24)
    data_token = secrets.token_urlsafe(24)
    secrets_to_hide = (password, data_token)

    print(
        f"Image {args.image} detected as {mode} mode "
        f"(usl_mount={'readonly' if use_usl_mount else 'disabled'}, "
        f"doris_port={doris_port}, api_port={api_port})."
    )

    exit_code = 0
    cleanup_errors: list[str] = []
    post_ready_tail = _BoundedLogTail()

    with tempfile.TemporaryDirectory(prefix="sqliteanything-usl-storage-api-") as temp:
        temp_dir = Path(temp)
        data_dir = temp_dir / "data"
        data_dir.mkdir()
        config_path = temp_dir / "config.jsonc"
        process_log = temp_dir / "process.log"
        cid_file = temp_dir / "storage-api-container.id"
        _write_config(config_path, data_dir, doris_port, password)

        server_env = os.environ.copy()
        server_env["SQLITEANY_NO_BROWSER"] = "1"
        server_env["PYTHONUNBUFFERED"] = "1"

        container_env = os.environ.copy()
        for forbidden in FORBIDDEN_ENV_VARS:
            container_env.pop(forbidden, None)
        container_env["DORIS_PASSWORD"] = password
        container_env["DATA_TOKEN"] = data_token

        command = build_docker_command(
            image=args.image,
            mode=mode,
            api_dir=api_dir,
            doris_port=doris_port,
            api_port=api_port,
            cid_file=cid_file,
            cache_volume=args.cache_volume,
            database=DEFAULT_DATABASE,
            use_usl_mount=use_usl_mount,
        )

        server_process: subprocess.Popen | None = None
        container_process: subprocess.Popen | None = None
        try:
            with process_log.open("w", encoding="utf-8") as log:
                server_process = subprocess.Popen(
                    [sys.executable, "main.py", "serve", "--config", str(config_path)],
                    cwd=ROOT,
                    env=server_env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
                _wait_ready(server_process, doris_port, process_log)
                _create_database(doris_port, password, DEFAULT_DATABASE)

                container_process = subprocess.Popen(
                    command,
                    env=container_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
                _wait_for_api_ready(
                    container_process,
                    secrets_to_hide,
                    args.ready_timeout,
                    post_ready_tail=post_ready_tail,
                )

            base_url = f"http://127.0.0.1:{api_port}"
            status_code, body = _http_get(
                f"{base_url}/api/v1/ontology/metadata/objectTypes",
                headers={"x-data-token": data_token},
            )
            ok, reason = verify_object_types_response(status_code, body)
            if not ok:
                safe_body = redact_secrets(body, secrets_to_hide)
                print(
                    f"objectTypes verification failed: {reason}\nResponse body:\n{safe_body}",
                    file=sys.stderr,
                )
                _print_post_ready_tail(post_ready_tail, secrets_to_hide)
                exit_code = 1
            else:
                jwks_status, jwks_body = _http_get(f"{base_url}/.well-known/jwks.json")
                if jwks_status != EXPECTED_JWKS_STATUS:
                    safe_jwks_body = redact_secrets(jwks_body, secrets_to_hide)
                    print(
                        f"GET /.well-known/jwks.json returned HTTP {jwks_status}, "
                        f"expected HTTP {EXPECTED_JWKS_STATUS} without PAT signing key.\n"
                        f"Response body:\n{safe_jwks_body}",
                        file=sys.stderr,
                    )
                    _print_post_ready_tail(post_ready_tail, secrets_to_hide)
                    exit_code = 1
                else:
                    print(
                        f"GET /.well-known/jwks.json -> HTTP {jwks_status} "
                        "(expected without PAT signing key)"
                    )
                    print(
                        f"storage-api smoke check passed on 127.0.0.1:{api_port} "
                        f"(Doris port {doris_port}, seeded object types verified)."
                    )
        except (
            OSError,
            RuntimeError,
            TimeoutError,
            http.client.HTTPException,
            subprocess.TimeoutExpired,
        ) as exc:
            print(
                redact_secrets(f"Smoke check failed: {exc}", secrets_to_hide),
                file=sys.stderr,
            )
            _print_post_ready_tail(post_ready_tail, secrets_to_hide)
            if process_log.exists():
                details = process_log.read_text(errors="replace")
                if details:
                    print(
                        redact_secrets(f"SQLiteAnything log:\n{details}", secrets_to_hide),
                        file=sys.stderr,
                    )
            exit_code = 1
        finally:
            for label, action in (
                ("stop storage-api process", lambda: _stop_process(container_process)),
                ("remove storage-api container", lambda: _remove_container(cid_file)),
                ("stop SQLiteAnything server", lambda: _stop_process(server_process)),
            ):
                try:
                    action()
                except Exception as exc:  # noqa: BLE001 - ensure remaining cleanup runs
                    cleanup_errors.append(
                        redact_secrets(f"Cleanup step failed ({label}): {exc}", secrets_to_hide)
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
