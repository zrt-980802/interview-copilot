"""Prepare and manage an isolated Windows or macOS local STT service."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx


EXIT_OK = 0
EXIT_USAGE = 2
EXIT_NOT_PREPARED = 10
EXIT_INTEGRITY = 11
EXIT_NETWORK = 12
EXIT_DISK = 13
EXIT_CANCELED = 14
EXIT_PORT = 15
EXIT_OWNERSHIP = 16
EXIT_SERVICE = 17
EXIT_ENVIRONMENT = 18
MAX_AUDIO_BYTES = 4 * 1024 * 1024
RESULT_FILE = None
SAFE_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
SAFE_REPOSITORY = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}/[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z"
)
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}


class SetupFailure(Exception):
    def __init__(self, code, state, message, **details):
        super().__init__(message)
        self.code, self.state, self.message, self.details = code, state, message, details


def require_psutil():
    try:
        import psutil
    except ImportError as exc:
        raise SetupFailure(
            EXIT_ENVIRONMENT,
            "environment_failed",
            "psutil is required for owned service lifecycle operations; prepare the isolated runtime first",
            missing_dependency="psutil",
        ) from exc
    return psutil


def now():
    return datetime.now(timezone.utc).isoformat()


def output(state, *, ok=True, code="ok", **values):
    payload = {"schema_version": 1, "at": now(), "ok": ok, "state": state,
               "code": code, **values}
    if RESULT_FILE is not None:
        atomic_json(RESULT_FILE, payload)
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def validate_component(value, label):
    stem = value.split(".", 1)[0].upper() if isinstance(value, str) else ""
    if (not isinstance(value, str) or not SAFE_COMPONENT.fullmatch(value)
            or value in {".", ".."} or value.endswith((".", " "))
            or stem in WINDOWS_RESERVED_NAMES):
        raise SetupFailure(
            EXIT_USAGE, "invalid_catalog",
            f"catalog {label} must be a safe single path component",
            field=label,
        )
    return value


def validate_model_spec(name, spec):
    validate_component(name, "model name")
    if not isinstance(spec, dict):
        raise SetupFailure(EXIT_USAGE, "invalid_catalog", "catalog model entry must be an object")
    required_strings = (
        "revision", "service_model", "converted_card_license", "upstream_card_license",
    )
    if any(not isinstance(spec.get(field), str) or not spec[field]
           for field in required_strings):
        raise SetupFailure(EXIT_USAGE, "invalid_catalog", "catalog model metadata is incomplete")
    if not SAFE_REPOSITORY.fullmatch(spec.get("repo_id", "")):
        raise SetupFailure(EXIT_USAGE, "invalid_catalog", "catalog repo_id is invalid")
    validate_component(spec["revision"], "revision")
    if (not isinstance(spec.get("expected_bytes"), int)
            or isinstance(spec["expected_bytes"], bool) or spec["expected_bytes"] < 0):
        raise SetupFailure(EXIT_USAGE, "invalid_catalog", "catalog expected_bytes is invalid")
    files = spec.get("files")
    if not isinstance(files, dict) or not files:
        raise SetupFailure(EXIT_USAGE, "invalid_catalog", "catalog model files are missing")
    for file, expected in files.items():
        validate_component(file, "model file name")
        if (not isinstance(expected, dict)
                or not isinstance(expected.get("bytes"), int)
                or isinstance(expected.get("bytes"), bool)
                or expected["bytes"] < 0
                or not isinstance(expected.get("sha256"), str)
                or re.fullmatch(r"[0-9a-f]{64}", expected["sha256"]) is None):
            raise SetupFailure(
                EXIT_USAGE, "invalid_catalog", "catalog model file metadata is invalid",
                file=file,
            )
    return spec


def load_catalog(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SetupFailure(
            EXIT_USAGE, "invalid_catalog", "catalog could not be read",
            error_type=type(exc).__name__,
        ) from exc
    if (not isinstance(data, dict) or data.get("schema_version") != 1
            or not isinstance(data.get("models"), dict)):
        raise SetupFailure(EXIT_USAGE, "invalid_catalog", "catalog schema is unsupported")
    for name, spec in data["models"].items():
        validate_model_spec(name, spec)
    return data


def model_spec(catalog, name):
    try:
        spec = catalog["models"][name]
    except KeyError as exc:
        raise SetupFailure(EXIT_USAGE, "unknown_model", f"unknown model: {name}") from exc
    return validate_model_spec(name, spec)


def validate_model(path, spec):
    errors, files = [], []
    for name, expected in spec["files"].items():
        candidate = path / name
        if not candidate.is_file():
            errors.append({"file": name, "code": "missing"})
            continue
        actual_size = candidate.stat().st_size
        if actual_size != expected["bytes"]:
            errors.append({"file": name, "code": "size_mismatch", "expected": expected["bytes"],
                           "actual": actual_size})
            continue
        actual_hash = digest(candidate)
        if actual_hash != expected["sha256"]:
            errors.append({"file": name, "code": "hash_mismatch", "expected": expected["sha256"],
                           "actual": actual_hash})
            continue
        files.append({"file": name, "bytes": actual_size, "sha256": actual_hash})
    return {"valid": not errors, "errors": errors, "files": files,
            "verified_bytes": sum(item["bytes"] for item in files)}


def port_available(port):
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def environment(root, required_bytes, port, available_override=None):
    imports = {}
    for name in ("faster_whisper", "ctranslate2", "fastapi", "uvicorn", "httpx", "psutil"):
        try:
            module = __import__(name)
            imports[name] = getattr(module, "__version__", "present")
        except Exception as exc:
            imports[name] = f"missing: {type(exc).__name__}"
    disk_anchor = root.resolve()
    while not disk_anchor.exists() and disk_anchor != disk_anchor.parent:
        disk_anchor = disk_anchor.parent
    disk = shutil.disk_usage(disk_anchor)
    available = disk.free if available_override is None else available_override
    python_supported = (3, 11) <= sys.version_info[:2] < (3, 12)
    runtime_ready = not any(str(value).startswith("missing:") for value in imports.values())
    supported = (sys.platform == "win32" and platform.machine().lower() in {"amd64", "x86_64"}
                 and python_supported)
    supported_macos = (sys.platform == "darwin" and platform.machine().lower() in {"arm64", "aarch64", "x86_64"}
                       and python_supported)
    return {"supported_windows_x64": supported, "supported_macos": supported_macos,
            "supported_platform": supported or supported_macos, "platform": platform.platform(),
            "machine": platform.machine(), "python": platform.python_version(),
            "python_supported": python_supported, "python_executable": sys.executable,
            "runtime_imports": imports, "runtime_ready": runtime_ready,
            "disk_free_bytes": available, "required_bytes": required_bytes,
            "disk_sufficient": available >= required_bytes, "port": port,
            "port_available": port_available(port)}


def plan(root, catalog, name):
    spec = model_spec(catalog, name)
    target = root / "models" / name
    output("plan", model=name, target=str(target), expected_bytes=spec["expected_bytes"],
           repo_id=spec["repo_id"], revision=spec["revision"], files=spec["files"],
           licenses={"adapter": "Apache-2.0", "runtime": "MIT",
                     "converted_model_card": spec["converted_card_license"],
                     "upstream_model_card": spec["upstream_card_license"]},
           distribution=catalog.get("distribution", {"status": "not_declared"}),
           network_performed=False, note="prepare is the only command that downloads")


def check(root, catalog, name, port, available_override=None):
    spec = model_spec(catalog, name)
    target = root / "models" / name
    validation = validate_model(target, spec)
    required = 0 if validation["valid"] else spec["expected_bytes"] + 64 * 1024 * 1024
    env = environment(root, required, port, available_override)
    if not env.get("supported_platform", env["supported_windows_x64"]) or not env["runtime_ready"]:
        state, exit_code = "environment_failed", EXIT_ENVIRONMENT
    elif not env["disk_sufficient"]:
        state, exit_code = "disk_insufficient", EXIT_DISK
    elif not env["port_available"]:
        state, exit_code = "port_unavailable", EXIT_PORT
    elif not validation["valid"]:
        state, exit_code = "not_installed", EXIT_NOT_PREPARED
    else:
        state, exit_code = "files_verified", EXIT_OK
    output(state, ok=exit_code == EXIT_OK, code="ok" if exit_code == EXIT_OK else state,
           model=name, target=str(target), validation=validation, environment=env,
           network_performed=False)
    return exit_code


def copy_file(source, target, cancel_file):
    target.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as src, target.open("wb") as dst:
        for block in iter(lambda: src.read(1024 * 1024), b""):
            if cancel_file and cancel_file.exists():
                raise SetupFailure(EXIT_CANCELED, "canceled", "preparation was canceled")
            dst.write(block)


def quarantine(path, reason):
    if path.exists():
        destination = path.with_name(path.name + f".{reason}-{int(time.time())}")
        os.replace(path, destination)
        return str(destination)
    return None


def source_record(endpoint, import_from):
    if import_from is not None:
        return {"type": "local_import", "path": str(import_from)}
    try:
        parsed = urlsplit(endpoint or "")
        return {
            "type": "network_endpoint",
            "scheme": parsed.scheme,
            "host": parsed.hostname,
            "port": parsed.port,
        }
    except ValueError:
        return {"type": "network_endpoint", "scheme": None, "host": None, "port": None}


def download_file(client, url, part, expected, cancel_file):
    offset = part.stat().st_size if part.exists() else 0
    if offset > expected["bytes"]:
        quarantine(part, "oversized")
        offset = 0
    headers = {"Range": f"bytes={offset}-"} if offset else {}
    try:
        with client.stream("GET", url, headers=headers) as response:
            response.raise_for_status()
            resumed = offset > 0 and response.status_code == 206
            mode = "ab" if resumed else "wb"
            with part.open(mode) as destination:
                for block in response.iter_bytes(1024 * 1024):
                    if cancel_file and cancel_file.exists():
                        raise SetupFailure(EXIT_CANCELED, "canceled", "download canceled; partial file retained",
                                           partial_bytes=destination.tell())
                    destination.write(block)
                    if destination.tell() > expected["bytes"]:
                        raise SetupFailure(EXIT_INTEGRITY, "download_invalid", "download exceeded expected size")
    except SetupFailure:
        raise
    except (httpx.HTTPError, OSError) as exc:
        raise SetupFailure(EXIT_NETWORK, "network_failed", "model download failed",
                           error_type=type(exc).__name__, partial_bytes=part.stat().st_size if part.exists() else 0) from exc
    return {"resumed": resumed if offset else False, "bytes": part.stat().st_size}


def prepare(root, catalog, name, *, endpoint, import_from=None, cancel_file=None,
            available_override=None, timeout=90.0):
    spec = model_spec(catalog, name)
    target = root / "models" / name
    if target.exists():
        existing = validate_model(target, spec)
        if existing["valid"]:
            output("files_verified", model=name, target=str(target), reused=True,
                   downloaded_bytes=0, validation=existing)
            return EXIT_OK
        raise SetupFailure(EXIT_INTEGRITY, "target_conflict",
                           "existing target is incomplete or corrupt and was not overwritten",
                           target=str(target), validation=existing)

    staging = root / ".staging" / name
    staging.mkdir(parents=True, exist_ok=True)
    already = sum((staging / (file + ".part")).stat().st_size
                  for file in spec["files"] if (staging / (file + ".part")).is_file())
    required = max(0, spec["expected_bytes"] - already) + 64 * 1024 * 1024
    available = shutil.disk_usage(root).free if available_override is None else available_override
    if available < required:
        raise SetupFailure(EXIT_DISK, "disk_insufficient", "insufficient free disk space",
                           required_bytes=required, available_bytes=available)

    transfer = []
    if import_from:
        source_validation = validate_model(import_from, spec)
        if not source_validation["valid"]:
            raise SetupFailure(EXIT_INTEGRITY, "import_invalid", "import source failed validation",
                               validation=source_validation)
        for file, expected in spec["files"].items():
            part = staging / (file + ".part")
            copy_file(import_from / file, part, cancel_file)
            transfer.append({"file": file, "method": "import", "bytes": expected["bytes"]})
    else:
        if not endpoint:
            raise SetupFailure(EXIT_USAGE, "source_required", "download endpoint must be explicit")
        base = endpoint.rstrip("/")
        with httpx.Client(follow_redirects=True, timeout=httpx.Timeout(timeout), trust_env=True) as client:
            for file, expected in spec["files"].items():
                part = staging / (file + ".part")
                if part.is_file() and part.stat().st_size == expected["bytes"] and digest(part) == expected["sha256"]:
                    transfer.append({"file": file, "method": "reused_partial", "bytes": expected["bytes"]})
                    continue
                if part.is_file() and part.stat().st_size == expected["bytes"]:
                    quarantine(part, "hash-mismatch")
                url = f"{base}/{spec['repo_id']}/resolve/{spec['revision']}/{quote(file)}"
                detail = download_file(client, url, part, expected, cancel_file)
                transfer.append({"file": file, "method": "download", **detail})

    completed = staging.with_name(name + ".complete")
    if completed.exists():
        raise SetupFailure(EXIT_INTEGRITY, "staging_conflict", "completed staging path already exists")
    completed.mkdir(parents=True)
    for file in spec["files"]:
        os.replace(staging / (file + ".part"), completed / file)
    try:
        staging.rmdir()
    except OSError:
        pass
    validation = validate_model(completed, spec)
    if not validation["valid"]:
        quarantined = quarantine(completed, "invalid")
        raise SetupFailure(EXIT_INTEGRITY, "integrity_failed", "prepared files failed fixed digest validation",
                           validation=validation, quarantined=quarantined)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(completed, target)
    source = source_record(endpoint, import_from)
    state = {"schema_version": 1, "installed_at": now(), "model": name,
             "repo_id": spec["repo_id"], "revision": spec["revision"],
             "source": source, "validation": validation}
    atomic_json(root / "state" / f"model-{name}.json", state)
    output("files_verified", model=name, target=str(target), reused=False,
           source=source, transfer=transfer, validation=validation)
    return EXIT_OK


def read_ownership(root):
    path = root / "state" / "service-owner.json"
    if not path.is_file():
        return None, path
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SetupFailure(EXIT_OWNERSHIP, "ownership_invalid", "service ownership record is unreadable") from exc
    required = {
        "port": int,
        "instance_token": str,
        "launcher_pid": int,
        "service_pid": int,
        "service_script": str,
    }
    if (not isinstance(record, dict)
            or any(not isinstance(record.get(key), expected) for key, expected in required.items())):
        raise SetupFailure(
            EXIT_OWNERSHIP,
            "ownership_invalid",
            "service ownership record has an unsupported schema",
        )
    return record, path


def health(port, timeout=1.0):
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            response = client.get(f"http://127.0.0.1:{port}/health")
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError):
        return None


def owned_status(root):
    record, path = read_ownership(root)
    if not record:
        return {"state": "not_running", "owned": False}, path
    live = health(record["port"])
    if (live and live.get("instance_token") == record.get("instance_token")
            and live.get("pid") == record.get("service_pid")):
        return {"state": "service_ready", "owned": True, "record": record, "health": live}, path
    return {"state": "service_unavailable", "owned": False, "record": record, "health": live}, path


def status(root):
    detail, _ = owned_status(root)
    state = detail.pop("state")
    ready = bool(detail.get("owned"))
    output(state, ok=ready, code="ok" if ready else state, **detail)
    return EXIT_OK if ready else EXIT_NOT_PREPARED


def process_identity(pid):
    psutil = require_psutil()
    try:
        process = psutil.Process(pid)
        return {"pid": pid, "create_time": process.create_time(), "cmdline": process.cmdline()}
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def terminate_launched_process(process, timeout=10):
    psutil = require_psutil()
    try:
        parent = psutil.Process(process.pid)
        targets = parent.children(recursive=True) + [parent]
    except psutil.NoSuchProcess:
        return {"requested": False, "exited": True, "returncode": process.poll(), "pids": []}
    pids = [candidate.pid for candidate in targets]
    for candidate in reversed(targets):
        try:
            candidate.terminate()
        except psutil.NoSuchProcess:
            pass
    _gone, alive = psutil.wait_procs(targets, timeout=timeout)
    forced = bool(alive)
    for candidate in alive:
        try:
            candidate.kill()
        except psutil.NoSuchProcess:
            pass
    if alive:
        _gone, alive = psutil.wait_procs(alive, timeout=5)
    process.poll()
    return {
        "requested": True,
        "forced": forced,
        "exited": not alive,
        "returncode": process.returncode,
        "pids": pids,
    }


def start(root, catalog, name, port, wait_seconds):
    require_psutil()
    spec = model_spec(catalog, name)
    validation = validate_model(root / "models" / name, spec)
    if not validation["valid"]:
        raise SetupFailure(EXIT_NOT_PREPARED, "not_installed", "model files are not verified", validation=validation)
    current, owner_path = owned_status(root)
    if current.get("owned"):
        record = current.get("record", {})
        if record.get("model") != name or int(record.get("port", -1)) != port:
            raise SetupFailure(EXIT_SERVICE, "service_conflict",
                               "an owned service is already running with a different model or port",
                               running_model=record.get("model"), running_port=record.get("port"),
                               requested_model=name, requested_port=port)
        output("service_ready", already_running=True, **{k: v for k, v in current.items() if k != "state"})
        return EXIT_OK
    if owner_path.exists():
        record = current.get("record", {})
        live_owned = []
        for key in ("service", "launcher"):
            process = assert_owned_process(record, key)
            if process and process.is_running() and process.pid not in live_owned:
                live_owned.append(process.pid)
        if live_owned:
            raise SetupFailure(
                EXIT_OWNERSHIP,
                "ownership_unconfirmed",
                "recorded service process is still running but health ownership could not be confirmed",
                pids=live_owned,
                port=record.get("port"),
            )
        quarantine(owner_path, "stale")
    if not port_available(port):
        raise SetupFailure(EXIT_PORT, "port_unavailable", "requested port is already occupied", port=port)

    token = uuid4().hex
    logs = root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    stdout_path, stderr_path = logs / f"service-{stamp}.jsonl", logs / f"service-{stamp}.stderr.log"
    service_script = Path(__file__).with_name("local_stt_service.py").resolve()
    command = [sys.executable, str(service_script), "--model-dir", str(root / "models" / name),
               "--model-name", spec["service_model"], "--instance-token", token,
               "--host", "127.0.0.1", "--port", str(port)]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    out = stdout_path.open("wb")
    err = stderr_path.open("wb")
    try:
        process = subprocess.Popen(command, stdout=out, stderr=err, cwd=str(Path(__file__).parent),
                                   creationflags=creationflags, start_new_session=os.name != "nt")
    except OSError as exc:
        raise SetupFailure(
            EXIT_SERVICE,
            "service_start_failed",
            "owned service process could not be launched",
            error_type=type(exc).__name__,
            stdout=str(stdout_path),
            stderr=str(stderr_path),
        ) from exc
    finally:
        out.close()
        err.close()
    deadline, live = time.monotonic() + wait_seconds, None
    while time.monotonic() < deadline:
        if process.poll() is not None:
            break
        live = health(port)
        if live and live.get("instance_token") == token:
            break
        time.sleep(0.1)
    if not live or live.get("instance_token") != token:
        cleanup = terminate_launched_process(process)
        raise SetupFailure(EXIT_SERVICE, "service_start_failed", "owned service did not become ready",
                           launcher_pid=process.pid, stdout=str(stdout_path), stderr=str(stderr_path),
                           process_cleanup=cleanup)
    launcher = process_identity(process.pid)
    worker = process_identity(int(live["pid"]))
    record = {"schema_version": 1, "started_at": now(), "model": name, "port": port,
              "instance_token": token, "launcher_pid": process.pid,
              "launcher_create_time": launcher["create_time"] if launcher else None,
              "service_pid": int(live["pid"]),
              "service_create_time": worker["create_time"] if worker else None,
              "service_script": str(service_script), "root": str(root.resolve()),
              "stdout": str(stdout_path), "stderr": str(stderr_path)}
    atomic_json(owner_path, record)
    output("service_ready", owned=True, record=record, health=live)
    return EXIT_OK


def assert_owned_process(record, key):
    psutil = require_psutil()
    pid = int(record[key + "_pid"])
    identity = process_identity(pid)
    if not identity:
        return None
    expected_time = record.get(key + "_create_time")
    if expected_time is not None and abs(identity["create_time"] - expected_time) > 0.01:
        raise SetupFailure(EXIT_OWNERSHIP, "ownership_mismatch", "process creation time no longer matches", pid=pid)
    command = " ".join(identity["cmdline"])
    if record.get("service_script", "").lower() not in command.lower():
        raise SetupFailure(EXIT_OWNERSHIP, "ownership_mismatch", "process command no longer matches", pid=pid)
    return psutil.Process(pid)


def stop(root):
    psutil = require_psutil()
    detail, owner_path = owned_status(root)
    record = detail.get("record")
    if not record:
        output("not_running", already_stopped=True)
        return EXIT_OK
    if not detail.get("owned"):
        raise SetupFailure(EXIT_OWNERSHIP, "ownership_unconfirmed",
                           "service token/PID could not be confirmed; no process was stopped",
                           port=record.get("port"), health=detail.get("health"))
    worker = assert_owned_process(record, "service")
    launcher = assert_owned_process(record, "launcher")
    for process in (worker, launcher):
        if process and process.is_running():
            process.terminate()
            try:
                process.wait(10)
            except psutil.TimeoutExpired:
                process.kill()
                process.wait(5)
    stopped_path = quarantine(owner_path, "stopped")
    output("stopped", owned=True, stopped_record=stopped_path,
           port_free=port_available(int(record["port"])))
    return EXIT_OK


def edit_distance(left, right):
    previous = list(range(len(right) + 1))
    for row, a in enumerate(left, 1):
        current = [row]
        for column, b in enumerate(right, 1):
            current.append(min(current[-1] + 1, previous[column] + 1,
                               previous[column - 1] + (a != b)))
        previous = current
    return previous[-1]


def normalized(text):
    return "".join(ch.casefold() for ch in text if ch.isalnum() or "\u3400" <= ch <= "\u9fff")


NORMALIZATION_DESCRIPTION = (
    "Unicode casefold; retain Unicode alphanumeric characters and CJK Unified Ideographs "
    "U+3400-U+9FFF; remove whitespace and punctuation; do not convert Traditional/Simplified Chinese"
)


def compare_reference(expected, transcript):
    if expected is None:
        return {
            "status": "not_evaluated",
            "reason": "reference_not_provided",
            "quality_assessment": "not_evaluated",
            "normalization": NORMALIZATION_DESCRIPTION,
        }
    reference = normalized(expected)
    hypothesis = normalized(transcript)
    if not reference:
        return {
            "status": "not_evaluable",
            "reason": "normalized_reference_empty",
            "quality_assessment": "not_evaluated",
            "normalization": NORMALIZATION_DESCRIPTION,
            "reference": expected,
            "normalized_reference_characters": 0,
            "normalized_transcript_characters": len(hypothesis),
        }
    distance = edit_distance(reference, hypothesis)
    return {
        "status": "measured",
        "quality_assessment": "not_evaluated",
        "interpretation": "measurement_only_not_a_quality_gate",
        "normalization": NORMALIZATION_DESCRIPTION,
        "reference": expected,
        "normalized_reference_characters": len(reference),
        "normalized_transcript_characters": len(hypothesis),
        "edit_distance": distance,
        "cer": round(distance / len(reference), 4),
    }


def verify_product_path(product_root, wav_path, base_url, model, product_python=None):
    if product_python is None:
        return {
            "status": "failed",
            "reason": "product_python_required",
            "message": "provide the Python interpreter used to run Interview Copilot",
            "bypassed": ["real_device", "capture", "VAD", "UI"],
        }
    if not product_python.is_file():
        return {
            "status": "failed",
            "reason": "product_python_unavailable",
            "message": "the selected product Python interpreter does not exist",
            "bypassed": ["real_device", "capture", "VAD", "UI"],
        }
    probe = Path(__file__).with_name("product_path_probe.py").resolve()
    try:
        completed = subprocess.run(
            [str(product_python), str(probe),
             "--product-root", str(product_root), "--wav", str(wav_path),
             "--base-url", base_url, "--model", model],
            capture_output=True, text=True, timeout=120,
        )
        lines = [line for line in completed.stdout.splitlines() if line.strip()]
        if not lines:
            raise ValueError("product-path probe produced no JSON output")
        result = json.loads(lines[-1])
        if not isinstance(result, dict) or result.get("status") not in {"event_received", "failed"}:
            raise ValueError("product-path probe returned an unsupported result")
        if result["status"] == "event_received" and completed.returncode != 0:
            raise ValueError(
                f"product-path probe reported success with exit code {completed.returncode}"
            )
        if result["status"] == "failed" and completed.returncode == 0:
            raise ValueError("product-path probe reported failure with exit code 0")
        return result
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError) as exc:
        return {
            "status": "failed",
            "reason": "product_probe_failed",
            "error_type": type(exc).__name__,
            "message": str(exc),
            "bypassed": ["real_device", "capture", "VAD", "UI"],
        }


def verify(root, catalog, name, wav_path, expected, product_root=None, product_python=None,
           input_kind="synthetic_audio"):
    detail, _ = owned_status(root)
    if not detail.get("owned"):
        raise SetupFailure(EXIT_SERVICE, "service_unavailable", "owned service is not ready")
    spec = model_spec(catalog, name)
    record = detail["record"]
    try:
        audio_size = wav_path.stat().st_size
    except OSError as exc:
        raise SetupFailure(
            EXIT_SERVICE, "audio_input_unavailable", "verification audio could not be opened",
            wav=str(wav_path), error_type=type(exc).__name__,
        ) from exc
    if audio_size > MAX_AUDIO_BYTES:
        raise SetupFailure(
            EXIT_SERVICE, "audio_input_too_large",
            "verification audio exceeds the local service request limit",
            wav=str(wav_path), actual_bytes=audio_size, max_bytes=MAX_AUDIO_BYTES,
        )
    started = time.monotonic()
    product_path = {"status": "not_run", "reason": "product_root_not_provided"}
    try:
        with wav_path.open("rb") as audio, httpx.Client(timeout=90, trust_env=False) as client:
            response = client.post(f"http://127.0.0.1:{record['port']}/v1/audio/transcriptions",
                                   files={"file": (wav_path.name, audio, "audio/wav")},
                                   data={"model": spec["service_model"], "language": "zh",
                                         "response_format": "verbose_json"})
            response.raise_for_status()
            direct = response.json()
    except OSError as exc:
        raise SetupFailure(
            EXIT_SERVICE, "audio_input_unavailable", "verification audio could not be read",
            wav=str(wav_path), error_type=type(exc).__name__,
        ) from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise SetupFailure(
            EXIT_SERVICE, "service_request_failed", "service transcription request failed",
            error_type=type(exc).__name__,
            service={"request_succeeded": False, "transcript_status": "not_received",
                     "audio_verification": "not_completed",
                     "synthetic_verification": "not_completed"},
            reference_comparison=compare_reference(expected, ""), product_path=product_path,
        ) from exc
    direct_seconds = time.monotonic() - started
    if not isinstance(direct, dict):
        direct = {}
    text_field_present = "text" in direct
    transcript = direct.get("text")
    text_usable = isinstance(transcript, str) and bool(transcript.strip())
    unusable_reason = None
    if not text_field_present:
        unusable_reason = "text_field_missing"
    elif not isinstance(transcript, str):
        unusable_reason = "text_field_not_string"
    elif not transcript.strip():
        unusable_reason = "text_empty"

    verification_status = "completed" if text_usable else "not_completed"
    service = {
        "request_succeeded": True,
        "http_response_accepted": True,
        "transcript_status": "received" if text_usable else "unusable",
        "audio_verification": verification_status,
        "synthetic_verification": (
            verification_status if input_kind == "synthetic_audio" else "not_applicable"
        ),
        "unusable_reason": unusable_reason,
        "direct_seconds": round(direct_seconds, 3),
        "processing_ms": direct.get("processing_ms"),
        "text": transcript if isinstance(transcript, str) else None,
    }
    comparison = compare_reference(expected, transcript if isinstance(transcript, str) else "")
    result = {
        "wav": str(wav_path),
        "input_kind": input_kind,
        "service": service,
        "reference_comparison": comparison,
        "product_path": product_path,
    }
    if not text_usable:
        output("transcription_unusable", ok=False, code="transcription_unusable",
               exit_code=EXIT_SERVICE, model=name, result=result)
        return EXIT_SERVICE

    if product_root:
        product_path = verify_product_path(
            product_root, wav_path, f"http://127.0.0.1:{record['port']}/v1",
            spec["service_model"], product_python,
        )
        result["product_path"] = product_path
        if product_path["status"] != "event_received":
            output("product_path_failed", ok=False, code="product_path_failed",
                   exit_code=EXIT_SERVICE, model=name, result=result)
            return EXIT_SERVICE
        output("product_path_event_received", model=name, result=result)
        return EXIT_OK

    output("service_transcription_completed", model=name, result=result)
    return EXIT_OK


def parser():
    value = argparse.ArgumentParser(description=__doc__)
    value.add_argument("--root", required=True, type=Path)
    value.add_argument("--catalog", type=Path,
                       default=Path(__file__).with_name("model-catalog.json"))
    value.add_argument("--result-file", type=Path)
    value.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    commands = value.add_subparsers(dest="command", required=True)
    for name in ("plan", "check"):
        command = commands.add_parser(name)
        command.add_argument("--model", required=True)
        if name == "check":
            command.add_argument("--port", type=int, default=18770)
            command.add_argument("--available-bytes", type=int, help=argparse.SUPPRESS)
    command = commands.add_parser("prepare")
    command.add_argument("--model", required=True)
    command.add_argument("--endpoint")
    command.add_argument("--import-from", type=Path)
    command.add_argument("--cancel-file", type=Path)
    command.add_argument("--timeout", type=float, default=90)
    command.add_argument("--available-bytes", type=int, help=argparse.SUPPRESS)
    command = commands.add_parser("start")
    command.add_argument("--model", required=True)
    command.add_argument("--port", type=int, default=18770)
    command.add_argument("--wait-seconds", type=float, default=30)
    commands.add_parser("status")
    commands.add_parser("stop")
    command = commands.add_parser("verify")
    command.add_argument("--model", required=True)
    command.add_argument("--wav", required=True, type=Path)
    command.add_argument("--expected")
    command.add_argument("--product-root", type=Path)
    command.add_argument("--product-python", type=Path)
    command.add_argument("--input-kind", choices=("synthetic_audio", "public_audio"),
                         default="synthetic_audio")
    return value


def main():
    global RESULT_FILE
    args = parser().parse_args()
    root = args.root.resolve()
    RESULT_FILE = args.result_file.resolve() if args.result_file else None
    try:
        catalog = load_catalog(args.catalog.resolve())
        if args.device != "cpu":
            raise SetupFailure(EXIT_ENVIRONMENT, "device_unsupported",
                               "this local STT tool currently supports CPU only and will not silently fall back",
                               requested_device=args.device, supported_devices=["cpu"])
        if args.command == "plan":
            plan(root, catalog, args.model); code = EXIT_OK
        elif args.command == "check":
            code = check(root, catalog, args.model, args.port, args.available_bytes)
        elif args.command == "prepare":
            code = prepare(root, catalog, args.model, endpoint=args.endpoint,
                           import_from=args.import_from.resolve() if args.import_from else None,
                           cancel_file=args.cancel_file.resolve() if args.cancel_file else None,
                           available_override=args.available_bytes, timeout=args.timeout)
        elif args.command == "start":
            code = start(root, catalog, args.model, args.port, args.wait_seconds)
        elif args.command == "status":
            code = status(root)
        elif args.command == "stop":
            code = stop(root)
        else:
            code = verify(root, catalog, args.model, args.wav.resolve(), args.expected,
                          args.product_root.resolve() if args.product_root else None,
                          args.product_python.absolute() if args.product_python else None,
                          args.input_kind)
    except SetupFailure as exc:
        output(exc.state, ok=False, code=exc.state, message=exc.message, exit_code=exc.code, **exc.details)
        code = exc.code
    except KeyboardInterrupt:
        output("canceled", ok=False, code="canceled", message="preparation was interrupted by the user",
               exit_code=EXIT_CANCELED)
        code = EXIT_CANCELED
    raise SystemExit(code)


if __name__ == "__main__":
    main()
