import asyncio
import importlib.util
import io
from pathlib import Path
import sys
import threading
from types import ModuleType, SimpleNamespace
from unittest.mock import patch
import wave

import httpx
import pytest
from fastapi import HTTPException


TOOL_DIR = Path(__file__).resolve().parents[2] / "tools" / "local_stt"

ORIGINAL_FASTER_WHISPER = sys.modules.get("faster_whisper")
ORIGINAL_PSUTIL = sys.modules.get("psutil")


def load_service():
    faster_whisper = ModuleType("faster_whisper")
    faster_whisper.WhisperModel = object
    psutil = ModuleType("psutil")
    psutil.Process = lambda: SimpleNamespace(
        memory_info=lambda: SimpleNamespace(rss=0, peak_wset=0)
    )
    with patch.dict(sys.modules, {"faster_whisper": faster_whisper, "psutil": psutil}):
        spec = importlib.util.spec_from_file_location(
            "local_stt_service", TOOL_DIR / "local_stt_service.py"
        )
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


service = load_service()


def wav_bytes(*, seconds=1.0, rate=16000, channels=1, width=2):
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(channels)
        audio.setsampwidth(width)
        audio.setframerate(rate)
        audio.writeframes(b"\0" * int(seconds * rate * channels * width))
    return output.getvalue()


def app_for(model=None, *, max_bytes=4 * 1024 * 1024, max_seconds=30, queue_timeout=0.1):
    return service.create_app(
        model or ImmediateModel(), model_name="fixture-model", token="fixture-token",
        load_ms=1.0, max_bytes=max_bytes, max_seconds=max_seconds,
        queue_timeout=queue_timeout,
    )


async def post(app, content, *, model="fixture-model", response_format="json"):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(
            "/v1/audio/transcriptions",
            files={"file": ("fixture.wav", content, "audio/wav")},
            data={"model": model, "language": "zh", "response_format": response_format},
        )


class ImmediateModel:
    def transcribe(self, *_args, **_kwargs):
        segment = SimpleNamespace(
            start=0.0, end=1.0, text=" synthetic transcript ", avg_logprob=-0.1,
            no_speech_prob=0.0, compression_ratio=1.0,
        )
        return iter([segment]), SimpleNamespace(language="zh", duration=1.0)


class BlockingModel:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def transcribe(self, *_args, **_kwargs):
        def segments():
            self.entered.set()
            if not self.release.wait(2):
                raise TimeoutError("test did not release blocking transcription")
            yield SimpleNamespace(
                start=0.0, end=1.0, text=" done ", avg_logprob=-0.1,
                no_speech_prob=0.0, compression_ratio=1.0,
            )

        return segments(), SimpleNamespace(language="zh", duration=1.0)


def test_dependency_stubs_do_not_pollute_sys_modules():
    assert sys.modules.get("faster_whisper") is ORIGINAL_FASTER_WHISPER
    assert sys.modules.get("psutil") is ORIGINAL_PSUTIL


def test_wav_inspection_accepts_only_complete_bounded_pcm16():
    assert service.inspect_wav(wav_bytes(), 30) == 1.0

    with pytest.raises(HTTPException) as wrong_format:
        service.inspect_wav(wav_bytes(rate=8000), 30)
    assert wrong_format.value.status_code == 400
    assert wrong_format.value.detail["code"] == "unsupported_audio"

    content = wav_bytes()
    with pytest.raises(HTTPException) as truncated:
        service.inspect_wav(content[:-2], 30)
    assert truncated.value.status_code == 400
    assert truncated.value.detail["code"] == "unsupported_audio"

    with pytest.raises(HTTPException) as too_long:
        service.inspect_wav(wav_bytes(seconds=31), 30)
    assert too_long.value.status_code == 413
    assert too_long.value.detail["code"] == "audio_too_long"

    with pytest.raises(HTTPException) as empty:
        service.inspect_wav(wav_bytes(seconds=0), 30)
    assert empty.value.status_code == 400
    assert empty.value.detail["code"] == "unsupported_audio"


def test_api_rejects_wrong_model():
    response = asyncio.run(post(app_for(), wav_bytes(), model="not-loaded"))
    assert response.status_code == 404
    assert response.json()["detail"] == {"code": "model_not_loaded", "model": "not-loaded"}


@pytest.mark.parametrize("content", [b"not a wav", wav_bytes(seconds=0)])
def test_api_rejects_invalid_or_empty_wav(content):
    response = asyncio.run(post(app_for(), content))
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "unsupported_audio"


def test_api_rejects_request_larger_than_bound():
    response = asyncio.run(post(app_for(max_bytes=64), b"x" * 65))
    assert response.status_code == 413
    assert response.json()["detail"] == {"code": "request_too_large", "max_bytes": 64}


def test_api_rejects_audio_longer_than_bound():
    response = asyncio.run(post(app_for(max_seconds=0.5), wav_bytes(seconds=1)))
    assert response.status_code == 413
    assert response.json()["detail"] == {"code": "audio_too_long", "max_seconds": 0.5}


def test_api_returns_busy_when_single_transcription_slot_is_occupied():
    model = BlockingModel()
    app = app_for(model, queue_timeout=0.02)

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            request = {
                "files": {"file": ("fixture.wav", wav_bytes(), "audio/wav")},
                "data": {"model": "fixture-model", "language": "zh"},
            }
            first = asyncio.create_task(client.post("/v1/audio/transcriptions", **request))
            try:
                entered = await asyncio.to_thread(model.entered.wait, 1)
                assert entered, "first transcription did not occupy the service slot"
                second = await client.post("/v1/audio/transcriptions", **request)
                assert second.status_code == 503
                assert second.json()["detail"]["code"] == "busy"
            finally:
                model.release.set()
            assert (await first).status_code == 200

    asyncio.run(scenario())
