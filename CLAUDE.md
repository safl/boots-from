# CLAUDE.md

This file is the single source of truth for Claude Code
(claude.ai/code) sessions on this repo. A fresh instance with
no memory of prior conversations should be able to read it
top-to-bottom and pick up cold.

## What this project is

`boots-from` is a Python CLI that bakes an iPXE binary with an
embedded chain URL and packs it into a hybrid (USB + CD-ROM)
ISO at `./boots-from.iso`. The user's only input is the chain
URL -- there are no other flags by design.

Reads as a verb phrase: `boots-from <URL>` -> "boot from
<URL>". Pairs with anything that serves iPXE scripts (MAAS,
Foreman, FOG, Cobbler, netboot.xyz mirror, custom Flask, and
in particular the sibling project [`bty`](https://github.com/safl/bty)).

The motivation is the gap between netboot.xyz's pre-built ISO
(brilliant, but hardcoded chain URL) and rolling your own iPXE
build (multi-step toolchain affair). One command, one chain URL,
hybrid ISO out.

## Status

- `make build` produces a ~6 MB hybrid ISO with two El Torito
  entries (BIOS isolinux + UEFI ESP) plus a real GPT partition
  for USB UEFI auto-discovery (ESP appended via xorriso's
  `-append_partition 2 0xef`). Structure verifiable with
  `xorriso -toc` + `fdisk -l`.
- `make smoke` boots that ISO in QEMU under **both** firmware
  paths (SeaBIOS + OVMF), asserts iPXE loads, runs the
  embedded chain script, hits the expected DNS failure on
  `bty-server`, and drops into the iPXE shell. Both paths
  verified end-to-end.
- iPXE pin is `v2.0.0` (Mar 2024). Bumping is a code change
  in `build.py`'s `IPXE_REF` constant, not a runtime knob.
- `make` is the operator entry point: `deps`, `build`,
  `format` (pre-commit), `test`, `ci`, `smoke` (with
  `smoke-bios` / `smoke-uefi` split targets), `clean`,
  `distclean`.
- Tests: 16 unit tests, all <100ms (script-rendering, host-
  family detection, install-hint generation, dep-probe
  helpers, `cmd_make` error-bail branches). The dual-build +
  xorriso pack is end-to-end-only via `make build` /
  `make smoke` locally and the `bake-iso` GHA job.
- Two GitHub workflows: `ci.yml` (push/PR: pre-commit +
  pytest matrix on Python 3.11 / 3.12 / 3.13 / 3.14) and
  `release.yml` (tag-push or workflow_dispatch -- see
  "Release pipeline" below). PyPI trusted publishing is
  registered and primed.

## Commands

This project uses `uv` for env/package management.

```bash
uv sync --all-extras          # install runtime + dev deps (pytest, ruff, pre-commit) + mascot extra
make format                   # pre-commit run --all-files (auto-fixes; non-zero exit if anything changed)
make test                     # pytest
make ci                       # format + test (the pre-merge gate; same command CI runs)
uv run pytest tests/test_build.py::test_render_script_includes_chain_url   # single test
uv run boots-from <chain-url> # invoke the CLI; writes ./boots-from.iso
```

There is intentionally **no `make lint` target** -- pre-commit
is the single source of truth for hygiene. The ruff config in
`pyproject.toml` and the ruff pin in `.pre-commit-config.yaml`
are kept in lockstep so `make format` and any direct
`uv run ruff ...` invocation cannot disagree on what counts as
clean.

CI (`.github/workflows/ci.yml`) invokes pre-commit + pytest on
Python 3.11 / 3.12 / 3.13 / 3.14.

The full iPXE build needs system tools beyond the Python env:
`git`, `make`, `gcc`, `perl`, `xorriso`, `mtools` (mformat /
mmd / mcopy), `isolinux` + `syslinux-common` (Debian) or
`syslinux` (Fedora), and `liblzma-dev`/`xz-devel`. The CLI's
preflight checks every $PATH tool, every isolinux file path,
and `/usr/include/lzma.h` up-front and bails with a one-line
install hint if anything is missing -- read the build log
rather than guessing.

## Architecture

Three modules, one pipeline:

- `src/boots_from/cli.py` -- argparse front end. One positional
  (`chain_url`), `--version`, nothing else. Hands off to
  `build.cmd_make`.
- `src/boots_from/build.py` -- the whole build pipeline as plain
  functions: `render_script` -> `ensure_ipxe_source` ->
  `build_ipxe_binaries` -> `build_esp_image` -> `pack_iso`.
  Constants at the top (`IPXE_REPO`, `IPXE_REF`,
  `IPXE_BIOS_TARGET`, `IPXE_EFI_TARGET`, `OUTPUT_PATH`,
  `CACHE_DIR`, `ISOLINUX_FILES`, `ISOLINUX_SEARCH_PATHS`,
  `HEADER_FILES`) are the entire configuration surface -- there
  is intentionally no config file, no env vars, no CLI flags
  for these.
- `src/boots_from/__init__.py` -- exposes `__version__` via
  `importlib.metadata`.

The iPXE checkout lives in `~/.cache/boots-from/ipxe/`, pinned
to `IPXE_REF` (currently `v2.0.0`). Bumping the pin is a code
change + re-test, not a runtime knob. iPXE has no
out-of-the-box BIOS+UEFI hybrid ISO target, so we build the
BIOS lkrn (`bin/ipxe.lkrn`) and the UEFI binary
(`bin-x86_64-efi/ipxe.efi`) separately, stage isolinux files +
the lkrn + an ESP image (FAT, contains
`/EFI/BOOT/BOOTX64.EFI`) under `~/.cache/boots-from/stage/`,
then drive xorriso with `-isohybrid-mbr` + two El Torito boot
entries (BIOS isolinux + UEFI ESP) + `-isohybrid-gpt-basdat`.
The result is byte-equivalent to the Debian/Ubuntu/Fedora
installer ISO boot layout.

The iPXE compile passes `NO_WERROR=1` -- iPXE's own
`-Werror` default plus modern gcc's stricter
`-Wstringop-overflow` and `-Warray-bounds` rules promote a
handful of harmless warnings to errors. `NO_WERROR=1` is the
documented upstream escape hatch and produces byte-identical
binaries to a warning-free build.

## What the verbose preflight prints

Before any iPXE clone or compile, `print_preflight` emits the
operator workflow, every input + output path, the detected
host family, the apt/dnf install one-liner customised to that
family, each $PATH tool with its resolved location + per-distro
package name, each isolinux file with its resolved path
(`isolinux.bin`, `isohdpfx.bin`, `ldlinux.c32`) across the
candidate `ISOLINUX_SEARCH_PATHS`, the required `lzma.h`
header path, every file the build will touch, every file/device
it will NOT touch (`/dev/sd*`, `/etc`, `/var`, `/usr`), the
network egress (github.com:443 only), and the rendered iPXE
script verbatim in a sized ASCII box. Every subprocess
invocation also surfaces as `Running: <cmd>` via the `_run`
helper. Stdout is reconfigured to line-buffered at the top of
`cmd_make` so the narration streams to the terminal even when
piped. Missing deps trigger a preflight bail with a one-line
install hint -- the build never starts compiling iPXE only to
die deep into the compile.

## Pre-commit hooks

Configured in `.pre-commit-config.yaml`:

- **pre-commit/pre-commit-hooks v5.0.0** -- trim trailing
  whitespace, fix end-of-file newline, validate yaml/toml
  syntax, guard against merge-conflict markers, guard against
  accidentally-committed large files (500 KB ceiling, keeps
  the iPXE checkout and built ISOs out of git), fix mixed
  CRLF/LF endings.
- **astral-sh/ruff-pre-commit v0.15.13** -- `ruff-check`
  (with `--fix`) + `ruff-format`. The version pin matches the
  `ruff` dev dep in `pyproject.toml` so direct `uv run ruff`
  and pre-commit cannot disagree.

Not auto-installed as a git hook. Operators who want it as
one run `uv run pre-commit install` themselves.

## QEMU smoke tests (cijoe-wrapped)

`make smoke` is the release-gate validation. It boots the
freshly-baked ISO in QEMU under both BIOS (SeaBIOS) and UEFI
(OVMF, split CODE+VARS pflash) firmware, captures the guest
serial console + qemu's own stderr to per-firmware log files,
and asserts a small set of marker strings appear within a
90-second deadline. The chain step **must fail** during smoke
(no `bty-server` resolvable from QEMU usermode net) and the
embedded script's `|| goto failed` + `shell` fallback **must**
take over -- that's the success signal that proves EMBED=
worked end-to-end.

Layout mirrors tellybox / bty (cijoe convention):

- `tasks/smoke-bios.yaml`, `tasks/smoke-uefi.yaml` -- cijoe
  workflows, declare the single `qemu_smoke` step with the
  firmware variant.
- `configs/smoke.toml` -- qemu/OVMF paths, memory, timeout,
  the marker list (`iPXE`, `Could not chain http://bty-server/boot`,
  `iPXE>`).
- `scripts/qemu_smoke.py` -- the cijoe `uses:`-callable
  script. Does `subprocess.Popen` of `qemu-system-x86_64`,
  watches the serial log for markers, and writes the per-run
  artefacts (serial.log + qemu.log + OVMF_VARS.fd snapshot)
  under `<cijoe.output_path>/artifacts/qemu-{firmware}/`.
  cijoe's report (`processing.artifacts_in_path` does an
  `rglob("artifacts")`) surfaces anything under any dir named
  `artifacts` in the report's Artifacts tab as clickable
  links. The script also `log.info()`s the captured logs back
  through cijoe's logging stream so the inline step output
  carries the same data for quick reading.
- `cijoe-output/{bios,uefi}/` -- per-firmware run outputs
  (HTML report + the `artifacts/qemu-{firmware}/` subtree).
  `.gitignore`d.

The iPXE build always enables `CONSOLE_SERIAL` for the BIOS
binary via `src/config/local/console.h` -- without it, SeaBIOS
+ iPXE BIOS write to INT 10h video which QEMU's `-display none`
discards. The EFI binary deliberately does NOT get
`CONSOLE_SERIAL` (its EFI ConOut already routes to serial via
OVMF under `-display none`; doubling them up produces character-
doubled output like `iiPPXXEE`).

## Project-specific conventions

- **Simplicity over configurability.** The README, CLI
  docstring, and `build.py` module docstring all state this
  explicitly. Before adding a flag, env var, or config option,
  check whether "rebake from a fork" is the documented answer
  -- for custom embed scripts, CA bundles, alternate output
  paths, alternate iPXE source, and static-IP setups, it is.
  The phrasing the user has used multiple times: *"every option
  is a test surface."*
- **Verbose preflight is load-bearing.** `print_preflight`
  surfaces every assumption, every tool, every file path, and
  every package install hint *before* any work starts; `_run`
  echoes every subprocess invocation. If a change makes the
  build log less self-documenting, that's a regression, not a
  cleanup. Stdout is reconfigured to line-buffered at the top
  of `cmd_make` so the narration reaches the terminal
  incrementally even when piped.
- **Failure UX: drop to iPXE shell, never reboot-loop.** The
  embedded script's `|| goto failed` + `shell` pattern is
  deliberate -- an operator on a misconfigured network ends up
  at an interactive prompt they can debug from.
- **No subprocess-shelling unit tests.** `tests/test_build.py`
  covers script rendering, host-family detection, install
  hints, dep-probe helpers, and `cmd_make`'s error-bail
  branches (via `monkeypatch`-ed probes). The full
  `git clone` + `make` + `xorriso` path is covered by
  `make build` locally and the `bake-iso` job in
  `.github/workflows/release.yml`. Don't add unit tests that
  shell out to `git`/`make`.
- **Output path is fixed at `./boots-from.iso`.** Operators who
  want a different filename `mv` afterwards. No `--output`
  flag.

## Commit conventions (different from sibling `bty` repo)

- **DCO sign-off only.** `git commit -s` and *no* additional
  trailers. Specifically: **no `Co-Authored-By:` line.** This
  is a deliberate divergence from the `bty` repo (which uses
  both Signed-off-by + Co-Authored-By). The user stated this
  verbatim when handing over the repo: *"when committing then
  use my sign-off and no co-authored-by"*.
- **Sign-off goes in via the `-s` flag, not manually in the
  commit message body.** A prior session double-stamped the
  trailer by writing `Signed-off-by:` in the body and then
  passing `-s`; don't repeat that. Pass `-s` to `git commit`
  and leave the trailer out of the message itself.

## Release pipeline

Tagging `v*` triggers `.github/workflows/release.yml`:

1. **`check-not-published`** -- aborts before any artefact is
   rebuilt if PyPI already has the tag's version (releases are
   immutable; re-tagging would silently drift GH-release
   assets and the pre-baked ISO away from the wheel on PyPI).
2. **`test`** -- pre-commit (all hooks) + pytest matrix on
   3.11 / 3.12 / 3.13 / 3.14.
3. **`build-wheel`** -- `uv build` produces wheel + sdist.
4. **`bake-iso`** -- runs `uv run boots-from
   http://bty-server/boot`, renames the output to
   `boots-from-bty.iso` (the pre-baked release flavour
   documented in the README). Installs iPXE build deps via
   `apt-get` before the bake.
5. **`attach-to-release`** -- downloads wheel + sdist + ISO
   and attaches them to the GitHub release at the tag.
6. **`publish-pypi`** -- trusted-publishing upload of the
   wheel + sdist. Gated on every prior step.

`workflow_dispatch` runs steps 2-4 only -- a smoke run with no
release-attach, no PyPI publish. Useful for verifying the bake
pipeline against `main` without minting a release.

### PyPI trusted publisher

Already registered (Pending Publisher pointing at this repo's
`release.yml` workflow + `pypi` environment, project name
`boots-from`). The `publish-pypi` step authenticates via OIDC,
no manual API token needed.

### Retag-until-PyPI-publish discipline

If a tagged release fails *before* the PyPI publish step
completes, **retag at HEAD**; do NOT bump to vX.Y.Z+1. PyPI is
permanent: once a version is published, it cannot be replaced,
so the version-bump must be reserved for that one-way
transition. This is a project-wide convention shared with `bty`.

## What is NOT in this repo (and shouldn't end up here)

- No live-build / debootstrap / chroot scaffolding. iPXE is
  the only build target -- a tiny EFI binary, not an OS image.
- No image-write paths (`dd`, Etcher integration, BMC upload
  automation). The ISO is the artefact; how it lands on a
  device is the operator's call.
- No catalog of pre-built remote images. That's `bty`'s
  domain.
- No server runtime. `boots-from` is build-time only; nothing
  it produces is a network service.
- No telemetry, no auto-update, no version pin file. The
  pinned iPXE commit is in source.

If a feature request points at any of the above, the answer is
either "use `bty`" or "fork and edit". Resist pulling features
across the project boundary.

## User preferences (apply across all their projects)

These are project-wide preferences the user has stated; they
matter here even though they didn't originate in this repo:

- **"iff" is fine in prose.** The math shorthand for "if and
  only if" is a deliberate stylistic choice, not a typo to be
  silently corrected. Use it where the biconditional is meant.
- **No em-dashes in docs.** Use hyphen, colon, or parentheses
  instead. Smart-quotes are fine; arrows and box-drawing
  characters in source/comments/READMEs are best avoided so
  pdflatex stays simple. The fenced ASCII box in the verbose
  preflight is built from plain `+` and `-`, deliberately.
- **`uv` for Python deps, never bare `pip`.** Documentation
  + invocations use `uv run`/`uv sync`. The user "loathes
  pip"; `pipx` is also fine for tool installation but doesn't
  apply within this project's dev workflow.
- **Run `make ci` before every commit.** Whole-repo
  pre-commit + pytest. Don't scope to changed files only --
  whole-repo runs catch the consistency-style regressions that
  scoped runs miss. The same command is what GitHub Actions
  invokes, so a clean `make ci` locally means a clean PR.
- **No comments that explain WHAT the code does** (the
  identifiers do). Comments are for non-obvious WHY: a hidden
  constraint, a workaround, a surprising invariant. Don't
  reference the current task, fix, or callers ("used by X",
  "added for Y") -- those rot.

## Companion projects (context, not deps)

- [`bty`](https://github.com/safl/bty) -- the **flasher**.
  Typically *consumes* a `boots-from`-made ISO to drive
  PXE-equivalent flashing without configuring DHCP/TFTP on
  the LAN. The pre-baked release flavour
  (`boots-from-bty.iso`) is specifically the integration
  point.
- [`nosi`](https://github.com/safl/nosi) -- the **image
  builder**. Builds Debian / Ubuntu / Fedora sysdev images
  and publishes them to GHCR as ORAS artefacts; `bty`
  consumes those. Not relevant inside `boots-from`'s build
  pipeline; mentioned here only so a fresh Claude knows it
  exists when the user references it.

`boots-from` itself is server-agnostic: any iPXE-script-serving
stack works.
