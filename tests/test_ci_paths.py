"""CI and the lint canary must check every path that `make lint` and `make type-check` check."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLACES = {
    "ruff check": [".github/workflows/ci.yml", ".github/workflows/lint-canary.yml"],
    "pyright": [".github/workflows/ci.yml"],
}


def _paths(file: str, tool: str) -> list[set[str]]:
    """The paths given to each `tool` command in the file, options left out."""
    commands = re.findall(rf"^\s*(?:run: )?{tool} (.+)$", (ROOT / file).read_text(), re.M)
    return [{word for word in command.split() if word[0] != "-"} for command in commands]


@pytest.mark.parametrize("tool", PLACES)
def test_ci_checks_what_make_checks(tool):
    [expected] = _paths("Makefile", tool)
    assert "examples/servers" in expected
    for file in PLACES[tool]:
        found = _paths(file, tool)
        assert found and all(paths == expected for paths in found), file
