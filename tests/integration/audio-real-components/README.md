# Real mpv and PulseAudio program output

Run these commands from the repository root on a host with Docker.

```sh
docker build -t light-belt-audio-integration tests/integration/audio-real-components
docker run --rm --network none --mount "type=bind,source=$PWD,target=/work,readonly" light-belt-audio-integration
```

PowerShell uses `$($PWD.Path)` for the bind mount source. The Ubuntu 22.04
container creates its own PulseAudio server and two virtual sinks. It prints the
installed mpv and PulseAudio versions and uses the Host media observer with a real
mpv process. It plays a generated 440 Hz stereo WAV and validates:

- **Software route** through mpv's current AO, the PulseAudio server cookie,
  the owned sink-input, the selected sink, and mute and volume readback.
- **Directed PCM** with `parec --monitor-stream` on the selected sink's monitor.
  The signal is present on the intended stream, absent on the decoy and during
  gating, and returns after release, AO reload and sink replacement.
- **Competing route detection** with real recording, loopback and playback
  endpoints. Read target-specific and mixed PCM while moving a playback
  endpoint onto the program sink and moving its capture away from the
  BlueZ-named source. A route through another sink's monitor also gates mpv.
- **Live subscription and interruption checks** with a renamed mpv client, a
  real unrelated sink-input volume event arriving inside the observation window,
  client queries, an injected introspection failure, and a real stream move
  while the Host is preparing to release mute.
- **Phone switching** with simulated phone identities and actual PulseAudio
  loopbacks. A rejected request to switch to B preserves A's routed stream,
  its monitor target and directed PCM. A later successful request switches to B.
- **Profile recovery** with a fault injected at the card/profile command
  boundary, a real attached PulseAudio capture, and a real virtual sink that
  is published only after the fault clears. The probe controls elapsed time to
  exercise the recovery schedule and measures PCM from the recovered sink.

The virtual sinks provide no physical speaker or Bluetooth transport evidence.
The NanoPC-T6 acceptance steps live in
[`docs/current/rk3588-bootstrap.md`](../../../docs/current/rk3588-bootstrap.md).
