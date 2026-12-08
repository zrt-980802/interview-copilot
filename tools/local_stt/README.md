# Local STT setup CLI

This directory contains the version-controlled foundation for preparing and
managing Interview Copilot's isolated local real-time STT service on Windows and macOS.
It is not a graphical installer and it does not download anything during a
status check.

## Boundaries

- Supported runtime targets are Windows x64 and macOS ARM64/x64 with CPython `>=3.11,<3.12`. macOS ARM64 is checked on the local development machine; Intel capture and performance still require hardware acceptance. The pinned macOS binary dependencies require macOS 14 or newer.
- The bootstrap modifies only a selected empty directory or a runtime carrying
  its ownership marker. It never modifies system Python or another project.
- `check-runtime`, `plan`, `check`, and `status` do not access the network.
- Dependency installation and model transfer require an explicit command.
- No default model mirror is configured. Network model preparation requires an
  explicit `--endpoint`; the catalog hashes verify exact files but do not
  independently authenticate that endpoint.
- The service binds only to `127.0.0.1`, owns its process through a random
  instance token and PID metadata, and refuses to stop an unconfirmed process.
- This tool does not change Interview Copilot configuration, recording choices,
  audio devices, or the existing offline-transcription `auto` device setting.

The current dependency pins are reproducibility pins, not a complete hashed
wheel lock. Approved model distribution, wheel hashes, and the bundled FFmpeg
license review remain release gates.

## Files

- `speech_setup_bootstrap.py`: standard-library-only runtime check and explicit
  isolated-venv preparation.
- `speech_setup.py`: JSON CLI for plan, check, prepare/import, start, status,
  stop, and controlled WAV verification.
- `local_stt_service.py`: bounded OpenAI-compatible loopback service.
- `model-catalog.json`: fixed model revisions, file sizes, hashes, licenses, and
  distribution status.
- `requirements-runtime.txt`: exact directly validated runtime dependencies.
- `THIRD-PARTY-NOTICES.md`: validated core notices and remaining legal review.

## First run

Run the bootstrap with a trusted Windows x64 Python 3.11 interpreter. The check
uses only the standard library and does not create the target directory.

```powershell
$python311 = 'C:\path\to\python-3.11.exe'
$tool = '.\tools\local_stt'
$root = Join-Path $env:LOCALAPPDATA 'InterviewCopilot\stt'

& $python311 "$tool\speech_setup_bootstrap.py" check-runtime `
  --venv "$root\venv"
```

Installation occurs only after an explicit online or offline command:

```powershell
# May contact configured Python package indexes.
& $python311 "$tool\speech_setup_bootstrap.py" prepare-runtime `
  --venv "$root\venv" --allow-network

# Never contacts an index; requires a configured local wheel source.
& $python311 "$tool\speech_setup_bootstrap.py" prepare-runtime `
  --venv "$root\venv" --offline
```

Repeating preparation returns `runtime_ready` without invoking pip when all
validated versions are already present.

## Model and service lifecycle

Use the isolated runtime for the main CLI:

```powershell
$sttPython = Join-Path $root 'venv\Scripts\python.exe'

& $sttPython "$tool\speech_setup.py" --root $root plan --model base
& $sttPython "$tool\speech_setup.py" --root $root check --model base --port 18770
```

### macOS commands

Run these commands from the project root using Python 3.11. The selected runtime lives under the ignored `data/` directory; the bootstrap refuses to take over the product `.venv` or another existing environment.

```bash
.venv/bin/python tools/local_stt/speech_setup_bootstrap.py check-runtime --venv data/local-stt-macos/venv
.venv/bin/python tools/local_stt/speech_setup_bootstrap.py prepare-runtime --venv data/local-stt-macos/venv --allow-network
data/local-stt-macos/venv/bin/python tools/local_stt/speech_setup.py --root data/local-stt-macos plan --model base
data/local-stt-macos/venv/bin/python tools/local_stt/speech_setup.py --root data/local-stt-macos check --model base --port 18770
```

Use `--import-from /absolute/path/to/model` on `prepare` for an existing model that matches **all** catalog files, including its README. Import validates hashes and leaves the original untouched. For a download, explicitly provide the endpoint as in the Windows example below. The macOS lifecycle commands are:

```bash
data/local-stt-macos/venv/bin/python tools/local_stt/speech_setup.py --root data/local-stt-macos start --model base --port 18770
data/local-stt-macos/venv/bin/python tools/local_stt/speech_setup.py --root data/local-stt-macos status
data/local-stt-macos/venv/bin/python tools/local_stt/speech_setup.py --root data/local-stt-macos stop
```

For verification, use `verify --model base --wav /path/to/16k-mono.wav --product-root "$PWD" --product-python "$PWD/.venv/bin/python"` after `--root data/local-stt-macos`. These commands leave private product configuration unchanged. Set `stt.url` to `http://127.0.0.1:18770/v1` and `stt.model` to `faster-whisper-base` only when choosing this service. The earlier `tools/local_stt_server.py` macOS entry point still serves port 8760 and its existing weights under `data/whisper-models`; this CLI does not migrate that directory automatically.

Importing an existing model never contacts the network:

```powershell
& $sttPython "$tool\speech_setup.py" --root $root prepare `
  --model base --import-from 'C:\path\to\verified\base'
```

Network preparation has no implicit endpoint. The user must explicitly supply
one after reviewing its source and the plan output:

```powershell
& $sttPython "$tool\speech_setup.py" --root $root prepare `
  --model base --endpoint 'https://explicitly-approved-model-host'
```

The endpoint is a base URL for a Hugging Face-compatible file layout. For each
catalog file the CLI sends a GET request to
`<endpoint>/<repo_id>/resolve/<revision>/<file>`. For example, the `base` model
requests paths below
`<endpoint>/Systran/faster-whisper-base/resolve/ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66/`.
An arbitrary model homepage or direct archive URL does not satisfy this
contract.

Start, inspect, and stop the owned service:

```powershell
& $sttPython "$tool\speech_setup.py" --root $root start --model base --port 18770
& $sttPython "$tool\speech_setup.py" --root $root status
& $sttPython "$tool\speech_setup.py" --root $root stop
```

The CLI defaults to port `18770`; the existing product configuration template
still describes the older `8760` service. To use this service, update only your
private `config.json` (do not overwrite an existing configuration) so the STT
fields match the selected model:

```json
{
  "stt": {
    "url": "http://127.0.0.1:18770/v1",
    "model": "faster-whisper-base",
    "api_key_env": []
  }
}
```

For `--model small`, use `faster-whisper-small`. If you select a different
`--port`, use that same port in `stt.url`.

`verify` distinguishes an unusable transcript, a non-empty service result, an
optional reference measurement, and an optional product-path event. HTTP 200,
non-empty text, or a single CER value is never reported as general speech
quality success. Product-path verification runs under the product's own Python
environment so the isolated STT runtime does not need audio-device packages:

The controlled WAV must be a complete, readable 16 kHz mono PCM16 file.
Product-path verification intentionally rejects another sample rate, channel
layout, sample width, or a truncated file before sending audio to the service.

```powershell
& $sttPython "$tool\speech_setup.py" --root $root verify `
  --model base --wav 'C:\path\to\controlled.wav' `
  --product-root (Get-Location) `
  --product-python '.\venv\Scripts\python.exe'
```

## Stable output contract

Every command prints one JSON object with `schema_version`, `at`, `ok`, `state`,
and `code`. Exit-code families are:

| Exit | Meaning |
| ---: | --- |
| 0 | requested state completed |
| 10 | preparation/action required |
| 11 | integrity or target conflict |
| 12 | network or dependency installation failure |
| 13 | insufficient disk space |
| 14 | canceled; owned partial data may be retained |
| 15 | requested port unavailable |
| 16 | service ownership could not be confirmed |
| 17 | service or product-path failure |
| 18 | unsupported environment or device |

Future UI code should depend only on the documented JSON fields and must not
turn a status query into an automatic install or download.
