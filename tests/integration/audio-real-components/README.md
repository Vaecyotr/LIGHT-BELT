# Real mpv, Wayland, PulseAudio, and D-Bus integration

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
- **Playback lifecycle** through the Host playback adapter, real ffprobe, mpv
  IPC, Weston and PulseAudio. The probe checks preflight rejection, removal of
  a file between preflight and load, pause/seek, repeated replacement, stale
  events, selected embedded/external tracks, silent video and audio-only media.
  The headless case checks PCM before and after pause, audio-to-video
  replacement, silent video timing and paused recovery without a window.
  Run the AV probe again with `LIGHT_BELT_AV_HEADLESS=1` to compare selected
  PCM, video color and Show output over DDP without a compositor. A private Weston desktop
  uses the screenshot protocol to verify a black window during album art playback.
  It reads the stopped player's clock and idle state on a separate connection
  and checks for removal of its PulseAudio sink-input. A sender stop exception
  and a lost mpv stop are injected at their command boundaries.
- **Independent lighting stop control.** A real managed sender emits a red
  DDP frame to an independent UDP receiver on loopback. Injecting mpv stop IPC
  loss reclaims the player while the same sender continues sending new red
  frames. An explicit lights-off command then sends a black frame and stops
  the sender. The test enables only the loopback destination in its profile.
- **Fullscreen window and recovery.** Weston provides 800×600, 960×540 and
  1×1 virtual outputs. The probe reads actual rendered window screenshots and
  verifies that a persistent injected 1×1 report during video retires the old
  process. The Host brings up a fresh idle player. The probe also closes one
  compositor and starts a new session, checks restart with the same session
  identity, and verifies that old players and event readers are gone. It checks
  volume/mute preference after an mpv rebuild.
  Session selection and DRM presence are controlled inputs. View the stage 03
  acceptance record for the GNOME and board-level checks.
- **Audio, picture and lighting together.** Generated WAV/AAC tracks have
  distinct frequency markers and the picture changes from red to blue at
  known positions. Read the selected track from mpv, estimate the actual
  frequency from an independent targeted recording, and check the audio,
  picture and fusion colors in separately received production DDP packets.
  The probe covers external audio, switching to an embedded track, failure
  before and after external preflight, a shifted Matroska sidecar, a sidecar
  ending during video, seek, pause, resume, silent video, audio-only media,
  zero volume and user mute, two controlled phone sources, natural silence,
  and terminating and reopening the actual managed recorder.
- **PA server replacement without disconnecting the old AO.** Two private PA
  services publish sinks with the same names. A Unix socket switch changes
  the server for new clients. The probe checks the old AO can still answer
  mute, the old stream is silent, and the new service has no program stream.
  It then checks the new owned live stream and targeted PCM, as well as the
  most recent user volume and mute. It records recovery and verification
  times separately.

In an isolated run, pass either environment variable to `docker run` before
the image name. Each must exit 1 with the corresponding assertion.

| Environment variable | Suppressed action | Expected assertion |
| --- | --- | --- |
| `-e LIGHT_BELT_SUPPRESS_PLAYBACK_STOP=1` | Media stop with a sender stop exception | `STOP_IDLE_ORACLE` |
| `-e LIGHT_BELT_SUPPRESS_WINDOW_RECOVERY=1` | Reclaiming the old mpv after the injected window fault | `WINDOW_RECOVERY_ORACLE` |

Select only the AV probe with `-e LIGHT_BELT_COMPONENT_ONLY=av`, or only
the private PA server probe with `-e LIGHT_BELT_COMPONENT_ONLY=program-recovery`.
Add one of the following environment options to that invocation. Each
negative control exits 1 at the indicated independent check.

| Selector | Environment option | Suppressed action or substituted input | Expected assertion |
| --- | --- | --- | --- |
| `av` | `-e LIGHT_BELT_AV_NEGATIVE=source` | Substitute the embedded file for the selected external recording | `DDP_EXTERNAL_ORACLE` |
| `av` | `-e LIGHT_BELT_AV_NEGATIVE=stale` | Keep the older file after the player selects the embedded track | `DDP_CURRENT_TRACK_ORACLE` |
| `av` | `-e LIGHT_BELT_AV_NEGATIVE=capture` | Prevent the real recorder from restarting | `CAPTURE_RECOVERY_ORACLE` |
| `av` | `-e LIGHT_BELT_AV_NEGATIVE=output` | Suppress delivery to the loopback DDP receiver | `DDP_EXTERNAL_ORACLE` |
| `program-recovery` | `-e LIGHT_BELT_SUPPRESS_PROGRAM_AO_RELOAD=1` | Suppress the actual mpv AO reload after switching PA | `N10_NEW_SERVER_PCM_ORACLE` |

With the `av` selector, `-e LIGHT_BELT_AV_TIMING=pcm` and
`-e LIGHT_BELT_AV_TIMING=file` measure the two paths in separate continuous
plays. They record offsets from the observed mpv media marker to targeted
PCM arrival and the two DDP colors, with two markers 120 s apart. The
values are local software timing samples. The probe records variation
without applying a product timing limit.

The virtual sinks and software compositor provide no physical speaker,
Bluetooth transport, GNOME/Mutter, GPU driver or HDMI evidence.
The NanoPC-T6 acceptance steps live in
[`docs/current/rk3588-bootstrap.md`](../../../docs/current/rk3588-bootstrap.md).
