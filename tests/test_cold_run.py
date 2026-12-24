"""scripts/cold_run.py must run the commands the README prints, not a copy of them."""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("cold_run", ROOT / "scripts/cold_run.py")
assert spec is not None and spec.loader is not None
cold_run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cold_run)


def test_commands_come_from_the_readme():
    commands = cold_run.readme_commands((ROOT / "README.md").read_text())
    assert commands[0].startswith("git clone https://github.com/ChunkyTortoise/mcp-server-toolkit")
    assert commands[-1] == "uv run python examples/database_query_usage.py"


def test_a_failing_command_stops_the_run(tmp_path):
    with pytest.raises(SystemExit, match="exit 3"):
        cold_run.run(["mkdir a && cd a", "exit 3", "touch never"], tmp_path)
    assert not list(tmp_path.rglob("never"))


def test_each_command_starts_where_the_last_one_ended(tmp_path):
    steps = cold_run.run(["mkdir a && cd a", "pwd"], tmp_path)
    assert steps[1][2].strip().endswith("/a")


def test_a_branch_is_cloned_from_the_same_address():
    commands = ["git clone https://x.test/repo.git && cd repo", "uv sync"]
    assert cold_run.on_branch(commands, "topic/one") == [
        "git clone --branch topic/one https://x.test/repo.git && cd repo",
        "uv sync",
    ]
    assert cold_run.on_branch(commands, None) == commands
