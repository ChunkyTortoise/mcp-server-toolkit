"""setup.sh must not echo the merged Claude Desktop config (it can hold API keys)."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SETUP = Path(__file__).resolve().parents[1] / "examples" / "claude_desktop_app" / "setup.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or sys.platform not in ("darwin", "linux"),
    reason="setup.sh needs bash on macOS or Linux",
)

DUMMY_KEY = "sk-dummy-not-a-real-key-0123456789"


def _config_path(home: Path) -> Path:
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    return home / ".config" / "claude" / "claude_desktop_config.json"


def _run(home: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "HOME": str(home), "PYTHON": sys.executable}
    return subprocess.run(
        ["bash", str(SETUP)], env=env, capture_output=True, text=True, timeout=60, check=False
    )


def test_merge_does_not_print_existing_secrets(tmp_path: Path) -> None:
    config = _config_path(tmp_path)
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps({"mcpServers": {"other": {"command": "x", "env": {"API_KEY": DUMMY_KEY}}}})
    )

    result = _run(tmp_path)

    assert result.returncode == 0, result.stderr
    assert DUMMY_KEY not in result.stdout
    assert DUMMY_KEY not in result.stderr
    summary = [
        line for line in result.stderr.splitlines() if line.startswith("Servers added or updated:")
    ]
    assert len(summary) == 1, result.stderr
    listed = {n.strip() for n in summary[0].split(":", 1)[1].split(",")}
    assert {"web-scraping", "file-processing", "multi-llm"} <= listed
    # The file itself keeps the existing entry and gains the new ones.
    servers = json.loads(config.read_text())["mcpServers"]
    assert servers["other"]["env"]["API_KEY"] == DUMMY_KEY
    assert {"web-scraping", "file-processing", "multi-llm"} <= set(servers)


def test_merged_config_is_owner_only_and_leaves_no_temp_file(tmp_path: Path) -> None:
    config = _config_path(tmp_path)
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"mcpServers": {"other": {"env": {"API_KEY": DUMMY_KEY}}}}))
    config.chmod(0o644)

    result = _run(tmp_path)

    assert result.returncode == 0, result.stderr
    assert (config.stat().st_mode & 0o777) == 0o600
    assert [p.name for p in config.parent.iterdir()] == [config.name]


def test_new_config_is_owner_only(tmp_path: Path) -> None:
    result = _run(tmp_path)

    assert result.returncode == 0, result.stderr
    assert (_config_path(tmp_path).stat().st_mode & 0o777) == 0o600
