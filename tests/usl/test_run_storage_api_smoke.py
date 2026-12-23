from __future__ import annotations

import io
import json
import subprocess
import sys

import pytest

from tests.usl import run_storage_api_smoke as smoke
from tests.usl.run_storage_api_smoke import (
    DEFAULT_CACHE_VOLUME,
    DEV_READONLY_MOUNTS,
    FORBIDDEN_ENV_VARS,
    _BoundedLogTail,
    _remove_container,
    _wait_for_api_ready,
    build_docker_command,
    classify_logs,
    detect_image_mode,
    redact_secrets,
    verify_object_types_response,
)

REGISTRY_READY = "2026-12-23T06:00:00Z  INFO ontology_api: metadata registry loaded; Object Type schema is ready"
LISTENING = "2026-12-23T06:00:01Z  INFO ontology_api: ontology-api listening on 0.0.0.0:8080"


def _env_entries(command: list[str]) -> list[str]:
    return [command[i + 1] for i, arg in enumerate(command[:-1]) if arg == "--env"]


def _mount_entries(command: list[str]) -> list[str]:
    return [command[i + 1] for i, arg in enumerate(command[:-1]) if arg == "--mount"]


def _publish_entries(command: list[str]) -> list[str]:
    return [command[i + 1] for i, arg in enumerate(command[:-1]) if arg == "-p"]


class _FakeProcess:
    def __init__(self, stdout, returncode: int | None = None):
        self.stdout = stdout
        self.returncode = returncode

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return 0 if self.returncode is None else self.returncode


class _BlockingStream:
    def __iter__(self):
        yield "compiling ontology-api...\n"
        import time

        time.sleep(1.0)


def test_classify_logs_ready_when_both_markers_present():
    output = f"\x1b[32m{REGISTRY_READY}\x1b[0m\n{LISTENING}\n"
    status, reason = classify_logs(output)
    assert status == "ready"
    assert reason is None


def test_classify_logs_pending_when_registry_marker_missing():
    status, reason = classify_logs(f"{LISTENING}\n")
    assert status == "pending"
    assert reason is None


def test_classify_logs_pending_when_listening_marker_missing():
    status, reason = classify_logs(f"{REGISTRY_READY}\n")
    assert status == "pending"
    assert reason is None


@pytest.mark.parametrize(
    "marker",
    [
        "auto-init failed: table error",
        "migrations failed: bad sql",
        "Object Type schema recovery or resolver publication failed: boom",
        "fatal: PAT signing key load failed: missing",
        "error: could not compile `ontology-api`",
    ],
)
def test_classify_logs_fails_on_fatal_marker(marker):
    status, reason = classify_logs(f"{REGISTRY_READY}\n{marker}\n")
    assert status == "failed"
    assert reason is not None
    assert "fatal log marker" in reason


def test_classify_logs_fails_on_early_exit():
    status, reason = classify_logs(f"{REGISTRY_READY}\n{LISTENING}\n", exited=True, returncode=1)
    assert status == "failed"
    assert reason == "container exited early with status 1"


def test_verify_object_types_response_accepts_seeded_camel_case_list():
    payload = [
        {"objectTypeId": "plant", "tableName": "plant", "idColumn": "id", "fields": []},
        {"objectTypeId": "line", "tableName": "line", "idColumn": "id", "fields": []},
        {"objectTypeId": "machine", "tableName": "machine", "idColumn": "id", "fields": []},
        {"objectTypeId": "sensor", "tableName": "sensor", "idColumn": "id", "fields": []},
    ]
    ok, reason = verify_object_types_response(200, json.dumps(payload))
    assert ok
    assert reason is None


def test_verify_object_types_response_skips_non_dict_entries_and_accepts_snake_case():
    payload = [
        "not-a-dict",
        None,
        42,
        {"objectTypeId": "plant"},
        {"object_type_id": "line"},
        {"objectTypeId": "machine"},
        {"object_type_id": "sensor"},
    ]
    ok, reason = verify_object_types_response(200, json.dumps(payload))
    assert ok
    assert reason is None


def test_verify_object_types_response_rejects_missing_seeded_type():
    payload = [
        {"objectTypeId": "plant"},
        {"objectTypeId": "line"},
        {"objectTypeId": "machine"},
    ]
    ok, reason = verify_object_types_response(200, json.dumps(payload))
    assert not ok
    assert reason is not None
    assert "sensor" in reason


def test_verify_object_types_response_rejects_non_200():
    ok, reason = verify_object_types_response(401, '{"error":"unauthorized"}')
    assert not ok
    assert reason is not None
    assert "401" in reason


def test_verify_object_types_response_rejects_invalid_json_and_non_list():
    ok, reason = verify_object_types_response(200, "{not json")
    assert not ok
    assert reason is not None
    assert "invalid JSON" in reason

    ok, reason = verify_object_types_response(200, json.dumps({"objectTypes": []}))
    assert not ok
    assert reason is not None
    assert "JSON array" in reason


def test_detect_image_mode_distinguishes_dev_and_prod_and_entrypoint():
    dev_config = {
        "Entrypoint": None,
        "Cmd": ["cargo", "watch", "-w", "src", "-x", "run --bin ontology-api"],
    }
    prod_config = {"Entrypoint": None, "Cmd": ["ontology-api"]}
    prod_entrypoint = {"Entrypoint": ["/usr/local/bin/ontology-api"], "Cmd": None}
    dev_entrypoint = {"Entrypoint": ["/usr/local/cargo/bin/cargo"], "Cmd": ["run"]}

    assert detect_image_mode(dev_config) == "development"
    assert detect_image_mode(prod_config) == "production"
    assert detect_image_mode(prod_entrypoint) == "production"
    assert detect_image_mode(dev_entrypoint) == "development"

    with pytest.raises(RuntimeError):
        detect_image_mode({"Entrypoint": None, "Cmd": ["python", "app.py"]})


def test_build_docker_command_dev_mounts_readonly_and_uses_named_volume(tmp_path):
    api_dir = tmp_path / "ontology-api"
    command = build_docker_command(
        image="universal-semantic-layer-storage-api:latest",
        mode="development",
        api_dir=api_dir,
        doris_port=19030,
        api_port=18080,
        cid_file=tmp_path / "cid",
    )

    assert "watch" not in command
    assert _publish_entries(command) == ["127.0.0.1:18080:8080"]
    assert command[-5:] == [
        "universal-semantic-layer-storage-api:latest",
        "run",
        "--offline",
        "--bin",
        "ontology-api",
    ]
    entrypoint_idx = command.index("--entrypoint")
    assert command[entrypoint_idx + 1] == "cargo"

    mounts = _mount_entries(command)
    bind_mounts = [m for m in mounts if m.startswith("type=bind,")]
    volume_mounts = [m for m in mounts if m.startswith("type=volume,")]

    assert len(bind_mounts) == len(DEV_READONLY_MOUNTS)
    for mount in bind_mounts:
        assert mount.endswith(",readonly")
        assert "/target" not in mount
    assert volume_mounts == [f"type=volume,source={DEFAULT_CACHE_VOLUME},target=/app/target"]

    env_entries = _env_entries(command)
    assert "DORIS_PASSWORD" in env_entries
    assert "DATA_TOKEN" in env_entries
    assert "CARGO_TARGET_DIR=/app/target" in env_entries
    assert not any(e.startswith("DORIS_PASSWORD=") for e in env_entries)
    assert not any(e.startswith("DATA_TOKEN=") for e in env_entries)
    for forbidden in FORBIDDEN_ENV_VARS:
        assert not any(e == forbidden or e.startswith(f"{forbidden}=") for e in env_entries)


def test_build_docker_command_dev_no_usl_mount(tmp_path):
    command = build_docker_command(
        image="universal-semantic-layer-storage-api:latest",
        mode="development",
        api_dir=None,
        doris_port=19030,
        api_port=18080,
        cid_file=tmp_path / "cid",
        use_usl_mount=False,
    )
    mounts = _mount_entries(command)
    assert not any(m.startswith("type=bind,") for m in mounts)
    assert mounts == [f"type=volume,source={DEFAULT_CACHE_VOLUME},target=/app/target"]


def test_build_docker_command_prod_mounts_migrations_readonly(tmp_path):
    api_dir = tmp_path / "ontology-api"
    command = build_docker_command(
        image="storage-api-prod:latest",
        mode="production",
        api_dir=api_dir,
        doris_port=19030,
        api_port=18080,
        cid_file=tmp_path / "cid",
    )

    assert "--entrypoint" not in command
    assert _publish_entries(command) == ["127.0.0.1:18080:8080"]
    assert command[-1] == "storage-api-prod:latest"
    assert _mount_entries(command) == [
        f"type=bind,source={api_dir / 'migrations'},target=/usl/migrations,readonly"
    ]
    env_entries = _env_entries(command)
    assert "MIGRATIONS_DIR=/usl/migrations" in env_entries
    assert "DORIS_PASSWORD" in env_entries
    assert "DATA_TOKEN" in env_entries
    assert not any(e.startswith("DORIS_PASSWORD=") for e in env_entries)
    assert not any(e.startswith("DATA_TOKEN=") for e in env_entries)


def test_build_docker_command_rejects_invalid_mode_and_missing_api_dir(tmp_path):
    with pytest.raises(ValueError, match="unsupported image mode"):
        build_docker_command(
            image="img",
            mode="staging",
            api_dir=None,
            doris_port=19030,
            api_port=18080,
            cid_file=tmp_path / "cid",
        )
    for mode in ("development", "production"):
        with pytest.raises(ValueError, match="api_dir is required"):
            build_docker_command(
                image="img",
                mode=mode,
                api_dir=None,
                doris_port=19030,
                api_port=18080,
                cid_file=tmp_path / "cid",
                use_usl_mount=True,
            )


def test_redact_secrets_replaces_all_non_empty_secrets():
    text = "connecting with pw=super-secret and token=tok-xyz and again super-secret"
    redacted = redact_secrets(text, ("super-secret", "tok-xyz", ""))
    assert "super-secret" not in redacted
    assert "tok-xyz" not in redacted
    assert redacted == "connecting with pw=[REDACTED] and token=[REDACTED] and again [REDACTED]"


def test_remove_container_handles_missing_and_race_and_hard_error(tmp_path, monkeypatch):
    missing_cid = tmp_path / "missing.id"
    _remove_container(missing_cid)

    cid_file = tmp_path / "container.id"
    cid_file.write_text("cid-123\n", encoding="utf-8")

    for stderr in (
        "Error response from daemon: No such container: cid-123",
        "Error response from daemon: removal of container cid-123 is already in progress",
    ):
        monkeypatch.setattr(
            smoke.subprocess,
            "run",
            lambda *a, s=stderr, **kw: subprocess.CompletedProcess(a[0], 1, "", s),
        )
        _remove_container(cid_file)

    monkeypatch.setattr(
        smoke.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, "", "permission denied"),
    )
    with pytest.raises(RuntimeError, match="permission denied"):
        _remove_container(cid_file)


def test_wait_for_api_ready_succeeds_and_redacts_secrets(capsys):
    secret = "pw-secret-value"
    stream = io.StringIO(
        f"connecting pw={secret}\n{REGISTRY_READY}\n{LISTENING}\nafter ready\n"
    )
    proc = _FakeProcess(stream)
    tail = _BoundedLogTail()

    status = _wait_for_api_ready(proc, (secret,), timeout=5.0, post_ready_tail=tail)

    assert status == "ready"
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert "[REDACTED]" in captured.out


def test_wait_for_api_ready_fails_on_fatal_marker_with_redaction():
    secret = "tok-secret"
    stream = io.StringIO(f"using {secret}\nmigrations failed: syntax error\n")
    proc = _FakeProcess(stream)

    with pytest.raises(RuntimeError, match="fatal log marker") as exc_info:
        _wait_for_api_ready(proc, (secret,), timeout=5.0)
    assert secret not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


def test_wait_for_api_ready_fails_on_early_exit():
    stream = io.StringIO("booting...\n")
    proc = _FakeProcess(stream, returncode=42)

    with pytest.raises(RuntimeError, match="container exited early with status 42"):
        _wait_for_api_ready(proc, (), timeout=5.0)


def test_wait_for_api_ready_times_out():
    proc = _FakeProcess(_BlockingStream())

    with pytest.raises(TimeoutError, match="Timed out"):
        _wait_for_api_ready(proc, (), timeout=0.15)


def test_wait_for_api_ready_handles_non_utf8_bytes():
    script = (
        "import sys; "
        "sys.stdout.buffer.write(b'bad \\xff\\xfe bytes\\n'); "
        f"sys.stdout.buffer.write({(REGISTRY_READY + chr(10)).encode()!r}); "
        f"sys.stdout.buffer.write({(LISTENING + chr(10)).encode()!r}); "
        "sys.stdout.buffer.flush()"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        status = _wait_for_api_ready(proc, (), timeout=5.0)
        assert status == "ready"
    finally:
        proc.wait(timeout=5)


def _setup_run_mocks(monkeypatch, tmp_path, *, git_statuses, jwks_status=503, remove_error=None):
    api_dir = tmp_path / "usl" / "ontology-storage" / "ontology-api"
    for name in ("src", "migrations"):
        (api_dir / name).mkdir(parents=True)
    for name in ("Cargo.toml", "Cargo.lock", "init.sql"):
        (api_dir / name).write_text("", encoding="utf-8")

    monkeypatch.setattr(smoke.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(
        smoke,
        "_inspect_image_config",
        lambda image: {"Entrypoint": None, "Cmd": ["cargo", "watch"]},
    )
    status_iter = iter(git_statuses)
    status_calls = []

    def fake_git_status(repo):
        status_calls.append(repo)
        return next(status_iter)

    monkeypatch.setattr(smoke, "_git_status_porcelain", fake_git_status)
    monkeypatch.setattr(smoke, "_wait_ready", lambda *a, **kw: None)
    monkeypatch.setattr(smoke, "_create_database", lambda *a, **kw: None)
    monkeypatch.setattr(smoke, "_wait_for_api_ready", lambda *a, **kw: "ready")

    stopped = []
    monkeypatch.setattr(smoke, "_stop_process", lambda proc: stopped.append(proc))

    def fake_remove(cid_file):
        if remove_error is not None:
            raise remove_error

    monkeypatch.setattr(smoke, "_remove_container", fake_remove)

    popen_calls = []

    class DummyPopen:
        def __init__(self, cmd, **kwargs):
            popen_calls.append((cmd, kwargs))

        def poll(self):
            return None

    monkeypatch.setattr(smoke.subprocess, "Popen", DummyPopen)

    seeded = json.dumps(
        [{"objectTypeId": name} for name in ("plant", "line", "machine", "sensor")]
    )

    def fake_http_get(url, headers=None, timeout=10.0):
        if url.endswith("/objectTypes"):
            return 200, seeded
        if url.endswith("/.well-known/jwks.json"):
            return jwks_status, '{"error":"PAT issuance is not configured"}'
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(smoke, "_http_get", fake_http_get)

    args = smoke._parser().parse_args([
        "--usl-root", str(tmp_path / "usl"),
        "--port", "19030",
        "--api-port", "18080",
    ])
    return args, popen_calls, stopped, status_calls


def test_run_rejects_colliding_explicit_ports():
    args = smoke._parser().parse_args(["--port", "19030", "--api-port", "19030"])
    assert smoke.run(args) == 2


def test_run_strips_forbidden_env_and_uses_utf8_replace(monkeypatch, tmp_path):
    for var in FORBIDDEN_ENV_VARS:
        monkeypatch.setenv(var, "should-be-stripped")

    args, popen_calls, stopped, status_calls = _setup_run_mocks(
        monkeypatch, tmp_path, git_statuses=["", ""]
    )
    rc = smoke.run(args)

    assert rc == 0
    assert len(popen_calls) == 2
    _, container_kwargs = popen_calls[1]
    for var in FORBIDDEN_ENV_VARS:
        assert var not in container_kwargs["env"]
    assert container_kwargs["encoding"] == "utf-8"
    assert container_kwargs["errors"] == "replace"
    assert len(stopped) == 2
    assert len(status_calls) == 2


def test_run_isolates_cleanup_failures(monkeypatch, tmp_path, capsys):
    args, _, stopped, status_calls = _setup_run_mocks(
        monkeypatch,
        tmp_path,
        git_statuses=["", ""],
        remove_error=RuntimeError("docker rm exploded"),
    )
    rc = smoke.run(args)

    assert rc == 1
    assert len(stopped) == 2
    assert len(status_calls) == 2
    assert "docker rm exploded" in capsys.readouterr().err


def test_run_fails_on_changed_usl_git_status(monkeypatch, tmp_path, capsys):
    args, _, _, _ = _setup_run_mocks(
        monkeypatch,
        tmp_path,
        git_statuses=[" M existing.txt\n", " M existing.txt\n?? stray.txt\n"],
    )
    rc = smoke.run(args)

    assert rc == 1
    err = capsys.readouterr().err
    assert "USL git status changed" in err
    assert "+?? stray.txt" in err


def test_run_fails_when_usl_git_status_becomes_unreadable(monkeypatch, tmp_path, capsys):
    args, _, _, _ = _setup_run_mocks(
        monkeypatch, tmp_path, git_statuses=["", None]
    )
    rc = smoke.run(args)

    assert rc == 1
    assert "could not be re-read" in capsys.readouterr().err


def test_run_fails_on_unexpected_jwks_status(monkeypatch, tmp_path, capsys):
    args, _, _, _ = _setup_run_mocks(
        monkeypatch, tmp_path, git_statuses=["", ""], jwks_status=200
    )
    rc = smoke.run(args)

    assert rc == 1
    err = capsys.readouterr().err
    assert "jwks.json" in err
    assert "expected HTTP 503" in err
