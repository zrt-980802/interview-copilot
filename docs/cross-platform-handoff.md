# Cross-platform development handoff

This document describes the Windows repository as a synchronization reference for a macOS implementation. It does not claim that the current application runs on macOS, or that another implementation already conforms to these contracts. Use a specific commit when comparing versions; `main` and development branches may differ.

## Runtime and platform boundaries

The current entry point is `server.py`, backed by `copilot/`, `src/interview_copilot/`, and `static/`. The legacy audio module `copilot/audio.py` imports PyAudioWPatch and uses Windows WASAPI. The `audio` extra installs PyAudioWPatch only on Windows, but that conditional dependency alone does not make the entry point portable. Windows launch scripts, device enumeration, loopback capture, and Windows-protected provider keys also need platform-specific implementations or alternatives.

`src/interview_copilot/audio/interfaces.py` defines the intended `AudioSource` protocol. A source has an ID, sample rate, channels and lifecycle state. `start()` enters `RUNNING`; `read(timeout)` returns a `PCMChunk` or `None` on a healthy timeout; `stop()` ends capture and `close()` releases resources. A `PCMChunk` carries source ID, rate, channels, timezone-aware capture time and bytes. This protocol is an integration boundary, not proof that the current legacy capture path is already interchangeable. Verify the actual wiring before replacing it.

Keep microphone and system audio as distinct sources. macOS capture permissions, system-audio capture method, device changes, sample formats and lifecycle must be implemented and tested on supported macOS versions and hardware. Do not assume WASAPI behavior or Windows device identifiers transfer.

## Behavior to synchronize

- The browser workspace and HTTP/SSE behavior are implemented in `server.py`, `static/`, and the service modules. Preserve externally visible behavior with contract tests before diverging UI or backend implementations. The v2 event envelope is defined in `src/interview_copilot/domain/events.py`; legacy SSE events also exist, so do not assume all current events use that envelope.
- Session history, recordings and exports are local. See [history](history-review.md) and [recordings](session-recordings.md). Ended-session ZIP export defaults to no audio and only associates recording data when session identity evidence matches. Exported content may still contain private interview material.
- Current new recording settings enable recording and automatic post-session transcription, with `large-v3` and device `auto`; existing saved choices take precedence. Local transcription needs separately prepared model weights and does not download them. Keep these current defaults distinct from any proposed product change.
- Real-time STT uses an OpenAI-compatible endpoint. The optional [local STT CLI](../tools/local_stt/README.md) is validated for Windows x64 and Python 3.11; its runtime bootstrap, process handling and paths must not be assumed to work on macOS. No model or STT server is included or automatically prepared by the main application.
- Answer-provider requests can leave the computer. Local configuration, keys, recordings, transcripts, history and imported documents must not be committed or transferred as part of source synchronization. Provider credential storage needs a macOS-specific design; do not copy Windows encrypted credentials.

## Synchronization and acceptance

1. Agree on a source commit and compare changes in shared UI, APIs, persistence, settings and tests. Preserve platform-specific adapters and document intentional differences.
2. Run the shared automated tests in each platform's supported environment. Add contract tests for changed behavior, plus platform tests for permissions, input and loopback devices, disconnect/reconnect, shutdown and recording integrity.
3. On a real Mac, verify first run, microphone and system audio separately and together, real STT, answer provider, session recording, history and export. Record OS version, architecture, devices and permissions; synthetic audio and successful page startup do not establish device acceptance.
4. Verify migration and privacy with synthetic data. Do not overwrite existing settings, credentials or recordings while testing. Document unsupported capabilities and model provenance before describing a macOS release as ready.

The project currently has no verified macOS build, packaged installer, or cross-platform compatibility guarantee. Coordinate any change to shared contracts and defaults between implementations before release.
