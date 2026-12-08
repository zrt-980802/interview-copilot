"""Run a controlled WAV through the product audio-to-question path."""

import argparse
import json
from pathlib import Path
import sys
import time
import wave


EXIT_OK = 0
EXIT_FAILED = 17


def run(product_root, wav_path, base_url, model):
    try:
        sys.path[:0] = [str(product_root), str(product_root / "src")]
        import numpy as np
        from copilot.audio import AudioEngine

        with wave.open(str(wav_path), "rb") as audio:
            if (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) != (16000, 1, 2):
                raise ValueError("product-path probe requires 16 kHz mono PCM16 WAV")
            declared = audio.getnframes()
            raw = audio.readframes(declared)
            actual = len(raw) // 2
            if actual != declared:
                raise ValueError("product-path probe WAV is truncated")
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        events = []
        engine = AudioEngine(
            stt_base_url=base_url,
            stt_model=model,
            status_cb=lambda **event: events.append(event),
            audio_config={"sample_rate": 16000},
        )
        try:
            started = time.monotonic()
            engine._transcribe_segment(samples.tobytes(), 1, engine.generation)
            seconds = time.monotonic() - started
        finally:
            engine.close()
        question = next((event for event in events if event.get("type") == "question"), None)
        if question is None:
            rejected = next((event for event in events if event.get("type") == "stt_rejected"), None)
            return {
                "status": "failed",
                "reason": "transcription_event_not_received",
                "rejected_reason": rejected.get("reason") if rejected else None,
                "seconds": round(seconds, 3),
                "bypassed": ["real_device", "capture", "VAD", "UI"],
            }
        return {
            "status": "event_received",
            "event_type": "question",
            "text": question.get("text"),
            "seconds": round(seconds, 3),
            "bypassed": ["real_device", "capture", "VAD", "UI"],
        }
    except Exception as exc:
        return {
            "status": "failed",
            "reason": "product_path_exception",
            "error_type": type(exc).__name__,
            "message": str(exc),
            "bypassed": ["real_device", "capture", "VAD", "UI"],
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product-root", required=True, type=Path)
    parser.add_argument("--wav", required=True, type=Path)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    args = parser.parse_args()
    result = run(args.product_root.resolve(), args.wav.resolve(), args.base_url, args.model)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    raise SystemExit(EXIT_OK if result["status"] == "event_received" else EXIT_FAILED)


if __name__ == "__main__":
    main()
