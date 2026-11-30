"""Bounded, loopback-only OpenAI-compatible local STT service."""

import argparse
import asyncio
from contextlib import asynccontextmanager
import io
import json
import os
from pathlib import Path
import time
import wave

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from faster_whisper import WhisperModel
import psutil
import uvicorn


def emit(event, **values):
    """Structured service metrics intentionally exclude audio and transcript text."""
    print(json.dumps({"event": event, **values}, ensure_ascii=False), flush=True)


def memory():
    info = psutil.Process().memory_info()
    return {"rss_bytes": info.rss, "peak_working_set_bytes": getattr(info, "peak_wset", None)}


def inspect_wav(content, max_seconds):
    try:
        with wave.open(io.BytesIO(content), "rb") as audio:
            rate = audio.getframerate()
            channels = audio.getnchannels()
            width = audio.getsampwidth()
            declared = audio.getnframes()
            frames = audio.readframes(declared)
            actual = len(frames) // max(1, channels * width)
    except (wave.Error, EOFError, ZeroDivisionError) as exc:
        raise HTTPException(400, detail={"code": "unsupported_audio", "message": "invalid WAV"}) from exc
    if (rate, channels, width) != (16000, 1, 2):
        raise HTTPException(400, detail={"code": "unsupported_audio", "message": "expected 16 kHz mono PCM16 WAV"})
    if actual != declared:
        raise HTTPException(400, detail={"code": "unsupported_audio", "message": "truncated WAV data"})
    if actual == 0:
        raise HTTPException(400, detail={"code": "unsupported_audio", "message": "WAV contains no audio frames"})
    seconds = actual / rate
    if seconds > max_seconds:
        raise HTTPException(413, detail={"code": "audio_too_long", "max_seconds": max_seconds})
    return seconds


def create_app(model, *, model_name, token, load_ms, max_bytes, max_seconds, queue_timeout):
    gate = asyncio.Semaphore(1)

    @asynccontextmanager
    async def lifespan(_app):
        emit("ready", model=model_name, device="cpu", compute_type="int8", load_ms=load_ms,
             pid=os.getpid(), **memory())
        yield

    app = FastAPI(lifespan=lifespan)

    @app.get("/health")
    async def health():
        return {"ready": True, "model": model_name, "device": "cpu", "compute_type": "int8",
                "load_ms": load_ms, "pid": os.getpid(), "instance_token": token, **memory()}

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": model_name, "object": "model"}]}

    @app.post("/v1/audio/transcriptions")
    async def transcriptions(
        file: UploadFile = File(...),
        requested_model: str = Form(alias="model"),
        language: str = Form(default="zh"),
        prompt: str = Form(default=""),
        response_format: str = Form(default="json"),
    ):
        if requested_model not in {model_name, "whisper-1"}:
            raise HTTPException(404, detail={"code": "model_not_loaded", "model": requested_model})
        content = await file.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise HTTPException(413, detail={"code": "request_too_large", "max_bytes": max_bytes})
        seconds = inspect_wav(content, max_seconds)
        try:
            await asyncio.wait_for(gate.acquire(), timeout=queue_timeout)
        except TimeoutError as exc:
            raise HTTPException(503, detail={"code": "busy", "message": "transcription queue timeout"}) from exc
        started = time.monotonic()
        try:
            def recognize():
                iterator, info = model.transcribe(
                    io.BytesIO(content), language=language or None, initial_prompt=prompt or None,
                    beam_size=1, condition_on_previous_text=False, vad_filter=False,
                )
                segments = list(iterator)
                text = "".join(segment.text for segment in segments).strip()
                public = [{"start": s.start, "end": s.end, "text": s.text,
                           "avg_logprob": s.avg_logprob, "no_speech_prob": s.no_speech_prob,
                           "compression_ratio": s.compression_ratio} for s in segments]
                return text, public, info

            text, segments, info = await asyncio.to_thread(recognize)
        except HTTPException:
            raise
        except Exception as exc:
            emit("request_error", code="internal_error", error_type=type(exc).__name__)
            raise HTTPException(500, detail={"code": "internal_error"}) from exc
        finally:
            gate.release()
        elapsed_ms = round((time.monotonic() - started) * 1000, 3)
        emit("transcription", audio_seconds=round(seconds, 3), processing_ms=elapsed_ms,
             text_chars=len(text), segments=len(segments), **memory())
        if response_format == "verbose_json":
            return {"text": text, "language": info.language, "duration": info.duration,
                    "segments": segments, "processing_ms": elapsed_ms}
        return {"text": text}

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", required=True, type=Path)
    parser.add_argument("--model-name", required=True)
    parser.add_argument("--instance-token", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--max-bytes", type=int, default=4 * 1024 * 1024)
    parser.add_argument("--max-seconds", type=float, default=30.0)
    parser.add_argument("--queue-timeout", type=float, default=5.0)
    args = parser.parse_args()
    if args.host != "127.0.0.1":
        raise SystemExit("local STT service only accepts 127.0.0.1")
    required = ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt")
    missing = [name for name in required if not (args.model_dir / name).is_file()]
    if missing:
        emit("startup_error", code="model_missing", missing=missing)
        raise SystemExit(10)
    emit("loading", model=args.model_name, device="cpu", compute_type="int8")
    started = time.monotonic()
    try:
        model = WhisperModel(str(args.model_dir), device="cpu", compute_type="int8", local_files_only=True)
    except Exception as exc:
        emit("startup_error", code="model_load_failed", error_type=type(exc).__name__)
        raise SystemExit(11) from exc
    load_ms = round((time.monotonic() - started) * 1000, 3)
    app = create_app(model, model_name=args.model_name, token=args.instance_token, load_ms=load_ms,
                     max_bytes=args.max_bytes, max_seconds=args.max_seconds,
                     queue_timeout=args.queue_timeout)
    uvicorn.run(app, host=args.host, port=args.port, access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
