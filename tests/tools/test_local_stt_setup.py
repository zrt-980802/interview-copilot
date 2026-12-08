import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import socket
import sys
from types import SimpleNamespace
import threading

import pytest

TOOL_DIR = Path(__file__).resolve().parents[2] / "tools" / "local_stt"
SPEC = importlib.util.spec_from_file_location("local_stt_speech_setup", TOOL_DIR / "speech_setup.py")
assert SPEC and SPEC.loader
setup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup)


CONTENT = b"controlled synthetic model payload"


def catalog():
    return {"schema_version": 1, "models": {"tiny-fixture": {
        "repo_id": "local/tiny", "revision": "fixed-revision", "service_model": "tiny-fixture",
        "converted_card_license": "MIT", "upstream_card_license": "Apache-2.0",
        "expected_bytes": len(CONTENT),
        "files": {"model.bin": {"bytes": len(CONTENT),
                                  "sha256": hashlib.sha256(CONTENT).hexdigest()}},
    }}}


class Handler(BaseHTTPRequestHandler):
    payload = CONTENT
    requests = []

    def log_message(self, *_args):
        pass

    def do_GET(self):
        range_header = self.headers.get("Range")
        self.__class__.requests.append(range_header)
        start = int(range_header.removeprefix("bytes=").removesuffix("-")) if range_header else 0
        body = self.payload[start:]
        self.send_response(206 if range_header else 200)
        self.send_header("Content-Length", str(len(body)))
        if range_header:
            self.send_header("Content-Range", f"bytes {start}-{len(self.payload)-1}/{len(self.payload)}")
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def endpoint():
    Handler.payload, Handler.requests = CONTENT, []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_import_repeat_and_chinese_path(tmp_path, capsys):
    root, source = tmp_path / "中文安装目录", tmp_path / "已有模型"
    source.mkdir()
    (source / "model.bin").write_bytes(CONTENT)
    assert setup.prepare(root, catalog(), "tiny-fixture", endpoint=None, import_from=source) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["state"] == "files_verified" and not first["reused"]
    assert setup.prepare(root, catalog(), "tiny-fixture", endpoint=None, import_from=source) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["reused"] and second["downloaded_bytes"] == 0
    assert (root / "models" / "tiny-fixture" / "model.bin").read_bytes() == CONTENT


def test_corrupt_import_and_existing_target_are_not_overwritten(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "model.bin").write_bytes(b"x" * len(CONTENT))
    with pytest.raises(setup.SetupFailure) as failure:
        setup.prepare(tmp_path / "root", catalog(), "tiny-fixture", endpoint=None, import_from=source)
    assert failure.value.state == "import_invalid"

    target = tmp_path / "root2" / "models" / "tiny-fixture"
    target.mkdir(parents=True)
    original = b"do not overwrite"
    (target / "model.bin").write_bytes(original)
    with pytest.raises(setup.SetupFailure) as failure:
        setup.prepare(tmp_path / "root2", catalog(), "tiny-fixture", endpoint=None, import_from=source)
    assert failure.value.state == "target_conflict"
    assert (target / "model.bin").read_bytes() == original


def test_cancel_retains_partial_and_retry_resumes(tmp_path, endpoint, capsys):
    root = tmp_path / "root"
    staging = root / ".staging" / "tiny-fixture"
    staging.mkdir(parents=True)
    partial = staging / "model.bin.part"
    partial.write_bytes(CONTENT[:8])
    cancel = tmp_path / "cancel"
    cancel.write_text("cancel", encoding="ascii")
    with pytest.raises(setup.SetupFailure) as failure:
        setup.prepare(root, catalog(), "tiny-fixture", endpoint=endpoint, cancel_file=cancel)
    assert failure.value.state == "canceled"
    assert partial.read_bytes() == CONTENT[:8]

    cancel.unlink()
    assert setup.prepare(root, catalog(), "tiny-fixture", endpoint=endpoint, cancel_file=cancel) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "files_verified"
    assert Handler.requests[-1] == "bytes=8-"
    assert (root / "models" / "tiny-fixture" / "model.bin").read_bytes() == CONTENT


def test_network_failure_disk_failure_and_corrupt_download(tmp_path, endpoint):
    with pytest.raises(setup.SetupFailure) as failure:
        setup.prepare(tmp_path / "disk", catalog(), "tiny-fixture", endpoint=endpoint, available_override=0)
    assert failure.value.state == "disk_insufficient"

    unused = socket.socket()
    unused.bind(("127.0.0.1", 0))
    port = unused.getsockname()[1]
    unused.close()
    with pytest.raises(setup.SetupFailure) as failure:
        setup.prepare(tmp_path / "network", catalog(), "tiny-fixture",
                      endpoint=f"http://127.0.0.1:{port}", timeout=0.2)
    assert failure.value.state == "network_failed"

    Handler.payload = b"x" * len(CONTENT)
    with pytest.raises(setup.SetupFailure) as failure:
        setup.prepare(tmp_path / "corrupt", catalog(), "tiny-fixture", endpoint=endpoint)
    assert failure.value.state == "integrity_failed"
    assert not (tmp_path / "corrupt" / "models" / "tiny-fixture").exists()


def test_check_does_not_create_network_client_and_detects_port(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(setup.httpx, "Client", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("network")))
    monkeypatch.setattr(setup, "environment", lambda _root, required, port, _override=None: {
        "supported_windows_x64": True,
        "runtime_ready": True,
        "disk_sufficient": True,
        "required_bytes": required,
        "port": port,
        "port_available": False,
    })
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    try:
        port = listener.getsockname()[1]
        assert setup.check(tmp_path / "root", catalog(), "tiny-fixture", port) == setup.EXIT_PORT
        result = json.loads(capsys.readouterr().out)
        assert result["state"] == "port_unavailable"
        assert result["environment"]["port_available"] is False
        assert result["network_performed"] is False
        assert not (tmp_path / "root").exists()
    finally:
        listener.close()


def test_environment_probe_does_not_create_root(tmp_path):
    root = tmp_path / "not-created"
    result = setup.environment(root, 0, 18770)
    assert result["disk_sufficient"] is True
    assert not root.exists()


@pytest.mark.parametrize(
    ("version", "supported"),
    [((3, 10, 14), False), ((3, 11, 0), True), ((3, 11, 15), True), ((3, 12, 0), False)],
)
def test_environment_enforces_validated_python_range(tmp_path, monkeypatch, version, supported):
    monkeypatch.setattr(setup.sys, "version_info", version)
    monkeypatch.setattr(setup.sys, "platform", "win32")
    monkeypatch.setattr(setup.platform, "machine", lambda: "AMD64")
    result = setup.environment(tmp_path, 0, 18770)
    assert result["python_supported"] is supported
    assert result["supported_windows_x64"] is supported


@pytest.mark.parametrize(("machine", "version", "supported"), [
    ("arm64", (3, 11, 16), True), ("x86_64", (3, 11, 16), True),
    ("arm64", (3, 12, 0), False), ("i386", (3, 11, 16), False),
])
def test_macos_environment_keeps_windows_contract_and_python_boundary(tmp_path, monkeypatch, machine, version, supported):
    monkeypatch.setattr(setup.sys, "version_info", version)
    monkeypatch.setattr(setup.sys, "platform", "darwin")
    monkeypatch.setattr(setup.platform, "machine", lambda: machine)
    result = setup.environment(tmp_path, 0, 18770)
    assert result["supported_macos"] is supported
    assert result["supported_platform"] is supported
    assert result["supported_windows_x64"] is False


class TranscriptionResponse:
    def __init__(self, payload=None, error=False):
        self.payload = payload
        self.error = error

    def raise_for_status(self):
        if self.error:
            raise setup.httpx.HTTPError("controlled HTTP error")

    def json(self):
        return self.payload


class TranscriptionClient:
    def __init__(self, response):
        self.response = response

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def post(self, *_args, **_kwargs):
        return self.response


def arrange_verify(monkeypatch, payload=None, *, error=False):
    monkeypatch.setattr(setup, "owned_status", lambda _root: ({
        "owned": True, "record": {"port": 18770},
    }, None))
    response = TranscriptionResponse(payload, error=error)
    monkeypatch.setattr(setup.httpx, "Client", lambda *_args, **_kwargs: TranscriptionClient(response))


@pytest.mark.parametrize(
    ("payload", "reason"),
    [({"text": ""}, "text_empty"), ({"processing_ms": 1}, "text_field_missing")],
)
def test_verify_rejects_empty_or_missing_transcript(tmp_path, monkeypatch, capsys, payload, reason):
    wav = tmp_path / "synthetic.wav"
    wav.write_bytes(b"known speech fixture")
    arrange_verify(monkeypatch, payload)
    code = setup.verify(tmp_path, catalog(), "tiny-fixture", wav, "参考文本")
    result = json.loads(capsys.readouterr().out)
    assert code == setup.EXIT_SERVICE
    assert result["state"] == "transcription_unusable"
    assert result["ok"] is False
    assert result["result"]["service"]["request_succeeded"] is True
    assert result["result"]["service"]["unusable_reason"] == reason
    assert result["result"]["product_path"]["status"] == "not_run"


def test_verify_reports_http_error_without_claiming_transcription(tmp_path, monkeypatch):
    wav = tmp_path / "synthetic.wav"
    wav.write_bytes(b"known speech fixture")
    arrange_verify(monkeypatch, error=True)
    with pytest.raises(setup.SetupFailure) as failure:
        setup.verify(tmp_path, catalog(), "tiny-fixture", wav, "参考文本")
    assert failure.value.state == "service_request_failed"
    assert failure.value.details["service"]["request_succeeded"] is False
    assert failure.value.details["product_path"]["status"] == "not_run"


def test_verify_rejects_oversized_audio_before_opening_or_requesting(tmp_path, monkeypatch):
    wav = tmp_path / "oversized.wav"
    with wav.open("wb") as fixture:
        fixture.truncate(setup.MAX_AUDIO_BYTES + 1)
    monkeypatch.setattr(setup, "owned_status", lambda _root: ({
        "owned": True, "record": {"port": 18770},
    }, None))
    monkeypatch.setattr(
        setup.httpx, "Client",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("network request attempted")),
    )

    with pytest.raises(setup.SetupFailure) as failure:
        setup.verify(tmp_path, catalog(), "tiny-fixture", wav, None)

    assert failure.value.state == "audio_input_too_large"
    assert failure.value.details["actual_bytes"] == setup.MAX_AUDIO_BYTES + 1
    assert failure.value.details["max_bytes"] == setup.MAX_AUDIO_BYTES


def test_verify_unrelated_text_is_measurement_not_quality_pass(tmp_path, monkeypatch, capsys):
    wav = tmp_path / "synthetic.wav"
    wav.write_bytes(b"known speech fixture")
    arrange_verify(monkeypatch, {"text": "完全无关的回答", "processing_ms": 7})
    code = setup.verify(tmp_path, catalog(), "tiny-fixture", wav, "API Key 不能上传")
    result = json.loads(capsys.readouterr().out)
    assert code == 0
    assert result["state"] == "service_transcription_completed"
    comparison = result["result"]["reference_comparison"]
    assert comparison["status"] == "measured"
    assert comparison["quality_assessment"] == "not_evaluated"
    assert comparison["interpretation"] == "measurement_only_not_a_quality_gate"
    assert comparison["cer"] > 0
    assert result["result"]["product_path"]["status"] == "not_run"


def test_verify_nonempty_without_reference_is_not_quality_evaluated(tmp_path, monkeypatch, capsys):
    wav = tmp_path / "synthetic.wav"
    wav.write_bytes(b"known speech fixture")
    arrange_verify(monkeypatch, {"text": "识别到了文本"})
    assert setup.verify(tmp_path, catalog(), "tiny-fixture", wav, None) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "service_transcription_completed"
    assert result["result"]["service"]["synthetic_verification"] == "completed"
    assert result["result"]["service"]["audio_verification"] == "completed"
    assert result["result"]["reference_comparison"]["status"] == "not_evaluated"


def test_verify_labels_public_audio_without_claiming_synthetic_validation(tmp_path, monkeypatch, capsys):
    wav = tmp_path / "public.wav"
    wav.write_bytes(b"public speech fixture")
    arrange_verify(monkeypatch, {"text": "公开语音"})
    assert setup.verify(
        tmp_path, catalog(), "tiny-fixture", wav, "公开语音",
        input_kind="public_audio",
    ) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["result"]["input_kind"] == "public_audio"
    assert result["result"]["service"]["audio_verification"] == "completed"
    assert result["result"]["service"]["synthetic_verification"] == "not_applicable"


def test_verify_distinguishes_product_path_failure_and_event(tmp_path, monkeypatch, capsys):
    wav = tmp_path / "synthetic.wav"
    wav.write_bytes(b"known speech fixture")
    arrange_verify(monkeypatch, {"text": "服务文本"})
    monkeypatch.setattr(setup, "verify_product_path", lambda *_args: {
        "status": "failed", "reason": "controlled_failure",
    })
    product_python = tmp_path / "python.exe"
    product_python.write_bytes(b"fixture")
    assert setup.verify(
        tmp_path, catalog(), "tiny-fixture", wav, None,
        tmp_path / "product", product_python,
    ) == setup.EXIT_SERVICE
    failed = json.loads(capsys.readouterr().out)
    assert failed["state"] == "product_path_failed"
    assert failed["result"]["service"]["synthetic_verification"] == "completed"
    assert failed["result"]["product_path"]["status"] == "failed"

    monkeypatch.setattr(setup, "verify_product_path", lambda *_args: {
        "status": "event_received", "event_type": "question", "text": "服务文本",
    })
    assert setup.verify(
        tmp_path, catalog(), "tiny-fixture", wav, None,
        tmp_path / "product", product_python,
    ) == 0
    passed = json.loads(capsys.readouterr().out)
    assert passed["state"] == "product_path_event_received"
    assert passed["result"]["product_path"]["status"] == "event_received"


def test_product_path_requires_explicit_product_python(tmp_path):
    result = setup.verify_product_path(
        tmp_path / "product", tmp_path / "audio.wav",
        "http://127.0.0.1:18770/v1", "fixture",
    )
    assert result["status"] == "failed"
    assert result["reason"] == "product_python_required"


@pytest.mark.parametrize(
    ("completed", "expected_reason"),
    [
        (SimpleNamespace(returncode=17, stdout="", stderr=""), "product_probe_failed"),
        (SimpleNamespace(returncode=17, stdout="not-json\n", stderr=""), "product_probe_failed"),
        (SimpleNamespace(
            returncode=17,
            stdout=json.dumps({
                "status": "failed",
                "reason": "product_path_exception",
                "error_type": "wave.Error",
            }) + "\n",
            stderr="",
        ), "product_path_exception"),
    ],
)
def test_product_path_subprocess_failure_results(
    tmp_path, monkeypatch, completed, expected_reason,
):
    product_python = tmp_path / "python.exe"
    product_python.write_bytes(b"controlled fixture")
    monkeypatch.setattr(setup.subprocess, "run", lambda *_args, **_kwargs: completed)

    result = setup.verify_product_path(
        tmp_path / "product", tmp_path / "invalid.wav",
        "http://127.0.0.1:18770/v1", "fixture", product_python,
    )

    assert result["status"] == "failed"
    assert result["reason"] == expected_reason


def test_product_path_rejects_success_json_from_nonzero_process(tmp_path, monkeypatch):
    product_python = tmp_path / "python.exe"
    product_python.write_bytes(b"controlled fixture")
    monkeypatch.setattr(setup.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(
        returncode=17,
        stdout=json.dumps({"status": "event_received", "text": "不应信任"}) + "\n",
        stderr="",
    ))

    result = setup.verify_product_path(
        tmp_path / "product", tmp_path / "audio.wav",
        "http://127.0.0.1:18770/v1", "fixture", product_python,
    )

    assert result["status"] == "failed"
    assert result["reason"] == "product_probe_failed"
    assert result["error_type"] == "ValueError"


def test_product_path_reports_interpreter_launch_failure(tmp_path, monkeypatch):
    product_python = tmp_path / "python.exe"
    product_python.write_bytes(b"controlled fixture")

    def fail_launch(*_args, **_kwargs):
        raise OSError("controlled launch failure")

    monkeypatch.setattr(setup.subprocess, "run", fail_launch)
    result = setup.verify_product_path(
        tmp_path / "product", tmp_path / "audio.wav",
        "http://127.0.0.1:18770/v1", "fixture", product_python,
    )
    assert result["status"] == "failed"
    assert result["reason"] == "product_probe_failed"
    assert result["error_type"] == "OSError"


def test_product_path_accepts_consistent_success_result(tmp_path, monkeypatch):
    product_python = tmp_path / "python.exe"
    product_python.write_bytes(b"controlled fixture")
    expected = {"status": "event_received", "event_type": "question", "text": "合成文本"}
    monkeypatch.setattr(setup.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(
        returncode=0, stdout=json.dumps(expected, ensure_ascii=False) + "\n", stderr="",
    ))

    result = setup.verify_product_path(
        tmp_path / "product", tmp_path / "audio.wav",
        "http://127.0.0.1:18770/v1", "fixture", product_python,
    )
    assert result == expected


def test_network_source_record_does_not_persist_credentials():
    result = setup.source_record(
        "https://user:secret@example.test:8443/private/token?signature=hidden#fragment",
        None,
    )
    assert result == {
        "type": "network_endpoint",
        "scheme": "https",
        "host": "example.test",
        "port": 8443,
    }
    assert "secret" not in json.dumps(result)
    assert "signature" not in json.dumps(result)


@pytest.mark.parametrize(
    ("model_name", "file_name"),
    [
        ("../outside", "model.bin"),
        ("safe-model", "../outside.bin"),
        ("safe-model", "C:\\outside.bin"),
        ("safe-model", "NUL"),
    ],
)
def test_catalog_rejects_unsafe_path_components(tmp_path, model_name, file_name):
    data = catalog()
    spec = data["models"].pop("tiny-fixture")
    spec["files"] = {file_name: next(iter(spec["files"].values()))}
    data["models"][model_name] = spec
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(setup.SetupFailure) as failure:
        setup.load_catalog(path)

    assert failure.value.state == "invalid_catalog"


def test_catalog_rejects_non_object_root(tmp_path):
    path = tmp_path / "catalog.json"
    path.write_text("[]", encoding="utf-8")

    with pytest.raises(setup.SetupFailure) as failure:
        setup.load_catalog(path)

    assert failure.value.state == "invalid_catalog"


def test_prepare_revalidates_catalog_before_creating_paths(tmp_path):
    data = catalog()
    spec = data["models"]["tiny-fixture"]
    spec["files"] = {"../escaped.bin": next(iter(spec["files"].values()))}
    root = tmp_path / "root"

    with pytest.raises(setup.SetupFailure) as failure:
        setup.prepare(root, data, "tiny-fixture", endpoint="https://example.invalid")

    assert failure.value.state == "invalid_catalog"
    assert not root.exists()
    assert not (tmp_path / "escaped.bin").exists()


def test_ownership_record_schema_is_validated(tmp_path):
    path = tmp_path / "state" / "service-owner.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"port": 18770}), encoding="utf-8")
    with pytest.raises(setup.SetupFailure) as failure:
        setup.read_ownership(tmp_path)
    assert failure.value.state == "ownership_invalid"


class FakeProcess:
    def __init__(self, *, wait_side_effect=None, pid=1234):
        self.pid = pid
        self.returncode = None
        self.wait_side_effect = list(wait_side_effect or [1])
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True

    def wait(self, _timeout):
        result = self.wait_side_effect.pop(0)
        if isinstance(result, Exception):
            raise result
        self.returncode = result
        return result


class FakeManagedProcess:
    def __init__(self, pid, children=()):
        self.pid = pid
        self._children = list(children)
        self.terminated = False
        self.killed = False

    def children(self, recursive=False):
        assert recursive
        return self._children

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


def test_failed_launch_cleanup_waits_and_forces_entire_process_tree(monkeypatch):
    child = FakeManagedProcess(2345)
    parent = FakeManagedProcess(1234, [child])
    process = FakeProcess(pid=1234)
    process.poll = lambda: process.returncode
    waits = iter([
        ([parent], [child]),
        ([child], []),
    ])
    fake_psutil = SimpleNamespace(
        Process=lambda pid: parent if pid == 1234 else child,
        NoSuchProcess=type("NoSuchProcess", (Exception,), {}),
        wait_procs=lambda _targets, timeout: next(waits),
    )
    monkeypatch.setattr(setup, "require_psutil", lambda: fake_psutil)
    result = setup.terminate_launched_process(process)
    assert parent.terminated and child.terminated
    assert not parent.killed and child.killed
    assert result["forced"] is True
    assert result["exited"] is True
    assert result["pids"] == [2345, 1234]


def test_start_refuses_to_discard_record_for_live_unhealthy_owned_process(tmp_path, monkeypatch):
    model = tmp_path / "models" / "tiny-fixture"
    model.mkdir(parents=True)
    (model / "model.bin").write_bytes(CONTENT)
    owner = tmp_path / "state" / "service-owner.json"
    owner.parent.mkdir()
    owner.write_text("{}", encoding="utf-8")
    record = {
        "model": "tiny-fixture", "port": 18770, "instance_token": "controlled",
        "launcher_pid": 10, "service_pid": 10, "service_script": "service.py",
    }
    live = SimpleNamespace(pid=10, is_running=lambda: True)
    monkeypatch.setattr(setup, "require_psutil", lambda: object())
    monkeypatch.setattr(setup, "owned_status", lambda _root: ({
        "state": "service_unavailable", "owned": False, "record": record, "health": None,
    }, owner))
    monkeypatch.setattr(setup, "assert_owned_process", lambda _record, _key: live)

    with pytest.raises(setup.SetupFailure) as failure:
        setup.start(tmp_path, catalog(), "tiny-fixture", 18770, 0)
    assert failure.value.state == "ownership_unconfirmed"
    assert owner.exists()
    assert not list(owner.parent.glob("service-owner.json.stale-*"))


def test_start_timeout_confirms_launched_process_exit(tmp_path, monkeypatch):
    model = tmp_path / "models" / "tiny-fixture"
    model.mkdir(parents=True)
    (model / "model.bin").write_bytes(CONTENT)
    process = FakeProcess()
    monkeypatch.setattr(setup, "require_psutil", lambda: object())
    monkeypatch.setattr(setup, "owned_status", lambda root: (
        {"state": "not_running", "owned": False}, root / "state" / "service-owner.json",
    ))
    monkeypatch.setattr(setup, "port_available", lambda _port: True)
    def launch(*_args, **kwargs):
        assert kwargs["start_new_session"] is (setup.os.name != "nt")
        return process

    monkeypatch.setattr(setup.subprocess, "Popen", launch)
    monkeypatch.setattr(setup, "terminate_launched_process", lambda _process: {
        "requested": True, "forced": False, "exited": True, "returncode": 1, "pids": [process.pid],
    })

    with pytest.raises(setup.SetupFailure) as failure:
        setup.start(tmp_path, catalog(), "tiny-fixture", 18770, 0)
    assert failure.value.state == "service_start_failed"
    assert failure.value.details["process_cleanup"]["exited"] is True


def test_verify_cli_preserves_virtualenv_python_symlink(tmp_path, monkeypatch):
    executable = tmp_path / "venv" / "bin" / "python"
    executable.parent.mkdir(parents=True)
    try:
        executable.symlink_to(Path(sys.executable).resolve())
    except OSError:
        pytest.skip("symlinks unavailable")
    monkeypatch.setattr(setup, "load_catalog", lambda _path: catalog())
    observed = []

    def verify(*args):
        observed.append(args[6])
        return 0

    monkeypatch.setattr(setup, "verify", verify)
    monkeypatch.setattr(sys, "argv", ["speech_setup.py", "--root", str(tmp_path), "verify",
                                    "--model", "base", "--wav", str(tmp_path / "test.wav"),
                                    "--product-python", str(executable)])
    with pytest.raises(SystemExit) as exit_result:
        setup.main()
    assert exit_result.value.code == 0
    assert observed == [executable.absolute()]
