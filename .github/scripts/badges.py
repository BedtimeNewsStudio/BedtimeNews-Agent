"""Render text-only README badges with continuous outer corners."""

import math
import sys
from html import escape
from pathlib import Path

# Background and foreground pairs with at least 4.5:1 contrast.
GREEN = ("#44BB00", "#1F2328")
RED = ("#E05D44", "#090C10")
AMBER = ("#D97706", "#1F2328")
GRAY = ("#6E7781", "#FFFFFF")
BLUE = ("#2563EB", "#FFFFFF")

# Verdana 10px advances for ASCII, regular then bold, for font-free CI.
# fmt: off
METRICS = [
  [
    3.5156, 3.9355, 4.5898, 8.1836, 6.3574, 10.7617, 7.2656, 2.6855, 4.541,
    4.541, 6.3574, 8.1836, 3.6377, 4.541, 3.6377, 4.541, 6.3574, 6.3574, 6.3574,
    6.3574, 6.3574, 6.3574, 6.3574, 6.3574, 6.3574, 6.3574, 4.541, 4.541,
    8.1836, 8.1836, 8.1836, 5.4541, 10, 6.8359, 6.8555, 6.9824, 7.7051, 6.3232,
    5.7471, 7.7539, 7.5146, 4.209, 4.5459, 6.9287, 5.5664, 8.4277, 7.4805,
    7.8711, 6.0303, 7.8711, 6.9531, 6.8359, 6.1621, 7.3193, 6.8359, 9.8877,
    6.8506, 6.1523, 6.8506, 4.541, 4.541, 4.541, 8.1836, 6.3574, 6.3574, 6.0059,
    6.2305, 5.21, 6.2305, 5.957, 3.5156, 6.2305, 6.3281, 2.7441, 3.4424, 5.918,
    2.7441, 9.7266, 6.3281, 6.0693, 6.2305, 6.2305, 4.2676, 5.21, 3.9404,
    6.3281, 5.918, 8.1836, 5.918, 5.918, 5.2539, 6.3477, 4.541, 6.3477, 8.1836,
  ],
  [
    3.418, 4.0234, 5.874, 8.6719, 7.1094, 12.7197, 8.623, 3.3203, 5.4346,
    5.4346, 7.1094, 8.6719, 3.6133, 4.7998, 3.6133, 6.8945, 7.1094, 7.1094,
    7.1094, 7.1094, 7.1094, 7.1094, 7.1094, 7.1094, 7.1094, 7.1094, 4.0234,
    4.0234, 8.6719, 8.6719, 8.6719, 6.167, 9.6387, 7.7637, 7.6172, 7.2363,
    8.3008, 6.8311, 6.5039, 8.1104, 8.374, 5.459, 5.5518, 7.71, 6.3721, 9.4775,
    8.4668, 8.501, 7.3291, 8.501, 7.8223, 7.1045, 6.8164, 8.1201, 7.6367,
    11.2842, 7.6367, 7.3682, 6.9189, 5.4346, 6.8945, 5.4346, 8.6719, 7.1094,
    7.1094, 6.6797, 6.9922, 5.8838, 6.9922, 6.6406, 4.2236, 6.9922, 7.124,
    3.418, 4.0283, 6.709, 3.418, 10.5811, 7.124, 6.8652, 6.9922, 6.9922, 4.9707,
    5.9326, 4.5557, 7.124, 6.499, 9.7949, 6.6895, 6.5088, 5.9668, 7.1094,
    5.4346, 7.1094, 8.6719,
  ],
]
# fmt: on


def segment_width(text, bold, scale):
    if not text:
        return 0
    widths = METRICS[bold]
    advance = sum(widths[ord(c) - 32] if " " <= c <= "~" else 10 for c in text)
    return math.ceil((24 + advance + 1.1 * len(text)) * scale)


def badge(label, value, colors, height=28):
    label, value = label.upper(), value.upper()
    bg, fg = colors
    scale = height / 28
    split = segment_width(label, False, scale)
    width = split + segment_width(value, True, scale)
    # Cubic transitions ease into a 6px central arc. Mirror the path for
    # the right side and overlap the join by 1px to avoid antialiasing gaps.
    edge = (
        "M10.2 0C5.6779 0 4.3078 0 2.865 0.8842A6 6 0 0 0 0.8842 2.865"
        f"C0 4.3078 0 5.6779 0 10.2V{height - 10.2:g}"
        f"C0 {height - 5.6779:g} 0 {height - 4.3078:g} 0.8842 {height - 2.865:g}"
        f"A6 6 0 0 0 2.865 {height - 0.8842:g}"
        f"C4.3078 {height:g} 5.6779 {height:g} 10.2 {height:g}"
    )

    def side(length, fill, transform=""):
        return f'<path fill="{fill}" {transform}d="{edge}H{length}V0Z"/>'

    def text(word, start, end, fill, weight):
        return (
            f'<text x="{(start + end) / 2:g}" y="{height * 0.625:g}" '
            f'textLength="{end - start - 24 * scale:.6f}" '
            'lengthAdjust="spacingAndGlyphs" '
            f'font-weight="{weight}" fill="{fill}">{escape(word)}</text>'
        )

    title = escape(f"{label} · {value}" if label else value)
    left = split or width // 2
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" role="img" aria-label="{title}" '
        f'width="{width}" height="{height}" viewBox="0 0 {width} {height}">\n'
        f"<title>{title}</title>\n"
        + side(width - left + 1, bg, f'transform="translate({width} 0) scale(-1 1)" ')
        + side(left, "#1F2328" if label else bg)
        + '<g text-anchor="middle" font-family="Verdana,Geneva,DejaVu Sans,sans-serif" '
        + f'font-size="{10 * scale:g}" letter-spacing="{1.1 * scale:g}" '
        + 'text-rendering="geometricPrecision">'
        + (text(label, 0, split, "#FFFFFF", 400) if label else "")
        + text(value, split, width, fg, 700)
        + "</g></svg>\n"
    )


def status(label, conclusion):
    if conclusion == "success":
        return badge(label, "passing", GREEN)
    if conclusion in {"failure", "timed_out", "action_required", "startup_failure"}:
        return badge(label, "failing", RED)
    if conclusion in {None, "pending", "queued", "in_progress", "waiting"}:
        return badge(label, "pending", AMBER)
    return badge(label, conclusion or "unknown", GRAY)


if __name__ == "__main__":
    ci, release, version = sys.argv[1:]
    Path("ci.svg").write_text(status("CI", ci))
    Path("release.svg").write_text(status("Release", release))
    Path("ghcr.svg").write_text(
        badge("ghcr.io", version or "unknown", BLUE if version else GRAY)
    )
