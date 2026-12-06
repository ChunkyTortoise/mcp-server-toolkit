"""Run the README demo commands and render their real output as a PNG.

Usage: uv run --with pillow python scripts/render_terminal_demo.py
Needs Pillow (the uv command above supplies it). Each command in COMMANDS is run from the
repository root and its output is drawn verbatim. The PNG and a plain-text sidecar
(terminal-demo.txt, pytest duration removed so it is stable between runs) come from one
capture, and tests/gates/test_gate_safety.py fails when the sidecar's xfailed count
differs from len(KNOWN_GAPS). Rerun it whenever the output changes.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "assets" / "terminal-demo.png"
SIDECAR = OUT.with_suffix(".txt")
# The pytest summary ends with a wall-clock duration that changes on every run.
DURATION = re.compile(r" in \d+(?:\.\d+)?s$")

COMMANDS = [
    "uv run python examples/guarded_tool.py",
    "uv run pytest tests/gates/test_gate_safety.py -q -p no:warnings",
]
# (regex, hex colour) applied per line: green for an allowed call and a passing run,
# red for the refused forged token.
HIGHLIGHTS = [
    (r"Unauthorized", "#f07178"),
    (r"shipped| passed", "#98c379"),
]

BG, FG, PROMPT = "#1e1e1e", "#d4d4d4", "#e5c07b"
FONTS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/System/Library/Fonts/Menlo.ttc",
    "/Library/Fonts/Menlo.ttc",
    "C:/Windows/Fonts/consola.ttf",
]
SIZE, PAD, LINE = 15, 24, 21


def font() -> ImageFont.ImageFont:
    for path in FONTS:
        if Path(path).exists():
            return ImageFont.truetype(path, SIZE)
    return ImageFont.load_default(SIZE)


def run(cmd: str) -> list[str]:
    # The gate test skips its sidecar check when it sees this variable, so a stale
    # sidecar cannot block the run that replaces it.
    env = {**os.environ, "TERMINAL_DEMO_RENDER": "1"}
    done = subprocess.run(
        cmd, shell=True, cwd=ROOT, capture_output=True, text=True, check=True, env=env
    )
    return [line.rstrip() for line in done.stdout.splitlines()]


def colour(line: str) -> str:
    for pattern, hex_colour in HIGHLIGHTS:
        if re.search(pattern, line):
            return hex_colour
    return FG


def main() -> None:
    lines: list[tuple[str, str]] = []
    for cmd in COMMANDS:
        lines.append((f"$ {cmd}", PROMPT))
        lines.extend((text, colour(text)) for text in run(cmd))
    f = font()
    width = max(int(f.getlength(text)) for text, _ in lines) + 2 * PAD
    height = len(lines) * LINE + 2 * PAD + 18
    img = Image.new("RGB", (width, height), BG)
    draw = ImageDraw.Draw(img)
    for i, dot in enumerate(("#ff5f56", "#ffbd2e", "#27c93f")):
        draw.ellipse((PAD + i * 20, 12, PAD + i * 20 + 11, 23), fill=dot)
    y = PAD + 18
    for text, fill in lines:
        draw.text((PAD, y), text, font=f, fill=fill)
        y += LINE
    OUT.parent.mkdir(parents=True, exist_ok=True)
    img.save(OUT, optimize=True)
    SIDECAR.write_text("".join(f"{DURATION.sub('', text)}\n" for text, _ in lines))
    print(f"wrote {OUT.relative_to(ROOT)} ({width}x{height})")
    print(f"wrote {SIDECAR.relative_to(ROOT)} ({len(lines)} lines)")


if __name__ == "__main__":
    main()
