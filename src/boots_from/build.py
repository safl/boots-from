"""boots-from build pipeline.

The pipeline is three steps:

  1. ``ensure_ipxe_source`` -- git-clone (or update) the iPXE
     source tree at a pinned tag into ``~/.cache/boots-from/``.
  2. ``build_ipxe_binaries`` -- write the rendered embed script
     into the iPXE tree and invoke ``make`` for both
     ``bin/ipxe.lkrn`` (BIOS bootloader, isolinux KERNEL) and
     ``bin-x86_64-efi/ipxe.efi`` (UEFI binary). iPXE ships no
     ready-made BIOS+UEFI hybrid ISO target -- we glue them
     together ourselves in step 3.
  3. ``pack_iso`` -- build an EFI System Partition image holding
     the EFI binary at ``/EFI/BOOT/BOOTX64.EFI``, stage isolinux +
     the BIOS lkrn + a duplicate of the EFI binary on the ISO9660
     fs, then call xorriso with an isohybrid MBR (legacy BIOS USB
     boot), two El Torito entries (BIOS isolinux + UEFI ESP), and
     the ESP appended as a proper partition via
     ``-append_partition 2 0xef`` so UEFI USB firmware finds it
     via GPT auto-discovery. Mirrors the Debian / Ubuntu / Fedora
     installer ISO layout.

The CLI is **deliberately verbose**: every assumption, every
external tool call, every file path, every package suggestion
is surfaced before and during the build. An operator on Linux
native or WSL2 (Debian / Ubuntu / Fedora) should never have to
read this source file to know what is being invoked, what files
land where, or how to install a missing prerequisite. If the
output stops being self-documenting, treat that as a bug.

Writing the resulting ISO to a USB stick / block device is
**out of scope** -- pipe to ``dd``, open in Balena Etcher,
hand it to ``bty flash``, or attach over BMC virtual media.
One tool, one job.

Why no flags for custom script / CA cert / iPXE source / output
path / cache dir: every option is a test surface + a doc
surface + a "what does this option do" question for new users.
The project's bet is simplicity scales further than
configurability. Operators who need any of those things rebuild
from a fork -- the source is small.
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

IPXE_REPO = "https://github.com/ipxe/ipxe.git"
# Pinned iPXE upstream tag. Bumping = code change + re-test.
# v2.0.0 (Mar 2024) is the first upstream tag that compiles
# cleanly with gcc 12+ / binutils 2.40+; v1.21.1 (2022) hits
# stack16.S "64bit mode not supported on i386" and assorted
# -Wstringop-overflow errors under modern host toolchains.
IPXE_REF = "v2.0.0"
# iPXE ships no ``bin-*-efi/ipxe.iso`` target; we build the BIOS
# lkrn + the EFI binary separately and pack them ourselves into a
# hybrid ISO.
IPXE_BIOS_TARGET = "bin/ipxe.lkrn"
IPXE_EFI_TARGET = "bin-x86_64-efi/ipxe.efi"
OUTPUT_PATH = "boots-from.iso"
CACHE_DIR = Path.home() / ".cache" / "boots-from"
EMBED_FILENAME = "boots-from-embed.ipxe"

# Host tools the build needs in $PATH. Missing any of these means
# a confusing error 30+ seconds in -- check up front.
REQUIRED_TOOLS: tuple[str, ...] = (
    "git",
    "make",
    "gcc",
    "perl",
    "xorriso",
    "mformat",
    "mmd",
    "mcopy",
)

# Per-tool provenance, surfaced in the preflight + missing-tools
# error so operators don't have to guess which package supplies
# which binary.
TOOL_PACKAGES: dict[str, dict[str, str]] = {
    "git": {"debian": "git", "fedora": "git"},
    "make": {"debian": "build-essential", "fedora": "make"},
    "gcc": {"debian": "build-essential", "fedora": "gcc"},
    "perl": {"debian": "perl", "fedora": "perl"},
    "xorriso": {"debian": "xorriso", "fedora": "xorriso"},
    "mformat": {"debian": "mtools", "fedora": "mtools"},
    "mmd": {"debian": "mtools", "fedora": "mtools"},
    "mcopy": {"debian": "mtools", "fedora": "mtools"},
}

# Files that aren't $PATH commands but are equally load-bearing:
# the isolinux BIOS bootloader bits we pack into the El Torito
# BIOS entry, and the isohybrid MBR template that lets the ISO
# also work after ``dd`` to a USB stick.
#
# Per-distro candidate locations -- Debian/Ubuntu use the
# ``isolinux`` + ``syslinux-common`` packages with split layouts;
# Fedora drops everything into ``/usr/share/syslinux/`` via the
# ``syslinux`` package.
ISOLINUX_FILES: tuple[str, ...] = (
    "isolinux.bin",  # the BIOS boot sector loaded by El Torito
    "isohdpfx.bin",  # isohybrid MBR template (USB boot via dd)
    "ldlinux.c32",  # required by isolinux 6.x at runtime
)

ISOLINUX_SEARCH_PATHS: tuple[str, ...] = (
    "/usr/lib/ISOLINUX",  # Debian: isolinux package
    "/usr/lib/syslinux/modules/bios",  # Debian: syslinux-common (c32 modules)
    "/usr/share/syslinux",  # Fedora: syslinux package (everything)
)

# Headers iPXE's compile needs that don't surface as $PATH
# commands. ``lzma.h`` (xz compression -- mandatory in v1.21+)
# would fail mid-build half a minute in; probing the file up
# front turns a confusing 'No such file' compile error into a
# preflight bail with a one-line install hint.
HEADER_FILES: tuple[str, ...] = ("/usr/include/lzma.h",)

# Liblzma-dev / xz-devel are still needed for the iPXE compile
# step (xz compression of payloads); listed here for the install
# hint AND probed via ``HEADER_FILES``.
EXTRA_PACKAGES: dict[str, list[str]] = {
    "debian": ["isolinux", "syslinux-common", "liblzma-dev"],
    "fedora": ["syslinux", "xz-devel"],
}

INSTALL_HINTS: dict[str, str] = {
    "debian": "sudo apt-get install -y {pkgs}",
    "fedora": "sudo dnf install -y {pkgs}",
}


def render_script(chain_url: str) -> str:
    """Build the iPXE script that gets EMBED='d into the binary.

    Template:

        #!ipxe
        # Embedded by ``boots-from`` -- https://github.com/safl/boots-from
        # Chain URL: <CHAIN>

        dhcp || goto failed
        chain <CHAIN> || goto failed
        :failed
        echo Could not chain <CHAIN>. Dropping to iPXE shell.
        shell

    The ``|| goto failed`` + ``shell`` fallback means an operator
    on a network-misconfigured target ends up at an iPXE prompt
    (where they can debug + manually retry) rather than in a
    reboot loop or a frozen screen.
    """
    return (
        "#!ipxe\n"
        "# Embedded by ``boots-from`` -- https://github.com/safl/boots-from\n"
        f"# Chain URL: {chain_url}\n"
        "\n"
        "dhcp || goto failed\n"
        f"chain {chain_url} || goto failed\n"
        ":failed\n"
        f"echo Could not chain {chain_url}. Dropping to iPXE shell.\n"
        "shell\n"
    )


def detect_host_family() -> str:
    """Return ``"debian"``, ``"fedora"``, or ``"unknown"``.

    Reads ``/etc/os-release`` (the systemd-standard file every
    modern distro ships) and matches against ``ID`` + ``ID_LIKE``.
    WSL2 returns the same family as the underlying distro
    (an Ubuntu WSL appears as ``debian``).
    """
    osr = Path("/etc/os-release")
    if not osr.exists():
        return "unknown"
    fields: dict[str, str] = {}
    for line in osr.read_text().splitlines():
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        fields[key.strip()] = value.strip().strip('"')
    ids = {fields.get("ID", "")} | set(fields.get("ID_LIKE", "").split())
    if ids & {"debian", "ubuntu"}:
        return "debian"
    if ids & {"fedora", "rhel", "centos"}:
        return "fedora"
    return "unknown"


def install_hint(host_family: str, tools: list[str] | None = None) -> str:
    """Return the apt / dnf one-liner for the given host family.

    ``tools`` may be a subset (e.g. the missing-tools list); if
    ``None``, the hint covers ALL prerequisites including the
    extras that don't surface as ``$PATH`` commands.
    """
    if host_family not in INSTALL_HINTS:
        return "(unknown host OS; install equivalents of: " + ", ".join(REQUIRED_TOOLS) + ")"
    if tools is None:
        pkgs = sorted(
            {TOOL_PACKAGES[t][host_family] for t in REQUIRED_TOOLS}
            | set(EXTRA_PACKAGES[host_family])
        )
    else:
        pkgs = sorted({TOOL_PACKAGES[t][host_family] for t in tools if t in TOOL_PACKAGES})
    return INSTALL_HINTS[host_family].format(pkgs=" ".join(pkgs))


def check_host_tools(required: tuple[str, ...] = REQUIRED_TOOLS) -> list[str]:
    """Return the subset of ``required`` not found on ``$PATH``."""
    return [t for t in required if shutil.which(t) is None]


def resolve_isolinux_files(
    files: tuple[str, ...] = ISOLINUX_FILES,
    search_paths: tuple[str, ...] = ISOLINUX_SEARCH_PATHS,
) -> dict[str, Path | None]:
    """Locate each isolinux bootloader file on the host, or ``None``.

    Debian/Ubuntu split these across ``/usr/lib/ISOLINUX/`` (the
    boot sector + isohybrid template) and
    ``/usr/lib/syslinux/modules/bios/`` (the c32 runtime modules);
    Fedora drops everything into ``/usr/share/syslinux/``. Probing
    a fixed list of candidate paths is enough -- if a distro
    invents a new layout the missing-files error names exactly
    which file wasn't found, and the fix is one entry in
    ``ISOLINUX_SEARCH_PATHS``.
    """
    found: dict[str, Path | None] = {}
    for name in files:
        for base in search_paths:
            candidate = Path(base) / name
            if candidate.exists():
                found[name] = candidate
                break
        else:
            found[name] = None
    return found


def check_isolinux_files() -> list[str]:
    """Return the names of isolinux files not found anywhere on disk."""
    return [name for name, path in resolve_isolinux_files().items() if path is None]


def check_header_files(headers: tuple[str, ...] = HEADER_FILES) -> list[str]:
    """Return the subset of ``headers`` not present at the expected path."""
    return [h for h in headers if not Path(h).exists()]


def _format_size(num_bytes: int) -> str:
    """Render a byte count as ``"5.2 MiB"`` etc."""
    for unit in ("B", "KiB", "MiB", "GiB"):
        if num_bytes < 1024 or unit == "GiB":
            return f"{num_bytes:.1f} {unit}" if unit != "B" else f"{num_bytes} {unit}"
        num_bytes = int(num_bytes / 1024)
    return f"{num_bytes} GiB"


def _run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
    """``subprocess.run(check=True)`` with a printed command line.

    Every external invocation surfaces as ``Running: <cmd>`` in
    the build log -- operators reading their terminal see exactly
    what's being executed and where, with no ``ps``-vs-source
    sleuthing.
    """
    print("  Running: " + " ".join(cmd))
    return subprocess.run(cmd, check=True, **kwargs)  # type: ignore[arg-type]


def print_preflight(chain_url: str, output: Path, host_family: str) -> None:
    """Print the build plan + every assumption before any work."""
    print("boots-from -- build plan")
    print("========================")
    print()
    print("  Operator workflow:")
    print("    1. boots-from <URL>          (you are here)")
    print("    2. write boots-from.iso to USB OR attach over BMC virtual media")
    print("       - sudo dd if=boots-from.iso of=/dev/sdX bs=4M status=progress oflag=sync")
    print("       - or open the ISO in Balena Etcher")
    print("       - or upload to JetKVM / PiKVM / Supermicro iKVM virtual media")
    print("    3. boot the target with the USB or virtual CD selected")
    print("    4. iPXE chains to your URL; whatever the server returns runs")
    print()
    print("  Inputs:")
    print(f"    chain URL:     {chain_url}")
    print(f"    output path:   {output}")
    print(f"    cache dir:     {CACHE_DIR}")
    print()
    print("  Toolchain assumptions:")
    print(f"    host OS:       Linux native / WSL2 (detected family: {host_family})")
    print(f"    host arch:     {platform.machine()} (the build cross-targets x86_64 UEFI)")
    print(f"    iPXE source:   {IPXE_REPO}")
    print(f"    iPXE pin:      {IPXE_REF} (upstream release tag)")
    print(f"    iPXE targets:  {IPXE_BIOS_TARGET} (BIOS El Torito boot)")
    print(f"                   {IPXE_EFI_TARGET} (UEFI El Torito boot)")
    print("                   packed together into a hybrid ISO")
    print()
    print("  Required host tools (must be in $PATH):")
    for tool in REQUIRED_TOOLS:
        found = shutil.which(tool)
        marker = f"[X] {found}" if found else "[ ] (MISSING)"
        pkg_map = TOOL_PACKAGES.get(tool, {})
        pkg_note = f" (Debian: {pkg_map.get('debian', '?')}, Fedora: {pkg_map.get('fedora', '?')})"
        print(f"    {tool:<10s} {marker}{pkg_note}")
    print()
    print("  Required isolinux files (BIOS El Torito + isohybrid MBR):")
    for name, path in resolve_isolinux_files().items():
        marker = f"[X] {path}" if path else "[ ] (MISSING -- install isolinux + syslinux-common)"
        print(f"    {name:<14s} {marker}")
    print()
    print("  Required headers (iPXE compile-time deps):")
    for header in HEADER_FILES:
        if Path(header).exists():
            print(f"    [X] {header}")
        else:
            print(f"    [ ] {header} (MISSING -- install liblzma-dev / xz-devel)")
    print()
    print("  Install everything (incl. iPXE build extras):")
    print(f"    {install_hint(host_family)}")
    print()
    print("  Files this run will touch:")
    print(f"    {CACHE_DIR}/ipxe/")
    print("       (git clone of ipxe upstream, or git-fetch if already present)")
    print(f"    {CACHE_DIR}/ipxe/src/{EMBED_FILENAME}")
    print("       (rendered embed script, fed to ``make EMBED=``)")
    print(f"    {CACHE_DIR}/ipxe/src/{IPXE_BIOS_TARGET}")
    print("       (iPXE BIOS bootloader -- isolinux KERNEL)")
    print(f"    {CACHE_DIR}/ipxe/src/{IPXE_EFI_TARGET}")
    print("       (iPXE UEFI binary -- becomes /EFI/BOOT/BOOTX64.EFI in the ESP)")
    print(f"    {CACHE_DIR}/stage/")
    print("       (isolinux/, ipxe.lkrn, efi.img staging tree fed to xorriso)")
    print(f"    {output}")
    print("       (final artefact: hybrid BIOS+UEFI ISO)")
    print()
    print("  Files / devices NOT touched:")
    print("    /dev/sd*, /dev/nvme*    -- writing to a block device is out of scope")
    print("    /etc, /var, /usr        -- nothing outside the cache + cwd")
    print()
    print("  Network access:")
    print("    github.com:443          -- ``git clone`` / ``git fetch`` of iPXE upstream")
    print("    (the chain URL itself is NOT fetched at build time -- it is baked")
    print("     into the iPXE binary verbatim and only resolved at target-boot time)")
    print()
    print("  Embedded iPXE script (what gets baked into the binary):")
    script_lines = render_script(chain_url).splitlines()
    width = max(len(line) for line in script_lines)
    border = "    +-" + "-" * width + "-+"
    print(border)
    for line in script_lines:
        print(f"    | {line:<{width}s} |")
    print(border)
    print()


def ensure_ipxe_source(
    cache_dir: Path = CACHE_DIR,
    repo: str = IPXE_REPO,
    ref: str = IPXE_REF,
) -> Path:
    """Clone or fast-forward the iPXE checkout. Returns the path."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    ipxe_dir = cache_dir / "ipxe"
    if not ipxe_dir.exists():
        print(f"  iPXE checkout not present at {ipxe_dir}; cloning from upstream.")
        _run(["git", "clone", repo, str(ipxe_dir)])
    else:
        print(f"  iPXE checkout present at {ipxe_dir}; fetching latest refs.")
        _run(["git", "-C", str(ipxe_dir), "fetch", "--tags", "--prune", "origin"])
    _run(["git", "-C", str(ipxe_dir), "checkout", "--detach", ref])
    # Clean prior build output so a stale EMBED= can't sneak through.
    print("  Cleaning prior iPXE build output (src/bin*, untracked only).")
    subprocess.run(
        ["git", "-C", str(ipxe_dir), "clean", "-fdx", "src/bin", "src/bin-x86_64-efi"],
        check=False,
    )
    return ipxe_dir


def build_ipxe_binaries(ipxe_dir: Path, script: str) -> tuple[Path, Path]:
    """Build both iPXE binaries with the same script embedded.

    Returns ``(bios_lkrn, efi_binary)`` -- the BIOS bootloader
    (a Linux-kernel-format payload that isolinux KERNELs into) and
    the UEFI binary. iPXE ships no ``bin-*-efi/ipxe.iso`` target,
    so we build the two payloads here and let ``pack_iso`` glue
    them into a hybrid ISO with xorriso.
    """
    src = ipxe_dir / "src"
    embed = src / EMBED_FILENAME
    embed.write_text(script)
    print(f"  Wrote embed script: {embed} ({_format_size(embed.stat().st_size)})")

    # Enable iPXE's serial console for the BIOS build only.
    #
    # BIOS path: SeaBIOS uses INT 10h (video) which QEMU's
    # ``-display none`` discards, so without CONSOLE_SERIAL there
    # is nothing on the serial port for ``make smoke`` to grep.
    # Real BMC serial-over-LAN gets the same benefit.
    #
    # EFI path: OVMF (and most real UEFI firmware) already routes
    # the EFI ConOut protocol to the serial port when ``-display
    # none`` is set, and iPXE's default EFI console uses ConOut.
    # Adding CONSOLE_SERIAL on top of that produces a second writer
    # to the same serial line and every character ends up doubled
    # (literally: ``iiPPXXEE``).
    #
    # Per-platform conditional via iPXE's ``PLATFORM_pcbios`` /
    # ``PLATFORM_efi`` symbols. Drop into iPXE's
    # ``config/local/`` -- the upstream-blessed override directory
    # that's .gitignore'd from the iPXE tree.
    local_console = src / "config" / "local" / "console.h"
    local_console.parent.mkdir(parents=True, exist_ok=True)
    local_console.write_text("#if defined ( PLATFORM_pcbios )\n#define CONSOLE_SERIAL\n#endif\n")
    print(f"  Wrote console override: {local_console} (CONSOLE_SERIAL on BIOS only)")

    nproc = os.cpu_count() or 1
    print(f"  Compiling iPXE (parallel jobs: {nproc}). This typically takes 30-120s.")
    # ``NO_WERROR=1`` -- iPXE v1.21.1 predates gcc 12's stricter
    # array-bounds / stringop-overflow checks, which fire as
    # warnings in ``core/acpi.c`` and would be promoted to errors
    # by iPXE's default ``-Werror``. The escape hatch is documented
    # by iPXE upstream and only loosens the host-compiler gate; the
    # produced binaries are byte-identical to a warning-free build.
    _run(
        [
            "make",
            "-C",
            str(src),
            f"-j{nproc}",
            f"EMBED={EMBED_FILENAME}",
            "NO_WERROR=1",
            IPXE_BIOS_TARGET,
            IPXE_EFI_TARGET,
        ]
    )
    bios = src / IPXE_BIOS_TARGET
    efi = src / IPXE_EFI_TARGET
    for label, path in (("BIOS lkrn", bios), ("EFI binary", efi)):
        if not path.exists():
            raise RuntimeError(
                f"iPXE build finished but expected {label} artefact is missing: {path}\n"
                "  Usually means the iPXE upstream Makefile changed -- check\n"
                f"  that the target still exists in {IPXE_REF}."
            )
        print(f"  Built {label}: {path} ({_format_size(path.stat().st_size)})")
    return bios, efi


def build_esp_image(efi_binary: Path, dest: Path) -> None:
    """Build a FAT EFI System Partition holding the iPXE EFI binary.

    Lays out ``/EFI/BOOT/BOOTX64.EFI`` -- the well-known path UEFI
    firmware auto-loads when no explicit boot entry exists.

    Sizing: enough to fit the binary + ~1 MiB of FAT slack, rounded
    up so the image is at least 4 MiB. UEFI firmware (OVMF, real
    EDK2) only accepts the ESP as FAT32 when the cluster count is
    above the FAT32 spec floor of ~65525 -- under that, the layout
    is implicitly FAT12/16. mtools' default (no ``-F``) picks the
    right FAT type for the size; **forcing FAT32 on a small image
    produces a layout mtools tolerates but UEFI firmware correctly
    rejects** (we hit exactly that during smoke-test bring-up).
    """
    efi_size = efi_binary.stat().st_size
    image_bytes = max(4 * 1024 * 1024, ((efi_size + 1024 * 1024) // 32768 + 1) * 32768)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("wb") as fh:
        fh.truncate(image_bytes)
    print(f"  Allocated ESP image: {dest} ({_format_size(image_bytes)})")
    _run(["mformat", "-i", str(dest), "::"])
    _run(["mmd", "-i", str(dest), "::/EFI", "::/EFI/BOOT"])
    _run(["mcopy", "-i", str(dest), str(efi_binary), "::/EFI/BOOT/BOOTX64.EFI"])


def pack_iso(bios_lkrn: Path, efi_binary: Path, output: Path) -> None:
    """Pack BIOS + UEFI iPXE into a hybrid ISO via xorriso.

    The result has two El Torito boot entries -- isolinux for BIOS
    firmware, the ESP image for UEFI -- plus an isohybrid MBR so
    ``dd``-to-USB works on legacy BIOS, and a GPT entry pointing at
    the ESP so modern UEFI firmware also picks it up off USB.
    """
    output.parent.mkdir(parents=True, exist_ok=True)
    isolinux = resolve_isolinux_files()
    missing = [n for n, p in isolinux.items() if p is None]
    if missing:
        raise RuntimeError(
            "isolinux file(s) not found: " + ", ".join(missing) + "\n"
            "  Install the isolinux + syslinux-common (Debian) or syslinux\n"
            "  (Fedora) package and re-run."
        )

    stage = CACHE_DIR / "stage"
    if stage.exists():
        shutil.rmtree(stage)
    iso_root = stage / "iso"
    (iso_root / "isolinux").mkdir(parents=True)

    for name in ("isolinux.bin", "ldlinux.c32"):
        src_path = isolinux[name]
        assert src_path is not None
        shutil.copyfile(src_path, iso_root / "isolinux" / name)

    (iso_root / "isolinux" / "isolinux.cfg").write_text(
        "DEFAULT ipxe\nPROMPT 0\nTIMEOUT 1\nLABEL ipxe\n  KERNEL /ipxe.lkrn\n"
    )
    shutil.copyfile(bios_lkrn, iso_root / "ipxe.lkrn")

    esp_img = stage / "efi.img"
    build_esp_image(efi_binary, esp_img)

    # Also stage the EFI binary at /EFI/BOOT/BOOTX64.EFI directly on
    # the ISO9660 filesystem. Modern UEFI firmware (OVMF/Tianocore)
    # falls back to ISO9660-direct lookup when an El Torito UEFI
    # image isn't decoded successfully; Debian / Ubuntu / Fedora
    # installer ISOs all carry this belt-and-suspenders copy.
    iso_efi_boot = iso_root / "EFI" / "BOOT"
    iso_efi_boot.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(efi_binary, iso_efi_boot / "BOOTX64.EFI")

    isohdpfx = isolinux["isohdpfx.bin"]
    assert isohdpfx is not None
    print(f"  Building hybrid ISO with xorriso -> {output}")
    # Modern hybrid-ISO recipe (mirrors Debian-installer and
    # Ubuntu live ISOs):
    #
    #   * ``-isohybrid-mbr <isohdpfx.bin>`` -- legacy-BIOS MBR
    #     boot code, also gives BIOS-USB ``dd``-flashed media a
    #     working boot sector.
    #   * El Torito BIOS entry -- isolinux.bin loads ipxe.lkrn
    #     for BIOS firmware booting from CD.
    #   * ``-append_partition 2 0xef <efi.img>`` -- appends the
    #     ESP FAT image as a REAL PARTITION (type 0xEF) past the
    #     ISO9660 data. Combined with ``-isohybrid-gpt-basdat``
    #     this gives the resulting image a proper protective-MBR
    #     + GPT layout, so UEFI USB firmware sees the ESP via
    #     GPT auto-discovery.
    #   * El Torito UEFI entry referencing that appended partition
    #     via ``--interval:appended_partition_2:all::`` -- the
    #     same FAT image, exposed two ways (CD-ROM El Torito and
    #     USB GPT partition) without double-storing it.
    _run(
        [
            "xorriso",
            "-as",
            "mkisofs",
            "-V",
            "BOOTS_FROM",
            "-r",
            "-J",
            "-isohybrid-mbr",
            str(isohdpfx),
            "-c",
            "isolinux/boot.cat",
            "-b",
            "isolinux/isolinux.bin",
            "-no-emul-boot",
            "-boot-load-size",
            "4",
            "-boot-info-table",
            "-eltorito-alt-boot",
            "-e",
            "--interval:appended_partition_2:all::",
            "-no-emul-boot",
            "-append_partition",
            "2",
            "0xef",
            str(esp_img),
            "-isohybrid-gpt-basdat",
            "-o",
            str(output),
            str(iso_root),
        ]
    )
    print(f"  Final ISO: {output} ({_format_size(output.stat().st_size)})")


def print_done(output: Path, chain_url: str) -> None:
    """Print the post-build cheat sheet."""
    print()
    print("Done.")
    print("=====")
    print()
    print("  Write to USB stick:")
    print(f"    sudo dd if={output} of=/dev/sdX bs=4M status=progress oflag=sync")
    print("    (replace /dev/sdX with the target stick; ``lsblk`` to find it)")
    print()
    print("  Or open in Balena Etcher and select the target.")
    print()
    print("  Or attach over BMC virtual media (JetKVM / PiKVM / Supermicro iKVM):")
    print(f"    upload {output.name}, mount as virtual CD, boot target with")
    print("    BIOS/UEFI ``Boot from CD`` selected.")
    print()
    print("  What happens at boot on the target:")
    print("    1. Target firmware loads iPXE from the USB stick / virtual CD.")
    print("    2. iPXE runs the embedded script: ``dhcp`` then ``chain <URL>``.")
    print(f"    3. Server at {chain_url} returns an iPXE script.")
    print("    4. iPXE executes that script -- the server runs the show from there.")
    print()


def cmd_make(args: argparse.Namespace) -> int:
    """Run the three-step build pipeline."""
    # Force line-buffered stdout so the preflight + step
    # narration reach the terminal incrementally even when the
    # operator pipes the output (``boots-from URL | tee log``).
    # Python defaults to block-buffering for non-TTY stdout,
    # which would hide the informative narration for minutes
    # behind iPXE's ``make`` output. ``flush=True`` per-print
    # works too but is easy to forget; reconfigure once.
    sys.stdout.reconfigure(line_buffering=True)  # type: ignore[attr-defined]

    host_family = detect_host_family()
    output = Path(OUTPUT_PATH).resolve()

    print_preflight(args.chain_url, output, host_family)

    missing = check_host_tools()
    if missing:
        print("error: missing required host tools: " + ", ".join(missing), file=sys.stderr)
        print(f"  install hint: {install_hint(host_family, missing)}", file=sys.stderr)
        print(
            "  (or install ALL prerequisites incl. iPXE build extras: "
            f"{install_hint(host_family)})",
            file=sys.stderr,
        )
        return 1

    missing_isolinux = check_isolinux_files()
    if missing_isolinux:
        print(
            "error: missing required isolinux files: " + ", ".join(missing_isolinux),
            file=sys.stderr,
        )
        print(
            "  install hint: " + install_hint(host_family),
            file=sys.stderr,
        )
        print(
            "  (the isolinux + syslinux-common packages, or syslinux on Fedora)",
            file=sys.stderr,
        )
        return 1

    missing_headers = check_header_files()
    if missing_headers:
        print(
            "error: missing required headers: " + ", ".join(missing_headers),
            file=sys.stderr,
        )
        print(
            "  install hint: " + install_hint(host_family),
            file=sys.stderr,
        )
        print(
            "  (liblzma-dev on Debian / xz-devel on Fedora)",
            file=sys.stderr,
        )
        return 1

    script = render_script(args.chain_url)

    print(f"Step 1/3: Fetching iPXE source (pinned: {IPXE_REF})")
    print("-" * 70)
    ipxe_dir = ensure_ipxe_source()
    print(f"  -> {ipxe_dir}")
    print()

    print("Step 2/3: Building iPXE BIOS lkrn + UEFI binary with embedded script")
    print("-" * 70)
    bios_lkrn, efi_binary = build_ipxe_binaries(ipxe_dir, script)
    print(f"  -> {bios_lkrn}")
    print(f"  -> {efi_binary}")
    print()

    print("Step 3/3: Packing BIOS+UEFI hybrid ISO (xorriso)")
    print("-" * 70)
    pack_iso(bios_lkrn, efi_binary, output)
    print(f"  -> {output}")

    print_done(output, args.chain_url)
    return 0
