"""A message about a missing package must name something that installs it.

PyPI serves an old preview, so `pip install mcp-server-toolkit[...]` would install code
without these features. Every message goes through one function, and names a real extra.
"""

import re
import tomllib
from pathlib import Path

import pytest

from mcp_toolkit.framework.errors import missing_extra

ROOT = Path(__file__).resolve().parents[2]
EXTRAS = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["optional-dependencies"]
SOURCES = [p for d in ("mcp_toolkit", "examples") for p in sorted((ROOT / d).rglob("*.py"))]


def test_no_message_installs_the_old_preview_from_pypi():
    bad = [
        f"{path.relative_to(ROOT)}:{number}"
        for path in SOURCES
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if re.search(r"pip install\s+['\"]?mcp-server-toolkit", line)
    ]
    assert bad == []


def test_every_hint_names_an_extra_that_exists():
    used = {
        extra
        for path in SOURCES
        for extra in re.findall(r"missing_extra\(\s*\"[^\"]+\",\s*\"([^\"]+)\"", path.read_text())
    }
    assert used and used <= set(EXTRAS)


def test_the_hint_installs_from_a_checkout():
    assert missing_extra("sqlglot", "database") == (
        "sqlglot is not installed. From a checkout of this repository, run: "
        "uv sync --frozen, or: pip install -e '.[database]'"
    )
