"""Generate a bespoke 512x512 RGB PNG profile avatar (Python 3.13 stdlib only, zero Pillow).

Draws a clean geometric compass-and-probability-shield emblem ("Quinto Certainty Desk")
in deep navy, teal, and gold, well under predicted.gg's 512 KiB PNG limit.
"""

from __future__ import annotations

import math
from pathlib import Path
import struct
import zlib


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def render_avatar_png(size: int = 512) -> bytes:
    cx = (size - 1) / 2.0
    cy = (size - 1) / 2.0
    rows: list[bytes] = []

    for y in range(size):
        row = bytearray([0])  # filter type 0 (None)
        dy = (y - cy) / (size * 0.5)
        for x in range(size):
            dx = (x - cx) / (size * 0.5)
            r = math.hypot(dx, dy)
            ang = math.atan2(dy, dx)

            # Deep obsidian-navy radial background
            t_bg = min(1.0, r / 1.35)
            red = int(11 + 14 * (1.0 - t_bg))
            grn = int(20 + 26 * (1.0 - t_bg))
            blu = int(38 + 34 * (1.0 - t_bg))

            # Subtle probability calibration rings
            if abs(r - 0.84) < 0.012 or abs(r - 0.64) < 0.008:
                red, grn, blu = 32, 82, 112

            # Outer gold precision dial ring
            if 0.74 <= r <= 0.785:
                red, grn, blu = 218, 178, 88

            # Compass tick marks on the dial
            if 0.68 <= r <= 0.74:
                step = abs(((ang + math.pi) % (math.pi / 6.0)) - (math.pi / 12.0))
                if step < 0.022:
                    red, grn, blu = 96, 198, 186

            # Central emerald-teal diamond shield (calibrated convergence)
            manh = abs(dx) + abs(dy)
            if manh <= 0.44:
                shade = max(0.0, 1.0 - manh / 0.44)
                red = int(18 + 24 * shade)
                grn = int(138 + 68 * shade)
                blu = int(142 + 54 * shade)
            if 0.44 < manh <= 0.475:
                red, grn, blu = 236, 198, 108

            # Inner golden certainty needle pointing upward (p -> 1.00)
            if abs(dx) < 0.032 * (1.0 - max(0.0, (-dy) / 0.36)) and -0.34 <= dy <= 0.04:
                red, grn, blu = 250, 224, 140
            if r <= 0.075:
                red, grn, blu = 248, 214, 118
            if r <= 0.032:
                red, grn, blu = 14, 28, 48

            row.extend((red, grn, blu))
        rows.append(bytes(row))

    raw = b"".join(rows)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)  # 8-bit RGB
    idat = zlib.compress(raw, level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def main() -> int:
    out_path = Path("avatars/quinto_certainty_desk.png")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    png = render_avatar_png(512)
    out_path.write_bytes(png)
    print(f"Generated {out_path} ({len(png)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
