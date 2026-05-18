"""boots-from -- make a bootable image that loads iPXE and chains to a URL.

The chain URL is baked into the iPXE binary at build time (via
iPXE's ``EMBED=`` mechanism). Output is a hybrid ISO, bootable on
BMC virtual media (JetKVM / PiKVM / Supermicro iKVM) AND as a USB
stick after ``dd``.
"""

from __future__ import annotations

try:
    from importlib.metadata import version as _pkg_version

    __version__ = _pkg_version("boots-from")
except Exception:  # pragma: no cover - editable / not-installed
    __version__ = "0.0.0.dev0"

__all__ = ["__version__"]
