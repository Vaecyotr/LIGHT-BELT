# Test suites

Run `.\.python\Scripts\python.exe -m pytest -q` from the repository root.
Media tests use `ffmpeg` to generate samples and `ffprobe` to read their duration.
Both commands must be on PATH. Deployment script tests on Windows use Git Bash.
Add explicit paths for focused checks or `--durations=25` for timing.

| Selection | Coverage |
| --- | --- |
| Default or `--suite production` | Production tests, including fast and unlisted modules |
| `--suite fast` | Small model, configuration, effect and timeline tests |
| `--suite full` | All tests, including maintenance and history |
| `--suite history` | Historical fixtures and Show replay |

Explicit paths bypass selection unless a suite is specified. [suites.json](suites.json)
lists exceptions to the production default. Isolate device, network and storage
tests from the installed system. Host programs come from assets/. The config
Show is an independent CLI fixture.
