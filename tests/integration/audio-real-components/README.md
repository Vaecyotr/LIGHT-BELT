# Real mpv, PulseAudio, and D-Bus integration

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
- **Recovery after a lost loopback load reply.** The command creates a real
  PulseAudio module, then the probe withholds its index from the Host. It checks
  that cleanup removes the orphan, an immediate event does not repeat the load,
  and the same selection recovers with a single verified route and directed
  PCM once the retry deadline expires. Pass `-e LIGHT_BELT_SUPPRESS_ROUTE_RECOVERY=1`
  to `docker run` before the image name to suppress the recovery load and
  check that the route readback assertion fails.
- **BlueZ Agent1 contract over a private D-Bus.** A mock BlueZ service exports
  Adapter1, Device1, and AgentManager1. The production Host Agent uses the
  same `dbus-next` version as `uv.lock`. The probe verifies D-Bus rejection
  of a fresh pairing challenge outside the window for a previously paired
  phone, service authorization for an existing bond, cancellation, and a new
  user-confirmed challenge for the same address. The dependency logs callback
  tracebacks for the expected rejections. The probe asserts the actual D-Bus
  replies and prints `PRIVATE_DBUS_AGENT1_REPAIR_CANCEL_AND_RETRY_PASS`.
- **Profile recovery** with a fault injected at the card/profile command
  boundary, a real attached PulseAudio capture, and a real virtual sink that
  is published only after the fault clears. The probe controls elapsed time to
  exercise the recovery schedule and measures PCM from the recovered sink.

The virtual sinks provide no physical speaker or Bluetooth transport evidence.
The NanoPC-T6 acceptance steps live in
[`docs/current/rk3588-bootstrap.md`](../../../docs/current/rk3588-bootstrap.md).
