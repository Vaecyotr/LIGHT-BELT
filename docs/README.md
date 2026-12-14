# Documentation Index

See [development status](IMPLEMENTATION_PLAN.md) for current work and open
verification. Use the [production template](../config/profiles/rk3588-host-service.yaml)
for topology, the [Host service](../systemd/user/light-belt-host.service) for
startup defaults and the [project instructions](../AGENTS.md) for development.
Custom controller maintenance is covered by the [operator guide](current/cabin-lighting-v3-operator-guide.md),
[firmware documentation](../firmware/README.md) and [UDP v3 chunk contract](reference/udp-v3-chunk-contract.md).

## Navigation by Role

- **[Current Operations, Authoring & Maintenance (`docs/current/`)](current/README.md)**:
  Active operational runbooks, authoring guides, Host Service deployment, and retained maintenance procedures.
  - *Canonical Authoring Guide*: [show-v2-authoring.md](current/show-v2-authoring.md)
  - *Host Deployment*: [host-service-deployment.md](current/host-service-deployment.md)

- **[Technical Reference & API Contracts (`docs/reference/`)](reference/README.md)**:
  Normative API contracts, effect metadata, wire protocols, and research closure records.
  - *Frozen External APP Facade*: [host-api-v1.md](reference/host-api-v1.md) & [host-api-v1.openapi.yaml](reference/host-api-v1.openapi.yaml)
  - *Native Effect Reference*: [effect-reference.md](reference/effect-reference.md)
  - *Internal Parameter Metadata*: [effect-parameter-metadata.md](reference/effect-parameter-metadata.md)
  - *Parameter Modulation*: [parameter-modulation.md](reference/parameter-modulation.md)
  - *Dynamic ColorSource*: [color-source.md](reference/color-source.md)

- **[Software Acceptance Records (`docs/acceptance/`)](acceptance/README.md)**:
  Human-readable acceptance reports summarizing verified software evidence for completed phases.
  - *Acceptance Evidence Chain*: [docs/acceptance/README.md](acceptance/README.md)
  - *Machine-Readable Counterparts*: [artifacts/README.md](../artifacts/README.md)
  - *Test Fixtures*: [Configuration, Shows and test fixtures](../config/README.md#shows-and-fixtures)

- **[Historical Archives (`docs/history/`)](history/README.md)**:
  Preserved historical plans, early prototype notes, and completed campaign artifacts retained strictly for provenance.
  - *WS2811 stability campaign*: [Emergency handoff](history/campaigns/ws2811-show-stability-20260717/ws2811-emergency-handoff.md)
  - *WLED Phase 32 research*: [Primitive gap analysis](history/campaigns/wled-portability-phase32/wled-1d-primitive-gap-analysis.md), [effect portability study](history/campaigns/wled-portability-phase32/wled-effect-portability-study.md)
  - *Cabin lighting archive*: [Early connection record](history/campaigns/cabin-lighting-v3/硬件连接数据留档.txt) (date unconfirmed)

## Governance & Verification Boundaries

Software acceptance demonstrates deterministic simulation correctness and offline capacity; it does not prove physical hardware installation. All electrical timing, multi-node Wi-Fi synchronization, and field deployment claims remain **`NOT HARDWARE VERIFIED`** until verified with physical hardware measurements.

See [Repository Governance](repository-governance.md) for full lifecycle management rules.
