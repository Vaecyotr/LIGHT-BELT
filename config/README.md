# LIGHT-BELT configuration

For an installed cabin, change the [WLED template](profiles/rk3588-host-service.yaml)
to change the layout. To select a program, use [Host discovery and overrides](#host-discovery-and-overrides).
Editing a test Show or a generated address file does not select a production program.

## Loading and precedence

[Config](../light_engine/config/__init__.py) reads the following files in order
from the chosen configuration directory, skipping missing files. It validates
the merged result after applying the optional profile.

1. [system.yaml](system.yaml) provides timing, analysis, logging and output calibration.
2. [layout.yaml](layout.yaml) provides the demonstration zones, strips, mappings and virtual paths.
3. [effects.yaml](effects.yaml) supplies defaults read by individual effects.
4. [outputs.yaml](outputs.yaml) selects output backends and their transport settings.

With no argument, Config uses `LIGHT_ENGINE_CONFIG_DIR` or the repository's
`config/` directory. An explicit directory takes precedence. An existing file
passed as `--config` is an overlay. Its grandparent supplies the four defaults,
so keep a profile one level below that directory. For example,
`config/profiles/windows-development.yaml` inherits from `config/`.
A nonexistent path does not select a profile. Standalone `Config(path)`
instances load independently. `Config.get_instance(path)` replaces the
shared instance, and a subsequent call without a path reuses it.

Mappings merge recursively. Each supplied scalar or list replaces the
previous value in full. The production profile replaces the demonstration
strips and clears zones and virtual paths. Its audio source overrides the
kind while inheriting multicast settings from system.yaml.
[Audio Sync input](../docs/reference/wled-audio-sync-v2.md) and DDP output
operate independently.

### Effects and output

- The [output factory](../light_engine/outputs/__init__.py) uses
  `outputs.enabled` to select backends. For a discard sink use
  `enabled: ["null"]` on a compatible software layout. An unquoted YAML
  null is not a backend name. The nested transport sections supply settings.
  Validation still checks fields such as the DDP port and UDP v3 presentation
  mode. A physical node's own `enabled` flag controls that destination.
- [Engine](../light_engine/engine/__init__.py) passes global brightness and
  gamma to [OutputTransform](../light_engine/outputs/transform.py) once.
  The base values are 0.85 and 2.2. The WLED template overrides them with
  0.65 and 1.3. A breath cue can override `min_brightness`, then
  `effects.breath.min_brightness` takes precedence over
  `system.smoothing.min_brightness`. This minimum is local to breath.
  Black remains available to other effects and safe output.
- Set the calm period in Show `effect.params.period`. The renderer uses
  12 seconds if the parameter is absent. For the demo rotation, set
  `effects.demo.effects`. See [Show v2 authoring](../docs/current/show-v2-authoring.md).
- The [terminal simulator](../light_engine/simulator/__init__.py) uses
  `width` to sample digital rows and `show_debug` to display statistics,
  including FPS. The output factory creates a frame buffer for this view.
- [Program capture](../scripts/acceptance/render_program.py) records the
  entire merged dictionary as `effective_config`. [Replay](../scripts/acceptance/replay_program_features.py)
  checks it for equality, including settings unused by the runtime and
  disabled backends. Keep the original defaults with a capture. Removing
  even an unused key can prevent replay. The YAML comments identify such
  legacy fields. Do not edit archived manifests to make a comparison pass.

## Profile selection

The [installed user service](../systemd/user/light-belt-host.service) selects
the real adapter and `config/runtime/wled-ddp-mdns.yaml` through
`ENGINE_PROFILE_PATH`. The device's optional `host.env` can override these
defaults. Starting the Host without the service or environment selects the
mock adapter by default.

[Runtime setup](../scripts/deploy/rk3588/setup-runtime.sh) calls the
[resolver](../scripts/runtime/resolve_nodes.py) with `--no-discovery` to
write the initial profile with all routes disabled. The real Host initializes
the default path at startup and refreshes it with Avahi. Each strip has one
`wled-strip-<label>.local` identity. Missing or duplicate addresses disable
only the affected destinations. The resolver replaces the generated file
atomically. Never edit it to persist a change. An explicit different profile
does not receive this automatic resolution.

The [production template](profiles/rk3588-host-service.yaml) currently maps
nine strips to 279 addressable groups. The physical outputs for `strip_43`
and `strip_44` reverse their logical order. Address changes update the DDP
routes without changing the Show targets. An HTTP management failure does not disable an otherwise valid DDP route. These counts describe this installation.

- [Windows development](profiles/windows-development.yaml) inherits the
  demonstration layout and uses the internal clock and memory mode.
  The default simulator and JSON outputs need no controller. A demo can
  still write `output/light_data.jsonl` relative to the working directory.
- [UDP v3 maintenance](profiles/udp-v3-nine-strip-maintenance.yaml) is
  for independent maintenance with matching custom firmware. It uses
  200 groups, scheduled presentation and placeholder addresses. WLED
  cannot decode this protocol. The [managed Host](../host_services/managed_adapter.py)
  requires production DDP and rejects this profile even after a restart.
  Use [offline validation](../INSTALL_AND_RUN.md) before any authorized
  device work. See the [chunk contract](../docs/reference/udp-v3-chunk-contract.md).
- [Archived profiles](profile-archive/) are explicit regression and
  maintenance inputs. They are never selected by directory membership.
  Inspect `outputs.enabled` before use. Historical UDP settings can coexist
  with an active DDP backend. A test that injects a codec does not determine
  which transport a normal run will use.

## Host discovery and overrides

The [Host loader](../host_services/shows_loader.py) uses each immediate
`assets/<show_id>/` directory name as the ID. It considers only files
directly in that directory. It chooses the first sorted video and first
sorted YAML independently. Without video the first sorted audio file can
be the media. A media-only folder or a YAML-only folder can be listed.
An empty or unsupported folder is skipped. Listing does not prove playback.

With video, a single external audio file is selected automatically.
If several are present, exactly one must match the video's filename stem.
Otherwise the loader leaves `audio_path` unset and records an ambiguity.
Select the intended file explicitly in the optional repository-relative
`data/shows_manifest.json`. Use absolute paths readable by the Host process to avoid relying on its working directory.

For example, given an existing `demo` folder and an independent audio
file, this dictionary overrides only the named fields of `demo` and
adds `ambient-loop` without requiring a matching assets directory.

```json
{
  "demo": {
    "name": "Evening",
    "audio_path": "/home/pi/LIGHT-BELT/assets/demo/evening.flac"
  },
  "ambient-loop": {
    "name": "Ambient loop",
    "media_path": "/home/pi/media/ambient.flac"
  }
}
```

The legacy list form identifies each entry by `show_id`. The last entry
for the same ID wins. This example explicitly selects the Energy Wakeup
candidate for validation.

```json
[
  {
    "show_id": "energy-wakeup",
    "show_yaml": "/home/pi/LIGHT-BELT/assets/energy-wakeup/variants/energy-wakeup-redesign.yaml"
  }
]
```

An explicit `audio_path` clears the discovery ambiguity for that entry.
A missing or unreadable manifest leaves discovery in place. Remove the
override field to return to the discovered value on the next catalog load.
Remove an overlay-only entry to stop listing it. Preserve other local
overrides. The loader does not descend into `variants/`.

## Shows and fixtures

- The [protected original](../assets/energy-wakeup/energy-wakeup.yaml)
  and [explicit candidate](../assets/energy-wakeup/variants/energy-wakeup-redesign.yaml)
  have distinct roles. See the [selection and restoration procedure](../docs/acceptance/energy-wakeup-redesign.md).
  [config/shows/energy-wakeup.yaml](shows/energy-wakeup.yaml) is an independent
  test and CLI compatibility fixture. It need not match the original.
- [Archived Shows](shows/archive/) serve regression or specific maintenance
  replays. Use their matching layout and transport. Their visual choices,
  device lists and timings do not define requirements for new Shows.
- The demonstration layout supplies `screen_to_wall` for the
  [V1 compatibility example](examples/minimal-show-v1.yaml) and
  [V2 teacher demo](examples/teacher-demo-show-v2.yaml). It maps 72
  forward `front` groups to 100 reversed `wall_right` groups without a gap.
  An authored `gap_after_pixels` adds unmapped coordinates.
  [Regional AV preview](examples/regional-av-preview.yaml) uses the current
  nine strip IDs. The [fork example](examples/cabin-show-fork-v2.yaml)
  requires the historical layout with `strip_91` and `strip_92`, such as
  [the cabin fixture profile](profile-archive/cabin-lighting-v3-production.yaml).
- [Static cabin topology](acceptance/cabin-lighting-v3/topology.yaml)
  provides an independent mapping expectation for the
  [cabin regression](../tests/test_cabin_v3_e2e_acceptance.py).
  [Single-strip visual fixtures](acceptance/single-strip-visual-v1/README.md)
  separate baseline, audio and video stimuli. The [live showcase record](acceptance/single-strip-live-showcase-v1/README.md)
  covers only the documented single-strip demonstration.

Software configuration and offline replay alone are **NOT HARDWARE VERIFIED**.
