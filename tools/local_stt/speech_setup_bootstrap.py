"""Dependency-free first-run bootstrap for the Interview Copilot local STT runtime."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import subprocess
import sys


SCHEMA_VERSION = 1
EXIT_OK = 0
EXIT_ACTION_REQUIRED = 10
EXIT_INVALID_TARGET = 11
EXIT_INSTALL_FAILED = 12
EXIT_UNSUPPORTED = 18
RUNTIME_REQUIREMENTS = {
    "av": "18.1.1",
    "ctranslate2": "4.9.1",
    "fastapi": "0.165.0",
    "faster-whisper": "1.2.1",
    "httpx": "0.28.1",
    "numpy": "2.4.6",
    "psutil": "7.1.3",
    "python-multipart": "0.0.34",
    "uvicorn": "0.54.0",
}
MARKER_NAME = ".interview-copilot-stt-runtime.json"
RUNTIME_PURPOSE = "interview-copilot-local-stt-runtime"
LEGACY_RUNTIME_PURPOSE = "interview-copilot-local-stt-prototype"


def supported_platform(system, machine):
    machine = machine.lower()
    return ((system == "win32" and machine in {"amd64", "x86_64"})
            or (system == "darwin" and machine in {"arm64", "aarch64", "x86_64"}))


def bootstrap_environment():
    python_supported = (3, 11) <= sys.version_info[:2] < (3, 12)
    platform_supported = supported_platform(sys.platform, platform.machine())
    return {
        "python": platform.python_version(),
        "python_executable": sys.executable,
        "python_supported": python_supported,
        "platform": sys.platform,
        "machine": platform.machine(),
        "platform_supported": platform_supported,
        "supported": python_supported and platform_supported,
    }


def now():
    return datetime.now(timezone.utc).isoformat()


def emit(state, *, ok, code=None, exit_code=0, **details):
    payload = {
        "schema_version": SCHEMA_VERSION,
        "at": now(),
        "ok": ok,
        "state": state,
        "code": code or state,
        "exit_code": exit_code,
        **details,
    }
    print(json.dumps(payload, ensure_ascii=False), flush=True)
    return exit_code


def venv_python(venv):
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def managed_runtime(venv):
    marker = venv / MARKER_NAME
    try:
        value = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return (value.get("schema_version") == 1
            and value.get("purpose") in {RUNTIME_PURPOSE, LEGACY_RUNTIME_PURPOSE})


def inspect_runtime(venv):
    executable = venv_python(venv)
    if not executable.is_file():
        return {
            "exists": False,
            "managed": False,
            "python": str(executable),
            "dependencies": [
                {"name": name, "required": version, "installed": None, "status": "missing"}
                for name, version in RUNTIME_REQUIREMENTS.items()
            ],
            "ready": False,
        }
    probe = (
        "import json,platform,sys;"
        "print(json.dumps({'python':platform.python_version(),'machine':platform.machine(),"
        "'platform':sys.platform}))"
    )
    try:
        python_probe = subprocess.run(
            [str(executable), "-I", "-c", probe], capture_output=True, text=True,
            timeout=30, check=True,
        )
        pip_probe = subprocess.run(
            [str(executable), "-m", "pip", "list", "--format=json", "--disable-pip-version-check"],
            capture_output=True, text=True, timeout=60, check=True,
        )
        observed = json.loads(python_probe.stdout)
        observed["versions"] = {
            item["name"].lower(): item["version"] for item in json.loads(pip_probe.stdout)
        }
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        return {
            "exists": True,
            "managed": managed_runtime(venv),
            "python": str(executable),
            "ready": False,
            "probe_error": {"type": type(exc).__name__, "message": str(exc)},
            "dependencies": [
                {"name": name, "required": version, "installed": None, "status": "probe_failed"}
                for name, version in RUNTIME_REQUIREMENTS.items()
            ],
        }
    dependencies = []
    for name, required in RUNTIME_REQUIREMENTS.items():
        installed = observed["versions"].get(name)
        dependencies.append({
            "name": name,
            "required": required,
            "installed": installed,
            "status": "ready" if installed == required else ("missing" if installed is None else "version_mismatch"),
        })
    python_parts = tuple(int(part) for part in observed["python"].split(".")[:2])
    platform_supported = supported_platform(observed["platform"], observed["machine"])
    python_supported = (3, 11) <= python_parts < (3, 12)
    dependencies_ready = all(item["status"] == "ready" for item in dependencies)
    managed = managed_runtime(venv)
    return {
        "exists": True,
        "managed": managed,
        "python": str(executable),
        "python_version": observed["python"],
        "python_supported": python_supported,
        "platform": observed["platform"],
        "machine": observed["machine"],
        "platform_supported": platform_supported,
        "dependencies": dependencies,
        "dependencies_ready": dependencies_ready,
        "ready": managed and python_supported and platform_supported and dependencies_ready,
    }


def action(venv):
    script = Path(__file__).resolve()
    return {
        "description": "Create or repair only the selected virtual environment and install pinned local STT runtime dependencies",
        "online_command": f'"{sys.executable}" "{script}" prepare-runtime --venv "{venv}" --allow-network',
        "offline_command": f'"{sys.executable}" "{script}" prepare-runtime --venv "{venv}" --offline',
        "network_required": "online_command may access package indexes; offline_command never accesses them and requires a configured local wheel source",
        "automatic_install": False,
    }


def check_runtime(venv):
    detail = inspect_runtime(venv)
    bootstrap = bootstrap_environment()
    if detail.get("ready"):
        return emit("runtime_ready", ok=True, runtime=detail, network_performed=False,
                    files_modified=False, action=None, bootstrap=bootstrap)
    supported = (detail.get("python_supported", bootstrap["python_supported"])
                 and detail.get("platform_supported", bootstrap["platform_supported"]))
    code = EXIT_ACTION_REQUIRED if supported else EXIT_UNSUPPORTED
    state = "runtime_missing_dependencies" if detail.get("exists") else "runtime_not_created"
    if detail.get("exists") and not detail.get("managed"):
        return emit(
            "runtime_unmanaged", ok=False, exit_code=EXIT_INVALID_TARGET, runtime=detail,
            network_performed=False, files_modified=False, bootstrap=bootstrap,
            action={
                "description": "Choose a new empty directory; this existing environment is not owned by the bootstrap and will not be modified",
                "automatic_install": False,
            },
        )
    if not supported:
        return emit(
            "runtime_unsupported", ok=False, exit_code=EXIT_UNSUPPORTED, runtime=detail,
            network_performed=False, files_modified=False, bootstrap=bootstrap,
            action={
                "description": "Run this bootstrap with a trusted Windows x64 or macOS ARM64/x64 Python >=3.11,<3.12 interpreter",
                "automatic_install": False,
            },
        )
    return emit(state, ok=False, exit_code=code, runtime=detail, network_performed=False,
                files_modified=False, action=action(venv), bootstrap=bootstrap)


def target_is_safe(venv):
    resolved = venv.resolve()
    current = Path(sys.prefix).resolve()
    if resolved == current:
        return False, "selected target is the Python environment running the bootstrap"
    if resolved.exists():
        try:
            has_entries = any(resolved.iterdir())
        except OSError:
            has_entries = True
        if has_entries and not managed_runtime(resolved):
            return False, "selected target is not a runtime created by this bootstrap; choose a new empty directory"
    return True, None


def prepare_runtime(venv, requirements, mode):
    bootstrap = bootstrap_environment()
    if not bootstrap["supported"]:
        return emit("runtime_unsupported", ok=False, exit_code=EXIT_UNSUPPORTED,
                    bootstrap=bootstrap, target=str(venv), files_modified=False,
                    network_performed=False)
    safe, reason = target_is_safe(venv)
    if not safe:
        return emit("runtime_target_refused", ok=False, exit_code=EXIT_INVALID_TARGET,
                    message=reason, target=str(venv), files_modified=False, network_performed=False)
    if not requirements.is_file():
        return emit("runtime_install_failed", ok=False, exit_code=EXIT_INSTALL_FAILED,
                    message="requirements file does not exist", requirements=str(requirements),
                    files_modified=False, network_performed=False)
    before = inspect_runtime(venv)
    if before.get("ready"):
        return emit("runtime_ready", ok=True, runtime=before, reused=True,
                    requirements=str(requirements), network_performed=False, files_modified=False)

    created = False
    target_existed = venv.exists()
    executable = venv_python(venv)
    try:
        if not executable.is_file():
            venv.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True,
                           capture_output=True, text=True, timeout=120)
            marker = {
                "schema_version": 1,
                "purpose": RUNTIME_PURPOSE,
                "created_at": now(),
                "bootstrap_python": sys.executable,
            }
            (venv / MARKER_NAME).write_text(json.dumps(marker, ensure_ascii=False, indent=2), encoding="utf-8")
            created = True
        command = [str(executable), "-m", "pip", "install", "--disable-pip-version-check",
                   "--requirement", str(requirements)]
        if mode == "offline":
            command.insert(4, "--no-index")
        completed = subprocess.run(command, capture_output=True, text=True, timeout=900)
    except (OSError, subprocess.SubprocessError) as exc:
        files_modified = not target_existed and venv.exists()
        return emit("runtime_install_failed", ok=False, exit_code=EXIT_INSTALL_FAILED,
                    error_type=type(exc).__name__, message=str(exc), created=created,
                    target=str(venv), requirements=str(requirements),
                    network_performed=mode == "online", files_modified=files_modified)
    if completed.returncode != 0:
        return emit("runtime_install_failed", ok=False, exit_code=EXIT_INSTALL_FAILED,
                    message="pip did not complete successfully", pip_exit_code=completed.returncode,
                    stderr_available=bool(completed.stderr), created=created, target=str(venv),
                    requirements=str(requirements), network_performed=mode == "online",
                    files_modified=True)
    after = inspect_runtime(venv)
    if not after.get("ready"):
        return emit("runtime_install_incomplete", ok=False, exit_code=EXIT_INSTALL_FAILED,
                    runtime=after, created=created, target=str(venv), requirements=str(requirements),
                    network_performed=mode == "online", files_modified=True)
    return emit("runtime_ready", ok=True, runtime=after, reused=False, created=created,
                requirements=str(requirements), network_performed=mode == "online", files_modified=True)


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check-runtime")
    check.add_argument("--venv", required=True, type=Path)
    prepare = commands.add_parser("prepare-runtime")
    prepare.add_argument("--venv", required=True, type=Path)
    prepare.add_argument("--requirements", type=Path,
                         default=Path(__file__).with_name("requirements-runtime.txt"))
    mode = prepare.add_mutually_exclusive_group(required=True)
    mode.add_argument("--allow-network", action="store_true")
    mode.add_argument("--offline", action="store_true")
    return parser


def main():
    args = build_parser().parse_args()
    venv = args.venv.resolve()
    if args.command == "check-runtime":
        code = check_runtime(venv)
    else:
        mode = "online" if args.allow_network else "offline"
        code = prepare_runtime(venv, args.requirements.resolve(), mode)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
