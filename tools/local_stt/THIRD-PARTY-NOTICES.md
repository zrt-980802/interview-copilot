# Local STT third-party notice inventory

This is the validated core inventory for the local STT setup tool. It is not a
substitute for a release-time legal review of the exact Windows wheels and
their bundled binaries.

| Component | Validated version | Source | Declared license |
| --- | --- | --- | --- |
| faster-whisper | 1.2.1 | <https://github.com/SYSTRAN/faster-whisper> | MIT |
| CTranslate2 | 4.9.1 | <https://github.com/OpenNMT/CTranslate2> | MIT |
| FastAPI | 0.165.0 | <https://github.com/fastapi/fastapi> | MIT |
| Uvicorn | 0.54.0 | <https://github.com/Kludex/uvicorn> | BSD-3-Clause |
| python-multipart | 0.0.34 | <https://github.com/Kludex/python-multipart> | Apache-2.0 |
| PyAV | 18.1.1 | <https://github.com/PyAV-Org/PyAV> | BSD-3-Clause for PyAV; bundled FFmpeg obligations require separate review |
| httpx | 0.28.1 | <https://github.com/encode/httpx> | BSD-3-Clause |
| psutil | 7.1.3 | <https://github.com/giampaolo/psutil> | BSD-3-Clause |
| NumPy | 2.4.6 | <https://github.com/numpy/numpy> | BSD-3-Clause plus bundled component notices in wheel metadata |

Model notices:

- `Systran/faster-whisper-base` and `Systran/faster-whisper-small` converted
  model cards declare MIT.
- Their upstream `openai/whisper-base` and `openai/whisper-small` model cards
  declare Apache-2.0.
- Distribution should retain both converted-repository attribution and the
  conservative upstream notice.

The setup adapter itself is part of Interview Copilot and is covered by the
repository's Apache-2.0 license. Model-source approval, transitive wheel
inventory, wheel hashes, and exact FFmpeg build obligations remain release
gates.
