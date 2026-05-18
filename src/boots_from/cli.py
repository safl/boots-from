"""boots-from CLI.

One positional argument, one output file. That's the whole
surface. Anything else (custom output filename, custom embedded
script, self-signed CA bundle, alternate iPXE source) is rebake-
territory: change the URL, rebuild, ``mv`` the output if you
want a different name.

    boots-from <chain-url>     -- writes ./boots-from.iso

The CLI is **deliberately verbose**: every assumption (host OS
family, architecture, iPXE pin, network egress requirements),
every external tool it calls (git / make / gcc / perl / xorriso
/ mformat), every file it touches (cache dir, embed script,
iPXE build output, final ISO) is surfaced before any work
starts. Operators on Linux native or WSL2 of Debian / Ubuntu /
Fedora should be able to read the build log top-to-bottom and
know exactly what happened.

The project's bet: simplicity scales further than configurability.
Every flag is a test surface + a documentation surface + a
"what does this option do" question for new users. Resist them
until a real need shows up.
"""

from __future__ import annotations

import argparse
import sys

import boots_from
from boots_from import build


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="boots-from",
        description=(
            "Build a bootable image that loads iPXE and chains to the "
            "URL you pass. The URL is baked into the iPXE binary at "
            "build time. Output is a hybrid ISO at "
            "``./boots-from.iso`` -- bootable on JetKVM / PiKVM / "
            "Supermicro iKVM virtual media AND as a USB stick after "
            "``dd``. Writing the ISO to a device is out of scope: pipe "
            "to dd, point Balena Etcher at the output, or hand it to "
            "``bty flash``."
        ),
        epilog=(
            "Example:\n"
            "  boots-from https://bty-server/boot\n"
            "\n"
            "Writing the ISO to a USB stick afterwards:\n"
            "  sudo dd if=boots-from.iso of=/dev/sdX bs=4M status=progress\n"
            "  -- or open the ISO in Balena Etcher and pick the target --\n"
            "  -- or attach the ISO over BMC virtual media (JetKVM / PiKVM / IPMI)"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "chain_url",
        help=(
            "URL the embedded iPXE script will chain on boot, e.g. "
            "``https://my-bootserver.example/boot``. The server should "
            "respond with an iPXE script."
        ),
    )
    p.add_argument(
        "--version",
        action="version",
        version=f"boots-from {boots_from.__version__}",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    return build.cmd_make(args)


if __name__ == "__main__":  # pragma: no cover - script entry
    sys.exit(main())
