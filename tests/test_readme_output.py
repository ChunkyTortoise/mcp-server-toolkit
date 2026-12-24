"""The output printed in the README is what the README's own command prints."""

import re
import subprocess
import sys
from pathlib import Path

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


async def test_the_example_database_runs_the_sql_it_is_given():
    sys.path.insert(0, str(ROOT / "examples"))
    try:
        from database_query_usage import DemoClient
    finally:
        sys.path.pop(0)
    rows, truncated = await DemoClient().fetch_bounded("SELECT name FROM items WHERE id = 2", 10)
    assert (rows, truncated) == ([{"name": "beta"}], False)
