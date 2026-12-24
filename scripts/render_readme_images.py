"""Render the README pictures and the social card from a real run of the database example.

Usage:
    uv run --with playwright python scripts/render_readme_images.py             # render
    uv run python scripts/render_readme_images.py --check                       # verify, no browser
    uv run --with playwright python scripts/render_readme_images.py --proof 324 --out DIR

Rendering uses an installed Google Chrome. ``--check`` runs examples/database_query_usage.py
and exits 1 when the SQL or the refusal in the pictures differs from that run, when the
refused query reached the client, or when a PNG no longer matches docs/assets/src/images.json.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import sys
from html import escape
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "docs" / "assets"
SRC = ASSETS / "src"
MANIFEST = SRC / "images.json"
EXAMPLE = ROOT / "examples" / "database_query_usage.py"

# The text drawn in the pictures. MARKED is the only text that ever gets the yellow marker.
SQL_LINES = ("WITH d AS (", "  DELETE FROM items RETURNING *", ") SELECT * FROM d")
MARKED = "DELETE FROM items RETURNING *"
REFUSAL = "Query refused: only one read-only statement is allowed"
OUTCOME = "Refused before it reached the database"

# The database server in HTTP mode: a bad token gets HTTP 401, a missing scope HTTP 403.
STEPS = (
    ("Agent calls a tool", "tools/call over HTTP", ""),
    ("Is the token valid?", "signature, expiry, audience", "No: Unauthorized"),
    ("Does it carry the scope?", "for example db:read", "No: Forbidden"),
    ("Is the caller under the limit?", "60 calls a minute by default", "No: Rate limited"),
    ("Is the SQL one plain read?", "sqlglot parses the statement", "No: Query refused"),
    ("Postgres runs it", "READ ONLY, with a row cap", ""),
)

THEMES = {
    "light": {
        "surface": "#f3f5f4",
        "ink": "#14212b",
        "quiet": "#51606b",
        "stop": "#b3261e",
        "line": "#cdd5d8",
    },
    "dark": {
        "surface": "#14212b",
        "ink": "#e8eef0",
        "quiet": "#a9b7bf",
        "stop": "#ff9a8f",
        "line": "#3b4b57",
    },
}
FONTS = (("Plex Sans", 400), ("Plex Sans", 600), ("Plex Mono", 400))


def _page(theme: str, width: int, height: int, body: str) -> str:
    colors = THEMES[theme]
    faces = "".join(
        f"@font-face{{font-family:'{family}';font-weight:{weight};src:url(data:font/woff2;base64,"
        + base64.b64encode(
            (SRC / "fonts" / f"{family.lower().replace(' ', '-')}-{weight}.woff2").read_bytes()
        ).decode()
        + ")}"
        for family, weight in FONTS
    )
    return f"""<!doctype html><meta charset="utf-8"><style>{faces}
*{{box-sizing:border-box;margin:0}}
body{{width:{width}px;height:{height}px;background:{colors["surface"]};color:{colors["ink"]};
  font:400 25px/1.35 'Plex Sans'}}
b{{font-weight:600}} p{{margin:0}}
.mono{{font-family:'Plex Mono'}}
.paper{{background:#fff;color:#14212b;border:1px solid {colors["line"]}}}
.sql{{white-space:pre;font-size:28px;line-height:1.55;padding:26px 28px}}
mark{{background:#f2d13d;color:#14212b;padding:3px 2px}}
.stop{{color:{colors["stop"]};font-weight:600}}
.quiet{{color:{colors["quiet"]}}}
.step{{display:flex;align-items:center;gap:10px}}
.step .paper{{width:412px;flex-shrink:0;padding:10px 16px}}
.step b{{display:block;font-size:27px;line-height:1.25}}
.step span{{color:#51606b;font-size:27px;line-height:1.3}}
.dash{{width:16px;flex-shrink:0;height:2px;background:{colors["stop"]}}}
.join{{position:relative;width:2px;height:24px;margin-left:205px;background:{colors["quiet"]}}}
.join::after{{content:'';position:absolute;left:-6px;bottom:0;border:7px solid transparent;
  border-top:10px solid {colors["quiet"]};border-bottom:0}}
</style><body>{body}</body>"""


def _sql() -> str:
    text = escape("\n".join(SQL_LINES))
    return f'<div class="paper mono sql">{text.replace(MARKED, f"<mark>{MARKED}</mark>")}</div>'


def _hero(theme: str) -> str:
    body = f"""<div style="padding:36px">
<p style="font-size:28px;font-weight:600;margin-bottom:16px">Query sent to a read-only tool</p>
{_sql()}
<p class="stop" style="font-size:34px;line-height:1.2;margin-top:28px">{OUTCOME}</p>
<p class="mono" style="line-height:1.4;margin-top:14px">{REFUSAL}</p></div>"""
    return _page(theme, 720, 464, body)


def _request_path(theme: str) -> str:
    rows = []
    for title, detail, refusal in STEPS:
        side = f'<div class="dash"></div><p class="stop">{refusal}</p>' if refusal else ""
        rows.append(
            f'<div class="step"><div class="paper"><b>{title}</b><span>{detail}</span></div>'
            f"{side}</div>"
        )
    body = f'<div style="padding:28px 10px 28px 28px">{"<div class=join></div>".join(rows)}</div>'
    return _page(theme, 720, 730, body)


def _social() -> str:
    body = f"""<div style="padding:64px;height:640px;display:flex;gap:56px;align-items:center">
<div style="width:470px"><p style="font-size:62px;font-weight:600;line-height:1.05;
letter-spacing:-1.5px">MCP Server Toolkit</p>
<p style="font-size:30px;margin-top:24px">Checks that run before an AI agent's tool call does.</p>
<p class="quiet" style="font-size:24px;margin-top:24px">Python library</p></div>
<div style="width:626px">{_sql()}
<p class="stop" style="font-size:33px;margin-top:26px">{OUTCOME}</p></div></div>"""
    return _page("light", 1280, 640, body)


def pictures() -> dict[str, tuple[str, int, int, int]]:
    """File name to (html, css width, css height, device scale)."""
    out: dict[str, tuple[str, int, int, int]] = {}
    for theme in THEMES:
        out[f"hero-{theme}.png"] = (_hero(theme), 720, 464, 2)
        out[f"request-path-{theme}.png"] = (_request_path(theme), 720, 730, 2)
    out["social-preview.png"] = (_social(), 1280, 640, 1)
    return out


def run_example() -> tuple[str, str, list[str]]:
    """Run the example; return the refused SQL, the reply, and the SQL its client received."""
    spec = importlib.util.spec_from_file_location("database_query_usage", EXAMPLE)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {EXAMPLE}")
    example: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example)
    refused: list[tuple[str, str]] = []
    reached: list[str] = []

    class Client(example.MCPTestClient):
        async def call_tool_result(self, name: str, arguments: dict[str, Any]) -> Any:
            result = await super().call_tool_result(name, arguments)
            if result.is_error:
                refused.append((arguments["sql"], result.content[0].text))
            return result

    class Database(example.DemoClient):
        async def fetch_bounded(self, sql: str, max_rows: int) -> Any:
            reached.append(sql)
            return await super().fetch_bounded(sql, max_rows)

    example.MCPTestClient, example.DemoClient = Client, Database
    with contextlib.redirect_stdout(io.StringIO()):
        asyncio.run(example.main())
    if len(refused) != 1:
        raise RuntimeError(f"expected one refused query in the example, got {len(refused)}")
    return (*refused[0], reached)


def text_problems() -> list[str]:
    sql, reply, reached = run_example()
    problems = []
    drawn = " ".join("\n".join(SQL_LINES).split()).replace("( ", "(").replace(" )", ")")
    if drawn != sql:
        problems.append(f"picture SQL {drawn!r} is not the example's {sql!r}")
    if not reply.endswith(f": {REFUSAL}"):
        problems.append(f"picture refusal {REFUSAL!r} is not the server's {reply!r}")
    if sql in reached:
        problems.append("the refused query reached the database client")
    if not reached:
        problems.append("the allowed SELECT never reached the client, so the run proves nothing")
    return problems


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_problems() -> list[str]:
    recorded = json.loads(MANIFEST.read_text()) if MANIFEST.exists() else {}
    problems = []
    for name, (html, *_size) in pictures().items():
        path = ASSETS / name
        entry = recorded.get(name, {})
        if entry.get("html") != _sha(html.encode()):
            problems.append(f"{name} was rendered from different source; render again")
        if not path.exists() or entry.get("png") != _sha(path.read_bytes()):
            problems.append(f"{name} is missing or not the rendered file; render again")
    return problems


def render(out: Path, proof_width: int | None) -> dict[str, dict[str, str]]:
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        sys.exit("Playwright is missing. Use: uv run --with playwright python " + sys.argv[0])
    manifest = {}
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome")
        except Error as exc:
            sys.exit(f"Could not start Google Chrome, which rendering needs: {exc.message}")
        for name, (html, width, height, scale) in pictures().items():
            page = browser.new_page(
                viewport={"width": width, "height": height}, device_scale_factor=scale
            )
            page.set_content(html)
            loaded = page.evaluate(
                "Promise.all([...document.fonts].map(f => f.load())).then(() => true, () => false)"
            )
            size = page.evaluate(
                "[document.documentElement.scrollWidth, document.documentElement.scrollHeight]"
            )
            if not loaded or size != [width, height]:
                sys.exit(f"{name}: fonts loaded={loaded}, content {size}, canvas {[width, height]}")
            png = page.screenshot()
            page.close()
            if proof_width:
                name = name.replace(".png", f"-{proof_width}.png")
                proof = browser.new_page(
                    viewport={"width": proof_width, "height": round(proof_width * height / width)},
                    device_scale_factor=2,
                )
                data = base64.b64encode(png).decode()
                proof.set_content(
                    '<body style="margin:0"><img style="width:100%;display:block" '
                    f'src="data:image/png;base64,{data}">'
                )
                png = proof.screenshot()
                proof.close()
            (out / name).write_bytes(png)
            manifest[name] = {"html": _sha(html.encode()), "png": _sha(png)}
            print(f"wrote {out / name} ({len(png)} bytes)")
        browser.close()
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="verify without rendering")
    parser.add_argument("--proof", type=int, metavar="WIDTH", help="write copies at this width")
    parser.add_argument("--out", type=Path, help="folder for --proof copies")
    args = parser.parse_args()
    if bool(args.proof) != bool(args.out):
        parser.error("--proof and --out go together")
    problems = text_problems()
    if args.check:
        problems += file_problems()
    if problems:
        print("\n".join(f"FAIL: {p}" for p in problems))
        return 1
    if args.check:
        print("OK: pictures match the example run and their source")
        return 0
    manifest = render(args.out or ASSETS, args.proof)
    if not args.proof:
        MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
