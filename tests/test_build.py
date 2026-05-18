"""Tests for the script-rendering + host-detection + dep-probe surfaces.

The iPXE build itself (clone + ``make`` + xorriso pack) is
covered end-to-end by ``make build`` locally and the
``bake-iso`` GitHub Actions job -- running it from a unit
test would clone iPXE and shell out to gcc, which is the
wrong scale for pytest. What this file covers:

* The embedded iPXE script template (it's the load-bearing
  piece of the build -- get this wrong and every artefact
  fails at boot).
* Host-family detection from /etc/os-release + install-hint
  generation per distro.
* The dependency probes (``resolve_isolinux_files``,
  ``check_isolinux_files``, ``check_header_files``) that the
  preflight uses to surface missing prerequisites.
* The three ``cmd_make`` error-bail branches (missing $PATH
  tool, missing isolinux file, missing header) -- each must
  exit non-zero with a stderr install-hint, not crash mid-
  compile half a minute later.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from boots_from.build import (
    REQUIRED_TOOLS,
    check_header_files,
    check_isolinux_files,
    cmd_make,
    detect_host_family,
    install_hint,
    render_script,
    resolve_isolinux_files,
)


def test_render_script_includes_chain_url() -> None:
    """The template renders a ``chain`` command for the given URL."""
    s = render_script("https://example.org/boot")
    assert s.startswith("#!ipxe\n")
    assert "chain https://example.org/boot" in s
    assert "shell" in s  # fallback prompt on failure
    assert s.endswith("\n")


def test_render_script_starts_with_dhcp() -> None:
    """The first executable line is ``dhcp`` so iPXE acquires an IP
    before chaining. Without this, the chain step would fail with
    ``no network`` on most boots.
    """
    s = render_script("https://example.org/boot")
    lines = [line for line in s.splitlines() if line and not line.startswith(("#", "#!", ":"))]
    assert lines[0] == "dhcp || goto failed", lines


def test_render_script_url_with_query_string_round_trips() -> None:
    """A chain URL with query params survives unchanged -- iPXE's
    parser handles ``http://x?y=z`` fine and we should not be
    url-encoding it.
    """
    url = "https://srv/boot?token=abc&kind=usb"
    s = render_script(url)
    assert f"chain {url}" in s


def test_detect_host_family_debian(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reading an Ubuntu-style ``os-release`` returns ``"debian"``."""
    osr = tmp_path / "os-release"
    osr.write_text('NAME="Ubuntu"\nID=ubuntu\nID_LIKE=debian\n')
    monkeypatch.setattr(
        "boots_from.build.Path", lambda p: osr if p == "/etc/os-release" else Path(p)
    )
    assert detect_host_family() == "debian"


def test_detect_host_family_fedora(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reading a Fedora-style ``os-release`` returns ``"fedora"``."""
    osr = tmp_path / "os-release"
    osr.write_text("ID=fedora\n")
    monkeypatch.setattr(
        "boots_from.build.Path", lambda p: osr if p == "/etc/os-release" else Path(p)
    )
    assert detect_host_family() == "fedora"


def test_install_hint_debian_full() -> None:
    """The full Debian install hint lists every iPXE build prereq.

    Includes ``build-essential`` (covers make+gcc), ``perl``,
    ``xorriso``, ``mtools``, ``isolinux`` (BIOS El Torito boot
    sector + isohybrid MBR), ``syslinux-common`` (ldlinux.c32
    isolinux 6.x runtime), and ``liblzma-dev`` (iPXE's xz
    compression).
    """
    hint = install_hint("debian")
    assert hint.startswith("sudo apt-get install -y ")
    for pkg in (
        "build-essential",
        "perl",
        "xorriso",
        "mtools",
        "isolinux",
        "syslinux-common",
        "liblzma-dev",
    ):
        assert pkg in hint, f"{pkg} missing from {hint!r}"


def test_install_hint_fedora_full() -> None:
    """The Fedora install hint uses dnf + Fedora-specific package names."""
    hint = install_hint("fedora")
    assert hint.startswith("sudo dnf install -y ")
    for pkg in ("make", "gcc", "perl", "xorriso", "mtools", "syslinux", "xz-devel"):
        assert pkg in hint, f"{pkg} missing from {hint!r}"


def test_install_hint_subset_only_lists_relevant_packages() -> None:
    """Asking for the hint for a single missing tool returns
    only that tool's package, not the whole list -- so the
    error message can be specific to what's actually missing.
    """
    hint = install_hint("debian", ["xorriso"])
    assert "xorriso" in hint
    assert "perl" not in hint


def test_install_hint_unknown_host_lists_tool_names() -> None:
    """On an unrecognised distro we can't suggest a package
    manager, but we can at least name the required tools.
    """
    hint = install_hint("unknown")
    for tool in REQUIRED_TOOLS:
        assert tool in hint


def test_resolve_isolinux_files_picks_first_match(tmp_path: Path) -> None:
    """Each named file is resolved against ``search_paths`` in order;
    the first hit wins. Mimics the Debian vs. Fedora layout split
    where some files live in /usr/lib/ISOLINUX and others in
    /usr/lib/syslinux/modules/bios -- we search both, file-by-file.
    """
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "isolinux.bin").write_bytes(b"")
    (second / "ldlinux.c32").write_bytes(b"")
    found = resolve_isolinux_files(
        files=("isolinux.bin", "ldlinux.c32"),
        search_paths=(str(first), str(second)),
    )
    assert found["isolinux.bin"] == first / "isolinux.bin"
    assert found["ldlinux.c32"] == second / "ldlinux.c32"


def test_resolve_isolinux_files_returns_none_for_missing(tmp_path: Path) -> None:
    """Unfound files map to ``None`` so callers can name what's absent
    rather than silently substituting an empty Path."""
    empty = tmp_path / "empty"
    empty.mkdir()
    found = resolve_isolinux_files(
        files=("isolinux.bin",),
        search_paths=(str(empty),),
    )
    assert found == {"isolinux.bin": None}


def test_check_isolinux_files_lists_missing_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """``check_isolinux_files`` reports names (not paths) so the error
    message reads like the package contents, not a filesystem dump.
    """
    monkeypatch.setattr(
        "boots_from.build.resolve_isolinux_files",
        lambda: {"isolinux.bin": Path("/x/isolinux.bin"), "ldlinux.c32": None},
    )
    assert check_isolinux_files() == ["ldlinux.c32"]


def test_check_header_files_reports_only_missing(tmp_path: Path) -> None:
    """``check_header_files`` returns the subset that doesn't exist on
    disk -- the build dies mid-compile without lzma.h, so probing it
    up-front is the verbose-preflight ethos applied to a header file
    rather than a $PATH command."""
    present = tmp_path / "present.h"
    present.write_text("")
    missing = check_header_files((str(present), "/definitely/does/not/exist.h"))
    assert missing == ["/definitely/does/not/exist.h"]


def _stub_namespace(url: str = "https://example.org/boot") -> argparse.Namespace:
    return argparse.Namespace(chain_url=url)


def test_cmd_make_bails_on_missing_tools(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing $PATH tool exits 1 with the tool name + apt/dnf hint
    in stderr -- before any iPXE clone or compile is attempted."""
    monkeypatch.setattr("boots_from.build.detect_host_family", lambda: "debian")
    monkeypatch.setattr("boots_from.build.check_host_tools", lambda: ["xorriso"])
    rc = cmd_make(_stub_namespace())
    captured = capsys.readouterr()
    assert rc == 1
    assert "xorriso" in captured.err
    assert "apt-get install" in captured.err


def test_cmd_make_bails_on_missing_isolinux(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Missing isolinux files exit 1 with the file name + a hint that
    names both isolinux + syslinux-common (the split-package gotcha
    on Debian)."""
    monkeypatch.setattr("boots_from.build.detect_host_family", lambda: "debian")
    monkeypatch.setattr("boots_from.build.check_host_tools", lambda: [])
    monkeypatch.setattr("boots_from.build.check_isolinux_files", lambda: ["ldlinux.c32"])
    rc = cmd_make(_stub_namespace())
    captured = capsys.readouterr()
    assert rc == 1
    assert "ldlinux.c32" in captured.err
    assert "isolinux + syslinux-common" in captured.err


def test_cmd_make_bails_on_missing_headers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Missing liblzma header exits 1 with the path + liblzma-dev hint
    -- catches the gap the GHA bake-iso would otherwise hit 30+ seconds
    into the compile."""
    monkeypatch.setattr("boots_from.build.detect_host_family", lambda: "debian")
    monkeypatch.setattr("boots_from.build.check_host_tools", lambda: [])
    monkeypatch.setattr("boots_from.build.check_isolinux_files", lambda: [])
    monkeypatch.setattr("boots_from.build.check_header_files", lambda: ["/usr/include/lzma.h"])
    rc = cmd_make(_stub_namespace())
    captured = capsys.readouterr()
    assert rc == 1
    assert "/usr/include/lzma.h" in captured.err
    assert "liblzma-dev" in captured.err
