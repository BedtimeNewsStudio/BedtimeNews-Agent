import sys
from html import escape
from pathlib import Path

GREEN = ("#dafbe1", "#116329", "#aceebb")
RED = ("#ffebe9", "#a40e26", "#ffcecb")
GRAY = ("#f6f8fa", "#59636e", "#d1d9e0")


def badge(label, width, palette=GREEN):
    fill, ink, border = palette
    text = escape(label)
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="22" role="img" aria-label="{text}">
  <title>{text}</title>
  <rect x=".5" y=".5" width="{width - 1}" height="21" rx="6" fill="{fill}" stroke="{border}"/>
  <text x="50%" y="15" text-anchor="middle" fill="{ink}" font-family="Arial, sans-serif" font-weight="bold" font-size="12">{text}</text>
</svg>
"""


def status(label, conclusion):
    if conclusion == "success":
        word, colors = "passing", GREEN
    elif conclusion in {"failure", "timed_out", "action_required", "startup_failure"}:
        word, colors = "failing", RED
    else:
        word, colors = ("pending" if conclusion == "pending" else "incomplete"), GRAY
    width = {"passing": 89, "failing": 82, "pending": 89, "incomplete": 107}[word]
    return badge(f"{label} · {word}", width + (34 if label == "Release" else 0), colors)


if __name__ == "__main__":
    ci, release, version = sys.argv[1:]
    Path("ci.svg").write_text(status("CI", ci))
    Path("release.svg").write_text(status("Release", release))
    version = version or "unknown"
    Path("ghcr.svg").write_text(badge(f"ghcr.io · {version}", 78 + 7 * len(version)))
