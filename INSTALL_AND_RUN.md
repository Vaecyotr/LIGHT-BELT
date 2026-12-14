# Install and Run

This file contains only the current LIGHT-BELT workflow. Historical campaign
commands are archived under `docs/history/campaigns/`.

## Windows setup

Run commands from the repository root. Use only the bundled interpreter:

```powershell
& .\scripts\dev\bootstrap_python.ps1
```

Before running Python commands, confirm that the interpreter resolves to
the bundled environment and that the package belongs to this checkout.
A shared Junction may resolve outside this worktree.

```powershell
.\.python\Scripts\python.exe -B -c "import sys, pathlib, light_engine; root=pathlib.Path.cwd().resolve(); exe=pathlib.Path(sys.executable).resolve(); assert any(p.exists() and p.resolve()==exe for p in (root/'.python'/'Scripts'/'python.exe',root/'.python'/'python.exe')); assert pathlib.Path(light_engine.__file__).resolve().is_relative_to(root); print('PROJECT_PYTHON_OK')"
if ($LASTEXITCODE -ne 0) { throw "Invalid project environment" }
.\.python\Scripts\python.exe -m pytest -q
```

## Validate the cabin configuration

The bootstrap validates shared `.python` Junctions without installing or
removing dependencies. Independent environments synchronize the locked `host`
and `dev` extras. Shared-environment repairs require coordination with its
owner; do not use `-Recreate` through a worktree Junction.

```powershell
.\.python\Scripts\python.exe -m light_engine `
  --config config/profiles/rk3588-host-service.yaml `
  validate-show --show config/shows/energy-wakeup.yaml

.\.python\Scripts\python.exe -m light_engine `
  --config config/profiles/rk3588-host-service.yaml `
  inspect-topology --show config/shows/energy-wakeup.yaml
```

These commands validate software configuration only. They do not prove
physical output or hardware timing.

## RK3588 live audio input

`config/profiles/rk3588-host-service.yaml` selects
`system.audio.source.kind: wled_audio_sync_v2`. It inherits multicast group
`239.0.0.1`, UDP port `11988`, interface `0.0.0.0`, and a 250 ms stale timeout
from `config/system.yaml`. In standalone Engine runs a loaded audio file
takes priority over live input. A stale WLED source stops providing new
observations. It does not switch to synthetic music.

On the managed Host, `/control/analysis` selects automatic analysis of the
routed phone or program audio, or microphone input from the configured
WLED sender (`LIGHT_BELT_MIC_SENDER`). Select lighting intent separately.
Verify multicast routing and sender settings when commissioning microphone
input. Installation and DDP output do not require a microphone. See the
[WLED Audio Sync V2 input contract](docs/reference/wled-audio-sync-v2.md).

## Develop without hardware

```powershell
.\.python\Scripts\python.exe -m light_engine `
  --config config/profiles/windows-development.yaml demo

.\.python\Scripts\python.exe -m light_engine benchmark `
  --effect video_audio_fusion --frames 1800
```

Memory and fake modes are **NOT HARDWARE VERIFIED** and never count as physical
acceptance. For current installation, follow the
[RK3588 bootstrap guide](docs/current/rk3588-bootstrap.md). The
[custom-firmware maintenance guide](docs/current/cabin-lighting-v3-operator-guide.md)
and [ESP32 commissioning guide](docs/current/esp32-windows-commissioning.md)
cover separate maintenance work. The managed Host accepts only DDP. The
internal effect registry and authored parameters are listed in the
[effect reference](docs/reference/effect-reference.md); the APP effect facade
remains compatibility-frozen.
