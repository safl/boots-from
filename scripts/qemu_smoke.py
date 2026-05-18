"""
Boot boots-from.iso under QEMU and assert iPXE runs the embedded script
=======================================================================

Wraps ``qemu-system-x86_64 -cdrom boots-from.iso`` with the
firmware variant requested (SeaBIOS for ``--firmware bios``,
OVMF pflash for ``--firmware uefi``), redirects the guest serial
to a per-run log, and polls the log for marker strings configured
in ``[smoke]`` until either all markers appear or the timeout
elapses.

The chain step embedded into iPXE will always fail in this
synthetic environment (``bty-server`` is not resolvable from the
QEMU usermode net), so the success signal is **iPXE printing the
"Could not chain" diagnostic and dropping into its interactive
shell**. That proves: firmware loaded iPXE -> iPXE ran the
EMBED='d script -> DHCP succeeded -> chain was attempted -> the
failure-fallback path worked.

Retargetable: False
"""

from __future__ import annotations

import logging as log
import shutil
import subprocess
import time
from argparse import ArgumentParser
from pathlib import Path


def add_args(parser: ArgumentParser) -> None:
    parser.add_argument(
        "--firmware",
        choices=["bios", "uefi"],
        required=True,
        help="Firmware path under test.",
    )
    parser.add_argument(
        "--iso",
        default="boots-from.iso",
        help="Path to the hybrid ISO under test (default: ./boots-from.iso).",
    )


def main(args, cijoe) -> int:
    cfg = cijoe.getconf("smoke", {})
    if not cfg:
        log.error("missing [smoke] section in cijoe config")
        return 1

    iso = Path(args.iso).resolve()
    if not iso.exists():
        log.error(f"iso not found: {iso} -- run ``make build`` first")
        return 1

    qemu_bin = _resolve_qemu(cfg.get("qemu_bin", "qemu-system-x86_64"))
    if qemu_bin is None:
        log.error("qemu-system-x86_64 not found on $PATH and no smoke.qemu_bin set")
        return 1

    # cijoe's report (see ``processing.artifacts_in_path``) lists
    # the contents of every dir literally named ``artifacts`` under
    # ``output_path``. Writing here gets the serial log, qemu
    # stderr, and the per-run OVMF_VARS snapshot surfaced in the
    # Artifacts tab automatically.
    workspace = Path(cijoe.output_path) / "artifacts" / f"qemu-{args.firmware}"
    workspace.mkdir(parents=True, exist_ok=True)
    serial_log = workspace / "serial.log"
    qemu_log = workspace / "qemu.log"
    for stale in (serial_log, qemu_log):
        if stale.exists():
            stale.unlink()

    ovmf_code: Path | None = None
    ovmf_vars: Path | None = None
    if args.firmware == "uefi":
        ovmf_code = Path(cfg.get("ovmf_code", "/usr/share/OVMF/OVMF_CODE_4M.fd"))
        ovmf_vars_src = Path(cfg.get("ovmf_vars", "/usr/share/OVMF/OVMF_VARS_4M.fd"))
        if not ovmf_code.exists() or not ovmf_vars_src.exists():
            log.error(
                f"OVMF firmware not found ({ovmf_code} / {ovmf_vars_src})"
                " -- install the ``ovmf`` package"
            )
            return 1
        # OVMF VARS is per-guest writable state; copy the pristine
        # template into the workspace so this run doesn't pollute
        # the system copy and concurrent runs don't trample each
        # other.
        ovmf_vars = workspace / "OVMF_VARS.fd"
        shutil.copyfile(ovmf_vars_src, ovmf_vars)

    cmd = _qemu_cmd(
        qemu_bin=qemu_bin,
        firmware=args.firmware,
        iso=iso,
        ovmf_code=ovmf_code,
        ovmf_vars=ovmf_vars,
        serial_log=serial_log,
        memory_mib=int(cfg.get("memory_mib", 256)),
    )
    log.info("Launching: " + " ".join(cmd))
    log.info(f"  guest serial -> {serial_log}")
    log.info(f"  qemu stderr  -> {qemu_log}")

    markers = [(m["key"], m["needle"]) for m in cfg.get("markers", [])]
    if not markers:
        log.error("no [[smoke.markers]] configured -- nothing to assert")
        return 1
    timeout = int(cfg.get("timeout_seconds", 90))

    # Pipe qemu's own stdout/stderr (NOT the guest's serial, which
    # goes via ``-serial file:``) to qemu.log -- captures OVMF
    # boot-device-selection diagnostics, qemu warnings, accel
    # fallback notes, anything that would otherwise vanish.
    qemu_log_fh = qemu_log.open("wb")
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=qemu_log_fh,
        stderr=subprocess.STDOUT,
    )
    try:
        seen = _wait_for_markers(serial_log, markers, timeout)
    finally:
        _terminate(proc)
        qemu_log_fh.close()

    _emit_log(serial_log, "guest serial output (iPXE / EDK2 console)")
    _emit_log(qemu_log, "qemu stderr (third-party / firmware diagnostics)")

    missing = [k for k, v in seen.items() if not v]
    if missing:
        log.error(f"smoke FAILED ({args.firmware}); missing markers: {', '.join(missing)}")
        return 1
    log.info(f"smoke PASSED ({args.firmware})")
    return 0


# ---------- qemu command builder -----------------------------------------


def _qemu_cmd(
    *,
    qemu_bin: str,
    firmware: str,
    iso: Path,
    ovmf_code: Path | None,
    ovmf_vars: Path | None,
    serial_log: Path,
    memory_mib: int,
) -> list[str]:
    """Build the qemu-system-x86_64 command line.

    ``accel=kvm:tcg`` prefers KVM (HW-accelerated) when /dev/kvm is
    accessible and silently falls back to TCG (software emulation)
    when it isn't -- the smoke test runs in either mode.
    ``-no-reboot`` plus the iPXE shell-fallback ensures the guest
    parks at the iPXE prompt rather than triple-faulting into a
    reboot loop, so the marker-wait completes deterministically.

    UEFI mode loads OVMF as a split pair (CODE read-only, VARS
    writable per-guest), which is the modern OVMF distribution
    pattern. Loading CODE alone leaves OVMF unable to write boot
    variables and may never reach BDS.
    """
    cmd: list[str] = [
        qemu_bin,
        "-machine",
        "q35,accel=kvm:tcg",
        "-cpu",
        "host" if firmware == "uefi" else "max",
        "-m",
        str(memory_mib),
        "-cdrom",
        str(iso),
        "-boot",
        "d",
        "-serial",
        f"file:{serial_log}",
        "-display",
        "none",
        "-no-reboot",
        "-net",
        "nic,model=virtio",
        "-net",
        "user",
    ]
    if firmware == "uefi":
        assert ovmf_code is not None and ovmf_vars is not None
        cmd[1:1] = [
            "-drive",
            f"if=pflash,format=raw,unit=0,readonly=on,file={ovmf_code}",
            "-drive",
            f"if=pflash,format=raw,unit=1,file={ovmf_vars}",
        ]
    return cmd


def _resolve_qemu(configured: str) -> str | None:
    """Return ``configured`` if it exists, else look up qemu-system-x86_64
    on $PATH, else None."""
    if Path(configured).exists():
        return configured
    return shutil.which("qemu-system-x86_64")


# ---------- marker watching ----------------------------------------------


def _wait_for_markers(
    log_path: Path,
    markers: list[tuple[str, str]],
    timeout: int,
) -> dict[str, bool]:
    """Tail ``log_path`` until every marker's needle has appeared at
    least once, or ``timeout`` seconds have passed.

    Polling-with-deadline rather than event-driven because QEMU
    writes serial output to a file and our markers are coarse
    (a few per boot). 1s poll keeps CPU at zero while staying
    responsive enough that wall clock matches what we'd see by
    eyeballing.
    """
    seen = {key: False for key, _ in markers}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not all(seen.values()):
        if log_path.exists():
            body = log_path.read_text(errors="replace")
            for key, needle in markers:
                if not seen[key] and needle in body:
                    log.info(f"  + {key}: matched {needle!r}")
                    seen[key] = True
        if all(seen.values()):
            break
        time.sleep(1)
    return seen


def _emit_log(path: Path, label: str) -> None:
    """Replay a captured log into cijoe's logging stream so the
    report.html includes it. Without this, qemu's stdout/stderr
    and the guest serial output land on disk but never surface in
    the cijoe report (which only renders things invoked via
    ``cijoe.run_*()``).
    """
    log.info(f"--- {label} ({path}) ---")
    if not path.exists() or path.stat().st_size == 0:
        log.info("  (empty)")
        return
    for line in path.read_text(errors="replace").splitlines():
        log.info(f"  | {line}")


def _terminate(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
