# LIGHT-BELT 1108 media integration probe

The probe starts the production Host application with `ENGINE_ADAPTER=real`,
discovers generated media through the ordinary `assets/` loader, authenticates
through the existing pairing endpoint, and controls playback through the
existing HTTP API. It uses mpv IPC, PulseAudio, a headless Weston session, and
the production nine-node profile with loopback addresses.

The generated MP4 has two audio streams. The second stream is marked default
and carries a 440 Hz tone followed by silence. The first stream carries a
different continuous tone. The probe deliberately selects that wrong stream
as a negative control and checks that the 440 Hz PCM rule rejects it. Video
changes from red to blue. A separate silent video is paired with an external
660 Hz WAV. DDP receivers bind one loopback address per production node so
each datagram's RGB byte count can be checked against the configured pixel
count.

The probe checks selected embedded and external audio tracks, the mpv window,
Host and mpv process identity, sink-input PCM recorded with `parec
--monitor-stream`, the RT5616-named sink monitor, per-node DDP lengths,
video-derived colors, audio-derived brightness, and playback
seek/pause/resume/stop/switch/replay/restart behavior. Negative checks select
the wrong embedded stream, move the mpv sink-input to a decoy sink, mute it
through the Host API, remove Show analysis inputs, suppress WLED Audio Sync V2
packets, and alter one temporary strip length. Each check reports the observed
PCM or DDP values at the relevant boundary.

Run from the maintenance worktree in PowerShell with the Jammy WSL distro,
mpv, FFmpeg, Weston, PulseAudio utilities, and a Linux Python 3.11 environment
with the project's Host dependencies.

```powershell
& .\tests\integration\maintenance-1108\run-jammy.ps1
```

The PowerShell entry saves its output to
`tmp/maintenance-1108-av/jammy-current.log` and returns the probe's exit code.
The Bash wrapper creates its own private mount, network, and PID namespaces,
then binds the repository read-only. Generated media and test profiles stay in
the wrapper's temporary project copy.

To check the original playback failure, run against the baseline snapshot.
Create the snapshot from the verified GitHub commit if it is absent.

```powershell
$evidence = 'tmp/maintenance-1108-av'
$baseline = Join-Path $evidence 'source-head'
if (!(Test-Path -LiteralPath $baseline)) {
    New-Item -ItemType Directory -Force -Path $evidence | Out-Null
    $archive = Join-Path $evidence 'source-head.zip'
    git archive --format=zip --output=$archive 178cd5bd9261acb36f4925601d5aea4f34d609fa
    if ($LASTEXITCODE -ne 0) { throw 'Cannot archive the 1108 baseline' }
    Expand-Archive -LiteralPath $archive -DestinationPath $baseline
}
& .\tests\integration\maintenance-1108\run-jammy.ps1 -Baseline
```

To use another compatible Jammy Python environment, pass its path with
`-Python /path/to/python`.

The PulseAudio sinks are software null sinks named `rt5616` and `decoy`. They
verify decoded PCM routing and stream mute behavior. This environment does not
contain the NanoPC-T6 RT5616 codec, speakers, physical display, or WLED
controllers, so those device outcomes remain **NOT HARDWARE VERIFIED**.

## Round-two acceptance

Run the same wrapper with the PowerShell -Round2 switch. The probe uses a separate log directory and exercises mismatched analysis and playback tracks, paused and repeated seeks, a 30-minute 8 kHz soundtrack, exact source replacement, failed FFmpeg startup, and PulseAudio restart during playback. The local sink and loopback DDP setup are still virtual. The separate idle probe and the physical acceptance procedure are documented in [the RT5616 field runbook](../../../docs/current/maintenance-1108-round2-physical-audio.md).

Set LIGHT_BELT_PROBE_ANONYMOUS=1 inside Jammy to run either probe through the production HTTP API without pairing or an Authorization header. From PowerShell:

~~~powershell
$repo = '/mnt/a/BaiduNetdiskDownload/LIGHT-BELT/.agent-worktrees/light-belt-maintenance-1108'
wsl.exe -d LightBelt-Audio-Jammy-20261129 -u root -- env LIGHT_BELT_PROBE_ANONYMOUS=1 bash `
    "$repo/tests/integration/maintenance-1108/run-isolated.sh" "$repo" "$repo" --round2
~~~
