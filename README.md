# LIGHT-BELT

Use the repository root and track `origin/1130-1201-forFriday` for development.
For a new checkout, select `--branch 1130-1201-forFriday` explicitly.
For device installation, migration and approved updates follow the
[NanoPC-T6 deployment guide](docs/current/rk3588-bootstrap.md).

LIGHT-BELT coordinates video playback, music and addressable lighting in a
cabin. The NanoPC-T6 (RK3588) runs the Host, mpv and the lighting engine.
Independent ESP32 controllers running WLED receive RGB24 over DDP.

## Start here

- [Install and run](INSTALL_AND_RUN.md) covers Windows development and offline
  validation. See the [test layers](tests/README.md) before choosing a suite.
- [Documentation](docs/README.md) links to operating guides and API references.
- [Product requirements 8–54](feature_gap_08-54.md) records delivery scope.
  [Project instructions](AGENTS.md) cover changes to this repository.

## Production path

The [Host user service](systemd/user/light-belt-host.service) selects the real
adapter. The [production template](config/profiles/rk3588-host-service.yaml)
defines nine independent routes with **279 control groups** in this installation.
Each group is one addressable unit. The template assigns 35 groups to
`strip_44`. Output mapping reverses `strip_43` and `strip_44` once.
Read the template for individual lengths and directions.

[Node discovery](scripts/runtime/resolve_nodes.py) uses Avahi to generate
`config/runtime/wled-ddp-mdns.yaml`. Edit the template, never the generated
file. A missing or conflicting address disables the affected route.
[HTTP management](host_services/wled_brightness.py) reports device state
independently of DDP transmission.

[Host controls](host_services/routers/control.py) coordinate playback, Bluetooth
pairing, speaker selection, analysis source and lighting intent.
[Managed lighting](light_engine/managed.py) renders Show, Music or manual
content and hands the latest complete frame to one sender. Turning lighting
off does not require stopping the media player. In a trusted cabin network,
business REST is anonymous and WebSocket connections use one-time tickets.
The web Kiosk has retired. GNOME session setup and local mpv controls remain.

## Programs and authoring

The [Show loader](host_services/shows_loader.py) discovers direct program
folders in `assets/` and applies an optional `data/shows_manifest.json`
overlay. Supply the media files separately. A playable media file need
not have a Show. Under Follow, media without a Show and routed phone audio
can drive [Auto Atmosphere](light_engine/auto_atmosphere.py). Authored Shows
keep their own timeline, including silent lighting intervals.

- [Original Energy Wakeup](assets/energy-wakeup/energy-wakeup.yaml) is the
  protected source. Follow the [candidate selection procedure](docs/acceptance/energy-wakeup-redesign.md)
  for an explicit preview and restoration.
- [The compatibility fixture](config/shows/energy-wakeup.yaml) is for tests
  and explicit CLI validation. Editing it does not select a Host program.
- [Show v2 guide](docs/current/show-v2-authoring.md) ·
  [Chinese authoring manual](docs/current/SHOW_AUTHORING_TEAMMATE_MANUAL.md) ·
  [effect behavior](docs/reference/effect-reference.md) ·
  [live parameter export](scripts/dev/export_authoring_contract.py)

## Deployment and integration

Read the [RK3588 installation guide](docs/current/rk3588-bootstrap.md)
before using the [installer](scripts/bootstrap-rk3588.sh). Installation
changes system services. Use the [device acceptance guide](docs/current/rk3588-unified-acceptance.md)
to check the actual display, sound, network and light output.
Software results alone are **NOT HARDWARE VERIFIED**.

- [APP V1](docs/reference/host-api-v1.md) · [OpenAPI](docs/reference/host-api-v1.openapi.yaml)
  · [Host control and Bluetooth](docs/reference/host-control-api.md).
  Use the deployed address and configured HTTP or HTTPS scheme.
- [WLED Audio Sync V2](docs/reference/wled-audio-sync-v2.md) carries
  microphone features independently of lighting output.
- [Custom firmware](firmware/README.md) and the [UDP v3 chunk contract](docs/reference/udp-v3-chunk-contract.md)
  apply to separate maintenance work. The managed Host requires production
  DDP. Changing its profile cannot enable custom UDP v3.
- [Third-party notices](THIRD_PARTY_NOTICES.md) · [source availability](SOURCE_AVAILABILITY.md)
  · [open distribution risks](docs/compliance/OPEN_RISKS.md)

Proprietary, internal use.
