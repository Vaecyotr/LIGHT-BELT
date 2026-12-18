# LIGHT-BELT project instructions

## Scope

LIGHT-BELT coordinates media, audio analysis and lighting on a cabin Host.
Start with the [product and entry points](README.md) and
[current implementation status](docs/IMPLEMENTATION_PLAN.md). Work within
the user's authorization. Research proposals and historical approvals do
not authorize new features, physical operations or releases.

## Development environment

Check `git status` first. On Windows use only `.\.python\Scripts\python.exe`
from this worktree. Before the first Python operation verify the resolved
executable and the local package import as described in
[Install and run](INSTALL_AND_RUN.md). Stop Python work if validation fails.
Never recreate or synchronize a shared environment through its Junction.

## Engineering invariants

- The [production template](config/profiles/rk3588-host-service.yaml) owns
  logical lengths and physical routes. Keep effects, analysis and
  `DigitalStrip` independent of device addresses, pins and transport.
- Preserve the original [Energy Wakeup Show](assets/energy-wakeup/energy-wakeup.yaml).
  The Host discovers programs in `assets/`. The config Show is an independent
  CLI and regression fixture. Archived inputs do not set design requirements.
- Apply final brightness once in `OutputTransform`. The Engine assigns
  a shared logical sequence and media timestamp. Publish the latest complete
  frame, keep one output owner and never mix packets from different frames.
  Preserve off, safe black, content identity and rejection of obsolete work.
- Production transport errors must be visible. Use fake or memory transports
  only by explicit selection or injection. A failed diagnostic alone must
  not disable independent output.
- Preserve released APP behavior, stored data and device protocols.
  Internal effect discovery is separate from the APP V1 vocabulary.
  Keep codecs independently testable and generate firmware vectors from
  their shared JSON sources. See [firmware maintenance](firmware/README.md).

## Verification

Establish a relevant baseline before editing. Reuse it only while its
inputs remain valid. Exercise the real consumer, including failure,
recovery and unaffected functions. Follow the [test layers](tests/README.md)
for focused, fast, production and full coverage. Keep exclusive resources
such as devices, ports and shared test directories under one writer.
Use behavior checks for correctness and Git for file changes. Do not weaken
tests or refresh expected evidence just to make a run pass.

## Git and delivery

Use the main LIGHT-BELT checkout for routine development. Pull from and
push to `origin/1130-1201-forFriday` only. Verify the actual target before
pushing. The GitHub default branch may differ. Device installation and
updates require a separately approved commit from this branch.

Preserve user work and local assets. Destructive operations, staging,
commits, pushes, pull requests and deployments need explicit authorization.
Report changes, commands and exit codes, test counts and timing, relevant
diff statistics and open issues. Distinguish local application, network
submission and physical results. Label unobserved hardware behavior
**NOT HARDWARE VERIFIED**.
