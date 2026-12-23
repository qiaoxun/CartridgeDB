from __future__ import annotations

import subprocess

import pytest

from tests.usl.run_dbt_debug import _dbt_command, _run_dbt, classify_output

PROFILE_OK = "Checking profiles.yml file [OK found and valid]"
PROJECT_OK = "Checking dbt_project.yml file [OK found and valid]"
CONNECTION_OK = "Connection test: [OK connection ok]"


def output(*checks: str) -> str:
    return "\n".join((PROFILE_OK, PROJECT_OK, *checks, CONNECTION_OK))


def test_classifies_connection_success():
    success, warning = classify_output(output("Checking git [OK found]"), 0)

    assert success
    assert warning is None


def test_missing_git_is_only_a_warning_when_all_required_checks_pass():
    success, warning = classify_output(output("Checking git [ERROR not found]"), 1)

    assert success
    assert warning == "dbt could not find git; connection compatibility passed."


def test_classifies_colored_dbt_git_dependency_failure_as_warning():
    text = (
        "Configuration:\n"
        "  profiles.yml file [\x1b[32mOK found and valid\x1b[0m]\n"
        "  dbt_project.yml file [\x1b[32mOK found and valid\x1b[0m]\n"
        "01:56:43  Required dependencies:\n01:56:43   - git [\x1b[31mERROR\x1b[0m]\n"
        "Connection test: [\x1b[32mOK connection ok\x1b[0m]\n"
        "Error from git --help: Could not find command, ensure it is in the user's PATH: git"
    )

    success, warning = classify_output(text, 1)

    assert success
    assert warning == "dbt could not find git; connection compatibility passed."


def test_doris_connection_error_fails_even_when_git_is_missing():
    text = (
        f"{PROFILE_OK}\n{PROJECT_OK}\nChecking git [ERROR not found]\n"
        "Connection test: [ERROR connection failed: refused]"
    )

    success, warning = classify_output(text, 1)

    assert not success
    assert warning is None


def test_any_other_failed_check_fails():
    text = output("Checking adapter [ERROR not installed]", "Checking git [ERROR not found]")

    success, warning = classify_output(text, 1)

    assert not success
    assert warning is None


def test_docker_command_does_not_include_password_value(tmp_path):
    secret = "temporary-private-password"
    command = _dbt_command(
        "dw-image", tmp_path / "dbt_project", 19030, secret, tmp_path / "cid")
    env_values = [command[index + 1] for index, arg in enumerate(command[:-1])
                  if arg == "--env"]

    assert secret not in command
    assert "DORIS_PASSWORD" in env_values
    assert not any(value.startswith("DORIS_PASSWORD=") for value in env_values)


def test_dbt_timeout_removes_container_recorded_by_docker(tmp_path, monkeypatch):
    cid_file = tmp_path / "container.id"
    cid_file.write_text("container-id\n", encoding="utf-8")
    commands = []
    run_environments = []

    def fake_run(command, **kwargs):
        commands.append(command)
        if command[1] == "run":
            run_environments.append(kwargs["env"])
            raise subprocess.TimeoutExpired(command, timeout=1)
        return subprocess.CompletedProcess(command, 0, "container-id", "")

    monkeypatch.setattr("tests.usl.run_dbt_debug.subprocess.run", fake_run)

    environment = {"DORIS_PASSWORD": "temporary-private-password"}
    with pytest.raises(subprocess.TimeoutExpired):
        _run_dbt(["docker", "run", "--cidfile", str(cid_file)],
                 cid_file, environment)

    assert run_environments == [environment]
    assert commands == [
        ["docker", "run", "--cidfile", str(cid_file)],
        ["docker", "rm", "--force", "container-id"],
    ]


def test_missing_success_markers_fails_even_with_zero_exit_status():
    success, warning = classify_output("Finished successfully", 0)

    assert not success
    assert warning is None
