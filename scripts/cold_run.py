"""Run the README's "Try it" commands in an empty folder with an empty uv cache, and time them.

Usage:
    uv run python scripts/cold_run.py            # clone from GitHub, as the README says
    uv run python scripts/cold_run.py --branch B # clone branch B from GitHub, before a merge
    uv run python scripts/cold_run.py --local    # clone the commit checked out here instead

The commands are read from README.md, so this fails when they stop working. The full test
suite runs last. Everything happens in a temporary folder that is removed afterwards.
"""

from __future__ import annotations

import argparse
import os
import platform
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = "https://github.com/ChunkyTortoise/mcp-server-toolkit.git"
REFUSAL = "Query refused: only one read-only statement is allowed"
Step = tuple[str, float, str]


def readme_commands(readme: str) -> list[str]:
    """The lines of the first bash block under "Try it"."""
    block = re.search(r"^## Try it\n.*?^```bash\n(.*?)^```", readme, re.M | re.S)
    if block is None:
        raise SystemExit('README.md has no bash block under "Try it"')
    return [line for line in block[1].splitlines() if line.strip()]


def on_branch(commands: list[str], branch: str | None) -> list[str]:
    """The same commands, with the clone taking ``branch`` instead of the default branch."""
    if branch is None:
        return commands
    return [c.replace("git clone ", f"git clone --branch {shlex.quote(branch)} ") for c in commands]


def run(commands: list[str], home: Path, env: dict[str, str] | None = None) -> list[Step]:
    """Run each command where the last one ended; return (command, seconds, output)."""
    steps: list[Step] = []
    cwd, marker = home, home / ".cwd"
    for command in commands:
        start = time.monotonic()
        done = subprocess.run(
            ["bash", "-c", f"trap 'pwd > \"{marker}\"' EXIT\n{command}"],
            cwd=cwd,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        steps.append((command, time.monotonic() - start, done.stdout))
        if done.returncode:
            raise SystemExit(f"{done.stdout[-2000:]}\n{command}: exit {done.returncode}")
        cwd = Path(marker.read_text().strip())
    return steps


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--local", action="store_true", help="clone this checkout's commit")
    source.add_argument("--branch", help="clone this branch from GitHub")
    args = parser.parse_args()
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "UV_FROZEN")}
    if args.local:
        env |= {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{ROOT}.insteadOf",
            "GIT_CONFIG_VALUE_0": REPO,
        }
    with tempfile.TemporaryDirectory(prefix="cold-run-") as folder:
        env["UV_CACHE_DIR"] = str(Path(folder) / "uv-cache")
        env["UV_NO_CONFIG"] = "1"  # this machine's own uv settings are not a new user's
        commands = on_branch(readme_commands((ROOT / "README.md").read_text()), args.branch)
        steps = run([*commands, "uv run pytest -q", "git log -1 --format=%h"], Path(folder), env)
    demo, suite, commit = steps[-3], steps[-2], steps[-1]
    if REFUSAL not in demo[2]:
        sys.exit(f"the example did not refuse the query:\n{demo[2]}")
    print(f"commit {commit[2].strip()} from {'this checkout' if args.local else REPO}")
    print(f"{time.strftime('%Y-%m-%d')}, {platform.platform()}, Python {platform.python_version()}")
    print("empty folder, empty uv cache, no user uv settings\n")
    for command, seconds, _ in steps[:-1]:
        print(f"{seconds:6.1f} s  {command}")
    print(f"\n{sum(s[1] for s in steps[:-2]):6.1f} s  to the refused DELETE")
    print(f"{sum(s[1] for s in steps[:-1]):6.1f} s  including the full test suite")
    refused = next(line for line in demo[2].splitlines() if REFUSAL in line)
    print(f"\n{refused}\n{suite[2].strip().splitlines()[-1]}")


if __name__ == "__main__":
    main()
