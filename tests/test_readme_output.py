"""The output printed in the README is what the README's own command prints."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_readme_shows_the_real_output_of_the_example():
    shown = re.search(r"^```text\n(> SELECT.*?)^```", (ROOT / "README.md").read_text(), re.M | re.S)
    assert shown is not None
    done = subprocess.run(
        [sys.executable, "examples/database_query_usage.py"],
        cwd=ROOT,
        env={"PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"},
        text=True,
        capture_output=True,
        timeout=30,
        check=True,
    )
    assert (done.stdout, done.stderr) == (shown[1], "")


def _example():
    sys.path.insert(0, str(ROOT / "examples"))
    try:
        import database_query_usage
    finally:
        sys.path.pop(0)
    return database_query_usage


@pytest.mark.parametrize("check, rows_left", [("on", 3), ("off", 0)])
async def test_the_example_loses_its_rows_only_when_the_sql_check_is_off(
    monkeypatch, check, rows_left
):
    """The row count at the end of the example proves something: SQLite would run the DELETE."""
    from mcp_toolkit.framework.testing import MCPTestClient
    from mcp_toolkit.servers.database_query import DatabaseServerSettings, create_server, server

    if check == "off":
        monkeypatch.setattr(server, "validate_single_read", lambda sql: None)
    example = _example()
    client = MCPTestClient(create_server(DatabaseServerSettings(), example.DemoClient()))
    replies = [await client.call_tool_result("run_sql", {"sql": sql}) for sql in example.QUERIES]
    assert replies[-1].content[0].text.splitlines()[-1] == f"| {rows_left} |"


async def test_the_example_database_runs_the_sql_it_is_given():
    DemoClient = _example().DemoClient
    rows, truncated = await DemoClient().fetch_bounded("SELECT name FROM items WHERE id = 2", 10)
    assert (rows, truncated) == ([{"name": "beta"}], False)
