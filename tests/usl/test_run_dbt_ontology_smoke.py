from __future__ import annotations

import json
import sqlite3
import subprocess

import pytest

from server.doris.external import SnapshotCatalogImporter, iter_external_tables
from tests.usl import run_dbt_ontology_smoke as smoke
from tests.usl.run_dbt_ontology_smoke import (
    REFRESH_MODEL,
    SMOKE_MODELS,
    _remove_container,
    _run_dbt,
    build_docker_command,
    classify_dbt_output,
    redact_secrets,
    write_snapshot_fixture,
)


def _env_entries(command: list[str]) -> list[str]:
    return [command[i + 1] for i, arg in enumerate(command[:-1]) if arg == "--env"]


def _mount_entries(command: list[str]) -> list[str]:
    return [command[i + 1] for i, arg in enumerate(command[:-1]) if arg == "--mount"]


def test_write_snapshot_fixture_imports_cleanly(tmp_path):
    manifest_path = write_snapshot_fixture(tmp_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["version"] == 1
    assert len(manifest["catalogs"]) == 1
    assert manifest["catalogs"][0]["name"] == "pg_salesforce"

    conn = sqlite3.connect(":memory:", isolation_level=None)
    try:
        SnapshotCatalogImporter(conn, tmp_path).import_manifest("manifest.json")
        tables = {(row["schema"], row["name"]) for row in iter_external_tables(conn)}
        assert len(tables) == 7
        assert ("a3c48d43-4426-4830-9d1e-c573859a0962", "stg_dtc_users") in tables
        assert ("a3c48d43-4426-4830-9d1e-c573859a0962", "stg_pos_members") in tables
        assert ("a3c48d43-4426-4830-9d1e-c573859a0962", "stg_b2b_companies") in tables
        assert ("a3c48d43-4426-4830-9d1e-c573859a0962", "stg_dtc_orders") in tables
        assert ("a3c48d43-4426-4830-9d1e-c573859a0962", "stg_pos_tickets") in tables
        assert ("a3c48d43-4426-4830-9d1e-c573859a0962", "stg_b2b_contracts") in tables
        assert ("e80ce2d8-558b-40dc-bfb6-42f394d62ef3", "staging_department") in tables
    finally:
        conn.close()


def test_build_docker_command_mounts_readonly_and_excludes_secrets(tmp_path):
    project_dir = tmp_path / "dbt_ontology"
    command = build_docker_command(
        image="dw-image:latest",
        project_dir=project_dir,
        doris_port=19030,
        cid_file=tmp_path / "cid",
        models=SMOKE_MODELS,
        full_refresh=False,
    )

    assert _mount_entries(command) == [
        f"type=bind,source={project_dir},target=/usl/dbt_ontology,readonly"
    ]
    env_entries = _env_entries(command)
    assert "DORIS_PASSWORD" in env_entries
    assert not any(entry.startswith("DORIS_PASSWORD=") for entry in env_entries)
    assert "DORIS_DATABASE=ontology" in env_entries
    assert "DBT_TARGET_PATH=/tmp/dbt-target" in env_entries
    assert "DBT_LOG_PATH=/tmp/dbt-logs" in env_entries
    assert "--full-refresh" not in command
    select_idx = command.index("--select")
    assert tuple(command[select_idx + 1 :]) == SMOKE_MODELS

    refresh_cmd = build_docker_command(
        image="dw-image:latest",
        project_dir=project_dir,
        doris_port=19030,
        cid_file=tmp_path / "cid",
        models=(REFRESH_MODEL,),
        full_refresh=True,
    )
    assert "--full-refresh" in refresh_cmd
    assert refresh_cmd[-2:] == ["--select", REFRESH_MODEL]


def test_classify_dbt_output():
    ok_20 = "\x1b[32mDone. PASS=20 WARN=0 ERROR=0 SKIP=0 NO-OP=0 TOTAL=20\x1b[0m\n"
    assert classify_dbt_output(ok_20, 0, expected_pass=20) == (True, None)

    ok_1 = "Done. PASS=1 WARN=0 ERROR=0 SKIP=0 TOTAL=1\n"
    assert classify_dbt_output(ok_1, 0, expected_pass=1) == (True, None)

    ok, reason = classify_dbt_output(ok_20, 1, expected_pass=20)
    assert not ok
    assert "status 1" in (reason or "")

    err_line = "Done. PASS=19 WARN=0 ERROR=1 SKIP=0 TOTAL=20\n"
    ok, reason = classify_dbt_output(err_line, 0, expected_pass=20)
    assert not ok
    assert "ERROR=1" in (reason or "")

    wrong_count = "Done. PASS=19 WARN=0 ERROR=0 SKIP=0 TOTAL=19\n"
    ok, reason = classify_dbt_output(wrong_count, 0, expected_pass=20)
    assert not ok
    assert "expected PASS=20" in (reason or "")

    ok, reason = classify_dbt_output("Finished without summary", 0, expected_pass=20)
    assert not ok
    assert "missing dbt summary" in (reason or "")


def test_redact_secrets():
    assert redact_secrets("pw=abc and abc", ("abc", "")) == "pw=[REDACTED] and [REDACTED]"


def test_remove_container_handles_missing_race_and_error(tmp_path, monkeypatch):
    _remove_container(tmp_path / "missing.id")

    cid_file = tmp_path / "container.id"
    cid_file.write_text("cid-1\n", encoding="utf-8")

    for stderr in (
        "Error response from daemon: No such container: cid-1",
        "Error response from daemon: removal of container cid-1 is already in progress",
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


def test_run_dbt_uses_utf8_replace_and_removes_container(tmp_path, monkeypatch):
    cid_file = tmp_path / "container.id"
    cid_file.write_text("cid-timeout\n", encoding="utf-8")
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        if command[1] == "run":
            assert kwargs["encoding"] == "utf-8"
            assert kwargs["errors"] == "replace"
            raise subprocess.TimeoutExpired(command, timeout=1)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(smoke.subprocess, "run", fake_run)
    with pytest.raises(subprocess.TimeoutExpired):
        _run_dbt(["docker", "run", "--cidfile", str(cid_file)], cid_file, {"DORIS_PASSWORD": "pw"})

    assert len(calls) == 2
    assert calls[1][0] == ["docker", "rm", "--force", "cid-timeout"]


def _setup_run_mocks(monkeypatch, tmp_path, *, git_statuses, remove_error=None):
    project_dir = tmp_path / "usl" / "dw" / "dbt_ontology"
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "dbt_project.yml").write_text("", encoding="utf-8")
    (project_dir / "profiles.yml").write_text("", encoding="utf-8")

    monkeypatch.setattr(smoke.shutil, "which", lambda name: "/usr/bin/docker")
    status_iter = iter(git_statuses)
    status_calls = []

    def fake_status(repo):
        status_calls.append(repo)
        return next(status_iter)

    monkeypatch.setattr(smoke, "_git_status_porcelain", fake_status)
    monkeypatch.setattr(smoke, "_wait_ready", lambda *a, **kw: None)
    monkeypatch.setattr(smoke, "_create_databases", lambda *a, **kw: None)
    monkeypatch.setattr(
        smoke,
        "_verify_persisted_tables",
        lambda *a, **kw: [("ontology_dw.a3c48d43_dtc_customer", 2)],
    )

    stopped = []
    monkeypatch.setattr(smoke, "_stop_process", lambda proc: stopped.append(proc))

    def fake_remove(cid_file):
        if remove_error is not None:
            raise remove_error

    monkeypatch.setattr(smoke, "_remove_container", fake_remove)

    class DummyPopen:
        def __init__(self, cmd, **kwargs):
            self.cmd = cmd

        def poll(self):
            return None

    monkeypatch.setattr(smoke.subprocess, "Popen", DummyPopen)

    outputs = iter((
        subprocess.CompletedProcess([], 0, "Done. PASS=20 WARN=0 ERROR=0 SKIP=0 TOTAL=20\n", ""),
        subprocess.CompletedProcess([], 0, "Done. PASS=1 WARN=0 ERROR=0 SKIP=0 TOTAL=1\n", ""),
    ))
    monkeypatch.setattr(smoke, "_run_dbt", lambda *a, **kw: next(outputs))

    args = smoke._parser().parse_args([
        "--usl-root", str(tmp_path / "usl"),
        "--port", "19030",
    ])
    return args, stopped, status_calls


def test_run_isolates_cleanup_failures_and_stops_server(monkeypatch, tmp_path, capsys):
    args, stopped, status_calls = _setup_run_mocks(
        monkeypatch, tmp_path, git_statuses=["", ""], remove_error=RuntimeError("rm boom")
    )
    rc = smoke.run(args)
    assert rc == 1
    assert len(stopped) == 1
    assert len(status_calls) == 2
    assert "rm boom" in capsys.readouterr().err


def test_run_fails_on_changed_or_unreadable_usl_git_status(monkeypatch, tmp_path, capsys):
    args, _, _ = _setup_run_mocks(
        monkeypatch, tmp_path, git_statuses=["", "?? dw/dbt_ontology/stray.sql\n"]
    )
    assert smoke.run(args) == 1
    assert "USL git status changed" in capsys.readouterr().err

    args2, _, _ = _setup_run_mocks(monkeypatch, tmp_path, git_statuses=["", None])
    assert smoke.run(args2) == 1
    assert "could not be re-read" in capsys.readouterr().err


def test_run_succeeds_end_to_end_when_mocked(monkeypatch, tmp_path, capsys):
    args, stopped, status_calls = _setup_run_mocks(
        monkeypatch, tmp_path, git_statuses=["", ""]
    )
    assert smoke.run(args) == 0
    assert len(stopped) == 1
    assert len(status_calls) == 2
    assert "20/20 + full-refresh swap" in capsys.readouterr().out
