"""One-shot helper: crop the boots out of the bty mascot PNG.

Run once during project setup to produce ``_static/boots-mascot.png``
from a canonical ``bty-mascot.png``. After that, the cropped image
lives in the repo and this script is documentation of how it was
made.

Requires ``Pillow`` (already pulled in by ``uv sync --all-extras``;
the project's ``[mascot]`` optional dep covers this).

Usage:

    python scripts/extract_boots.py \\
        --source path/to/bty-mascot.png \\
        --output _static/boots-mascot.png

The bty mascot is a 2000x2000 PNG of a blue bat character;
the boots occupy roughly the bottom quarter, centred. Default
crop box (550, 1430, 1450, 1820) captures both grey laced
boots + the lower legs + a hint of wing on each side without
the body / face / arms.

Adjust the crop box if the source mascot dimensions change
(the bty mascot can refresh independently; if a future
revision changes proportions, recompute the box).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    description = (__doc__ or "extract_boots").splitlines()[0]
    p = argparse.ArgumentParser(description=description)
    p.add_argument(
        "--source",
        type=Path,
        required=True,
        help="Path to canonical bty-mascot.png (or any 600x600 mascot variant).",
    )
    p.add_argument(
        "--output",
        type=Path,
        default=Path("_static/boots-mascot.png"),
        help="Where to save the cropped boots-mascot.png.",
    )
    p.add_argument(
        "--box",
        type=lambda s: tuple(int(n) for n in s.split(",")),
        default=(160, 410, 460, 600),
        help="Crop box (left,top,right,bottom). Default: 160,410,460,600.",
    )
    args = p.parse_args(argv)

    try:
        from PIL import Image
    except ImportError:
        print(
            "Pillow not installed. Install via:\n"
            "    uv sync --all-extras\n"
            "(pulls in the project's [mascot] optional dep -- Pillow.)",
            file=sys.stderr,
        )
        return 1

    if not args.source.is_file():
        print(f"source PNG not found: {args.source}", file=sys.stderr)
        return 1

    src = Image.open(args.source)
    print(f"source: {args.source} ({src.size[0]}x{src.size[1]}, {src.mode})")
    cropped = src.crop(args.box)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    cropped.save(args.output)
    print(f"wrote:  {args.output} ({cropped.size[0]}x{cropped.size[1]})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
