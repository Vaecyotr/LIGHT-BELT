# LIGHT-BELT development status

## Implemented

The [Host service](../systemd/user/light-belt-host.service) runs the media
player and manages lighting on the cabin computer. The [production template](../config/profiles/rk3588-host-service.yaml)
owns strip lengths and physical directions. The Host refreshes destinations
through Avahi. A missing address disables that route. HTTP management
reports power and brightness separately from DDP submission.

- **Playback and output.** [Media observation](../light_engine/media/media_observer.py)
  runs independently of rendering. [Managed lighting](../light_engine/managed.py)
  publishes the latest complete frame to one sender. Content identity, off
  and route ownership still govern output when analysis is late. See the
  [failure and recovery cases](acceptance/realtime-runtime-recovery.md).
- **Video.** The selected video stream, color conversion and spatial edge
  sampling feed the renderer. A paused redraw can refresh color without
  advancing motion. See [video evidence and decoding costs](acceptance/video-color-system-1204.md).
- **Audio and motion.** The Host arbitrates the audible Bluetooth phone
  and routes program audio. File, PCM and WLED observations have distinct
  sources and validity intervals. The [audio and motion contract](acceptance/e1-a-r-audio-motion-contract.md)
  covers event delivery, local phase and history. Late publications from
  replaced sources must not overwrite new observations. Each cue tracks
  its own sampling progress.
- **Control.** The [APP V1 facade](reference/host-api-v1.md) and
  [Host controls](reference/host-control-api.md) remain available after
  retirement of the web client. The trusted cabin network is the access
  boundary for anonymous business REST. Legacy pairing and refresh remain
  available. WebSocket subscriptions require a single-use ticket. Lighting
  intent versions protect recovery from off independently of login.

## Verification still needed

**NOT HARDWARE VERIFIED** for integrated operation. The
[confirmed single-strip demonstration](../config/acceptance/single-strip-live-showcase-v1/README.md)
covers only the 60-second internal-clock program on `strip_31` at `178cd5b`.
It establishes neither whole-cabin synchronization nor sustained throughput.

1. Close outstanding audio and motion regression coverage with known
   sample times, source replacement, paused redraws and overlapping cues.
   Check performance of dense effects and video seeking on the target.
2. Follow [H1–H6](current/rk3588-unified-acceptance.md) on the approved
   release. Record the actual image, APP build, media, controller versions
   and effective profile. Observe speaker output, selected analysis source,
   display recovery, network delivery and visible light separately.
3. Verify real update and rollback, content rights and
   [distribution evidence](compliance/TARGET_EVIDENCE.md) before release.
   A software test result or an accepted command cannot close these items.

## Open delivery and engineering issues

[Requirements 8–54](../feature_gap_08-54.md) retain the original wording,
delivery responsibilities and unresolved acceptance criteria. Requirements
51 and 52 remain undelivered. Dedicated local display and integration
behavior still require a vendor contract and end-to-end evidence.

The exported `attack` and `release` units for `audio_pulse` and `bass_pulse`
say seconds. [AttackReleaseEnvelope](../light_engine/util/__init__.py)
uses a coefficient scaled by elapsed time, so a larger value speeds up
the response until saturation. Resolve the metadata and compatibility
question separately before changing the interpretation of existing Shows.

## Next direction, pending authorization

[Lighting selection](../host_services/engine_adapter.py) currently chooses
a Show under `follow` when the program has applicable YAML. Otherwise a
routed phone can supply Music, or lighting can be idle. Independent Music
defaults to `audio_pulse`. Playing a video alone does not establish a
running combination of video and music effects.

Auto Atmosphere is a research direction for that gap. The proposed
experience uses the existing effects for continuous backgrounds and local
events. Evaluate video-only, audio-only, loss of either input, pause, seek,
replacement, explicit off and manual control through the normal Host entry.
There is no complete Auto lifecycle or approved public Auto API. New effects,
changes to Show semantics, switching the [redesign candidate](acceptance/energy-wakeup-redesign.md)
into production and field deployment each need their own authorization.
