import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

TOOL_DIR = Path(__file__).resolve().parents[2] / "tools" / "local_stt"
SPEC = importlib.util.spec_from_file_location(
    "local_stt_speech_setup_bootstrap", TOOL_DIR / "speech_setup_bootstrap.py"
)
assert SPEC and SPEC.loader
bootstrap = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bootstrap)


@pytest.mark.parametrize(("system", "machine", "supported"), [
    ("darwin", "arm64", True), ("darwin", "x86_64", True),
    ("win32", "AMD64", True), ("win32", "ARM64", False),
    ("linux", "x86_64", False),
])
def test_runtime_platforms(system, machine, supported):
    assert bootstrap.supported_platform(system, machine) is supported


def test_macos_runtime_probe_uses_bin_python_and_checks_observed_platform(tmp_path, monkeypatch):
    target = tmp_path / "managed-runtime"
    executable = target / "bin" / "python"
    executable.parent.mkdir(parents=True)
    executable.touch()
    (target / bootstrap.MARKER_NAME).write_text(json.dumps({
        "schema_version": 1, "purpose": bootstrap.RUNTIME_PURPOSE,
    }))
    monkeypatch.setattr(bootstrap, "venv_python", lambda _target: executable)
    observed = {"python": "3.11.16", "machine": "arm64", "platform": "darwin"}

    def run(command, **_kwargs):
        assert command[0] == str(executable)
        value = ([{"name": name, "version": version} for name, version in bootstrap.RUNTIME_REQUIREMENTS.items()]
                 if command[1:4] == ["-m", "pip", "list"] else observed)
        return SimpleNamespace(stdout=json.dumps(value))

    monkeypatch.setattr(bootstrap.subprocess, "run", run)
    assert bootstrap.inspect_runtime(target)["ready"] is True
    observed["platform"] = "linux"
    assert bootstrap.inspect_runtime(target)["ready"] is False


def supported_bootstrap():
    return {
        "python": "3.11.15",
        "python_executable": "C:/controlled/python.exe",
        "python_supported": True,
        "platform": "win32",
        "machine": "AMD64",
        "platform_supported": True,
        "supported": True,
    }


def test_check_runtime_is_offline_and_does_not_create_target(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(bootstrap, "bootstrap_environment", supported_bootstrap)
    target = tmp_path / "new-runtime"
    code = bootstrap.check_runtime(target)
    result = json.loads(capsys.readouterr().out)
    assert code == bootstrap.EXIT_ACTION_REQUIRED
    assert result["state"] == "runtime_not_created"
    assert result["network_performed"] is False
    assert result["files_modified"] is False
    assert not target.exists()
    assert {item["name"] for item in result["runtime"]["dependencies"]} == set(bootstrap.RUNTIME_REQUIREMENTS)
    assert all(item["status"] == "missing" for item in result["runtime"]["dependencies"])


def test_prepare_runtime_missing_requirements_is_structured_failure(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(bootstrap, "bootstrap_environment", supported_bootstrap)
    target = tmp_path / "new-runtime"
    code = bootstrap.prepare_runtime(target, tmp_path / "missing.txt", "offline")
    result = json.loads(capsys.readouterr().out)
    assert code == bootstrap.EXIT_INSTALL_FAILED
    assert result["state"] == "runtime_install_failed"
    assert result["network_performed"] is False
    assert result["files_modified"] is False
    assert not target.exists()


def test_prepare_runtime_refuses_nonempty_non_venv(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(bootstrap, "bootstrap_environment", supported_bootstrap)
    target = tmp_path / "existing-project"
    target.mkdir()
    (target / "important.txt").write_text("preserve", encoding="utf-8")
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("", encoding="utf-8")
    code = bootstrap.prepare_runtime(target, requirements, "offline")
    result = json.loads(capsys.readouterr().out)
    assert code == bootstrap.EXIT_INVALID_TARGET
    assert result["state"] == "runtime_target_refused"
    assert (target / "important.txt").read_text(encoding="utf-8") == "preserve"


def test_runtime_requirements_file_matches_bootstrap_versions():
    requirements = Path(bootstrap.__file__).with_name("requirements-runtime.txt")
    observed = {}
    for line in requirements.read_text(encoding="utf-8").splitlines():
        if line.strip():
            name, version = line.split("==", 1)
            observed[name.lower()] = version
    assert observed == bootstrap.RUNTIME_REQUIREMENTS


def test_legacy_owned_runtime_marker_remains_accepted(tmp_path):
    marker = tmp_path / bootstrap.MARKER_NAME
    marker.write_text(json.dumps({
        "schema_version": 1,
        "purpose": bootstrap.LEGACY_RUNTIME_PURPOSE,
    }), encoding="utf-8")
    assert bootstrap.managed_runtime(tmp_path)


def test_partial_venv_creation_is_reported_as_modified(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(bootstrap, "bootstrap_environment", supported_bootstrap)
    target = tmp_path / "partial-runtime"
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("", encoding="utf-8")

    def fail_after_creating(command, **_kwargs):
        assert command[1:3] == ["-m", "venv"]
        target.mkdir(parents=True)
        raise bootstrap.subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(bootstrap.subprocess, "run", fail_after_creating)
    code = bootstrap.prepare_runtime(target, requirements, "offline")
    result = json.loads(capsys.readouterr().out)
    assert code == bootstrap.EXIT_INSTALL_FAILED
    assert result["files_modified"] is True
    assert target.exists()


def test_pip_failure_does_not_echo_possible_credentials(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(bootstrap, "bootstrap_environment", supported_bootstrap)
    target = tmp_path / "managed-runtime"
    executable = target / "Scripts" / "python.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture")
    (target / bootstrap.MARKER_NAME).write_text(json.dumps({
        "schema_version": 1,
        "purpose": bootstrap.RUNTIME_PURPOSE,
    }), encoding="utf-8")
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("fixture==1", encoding="utf-8")
    monkeypatch.setattr(bootstrap, "inspect_runtime", lambda _target: {"ready": False})
    monkeypatch.setattr(bootstrap.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(
        returncode=1,
        stderr="index https://user:private-token@example.test/simple failed",
    ))

    code = bootstrap.prepare_runtime(target, requirements, "online")
    raw = capsys.readouterr().out
    result = json.loads(raw)
    assert code == bootstrap.EXIT_INSTALL_FAILED
    assert result["stderr_available"] is True
    assert "private-token" not in raw
