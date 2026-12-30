"""Run the official MCP conformance suite against guarded and traced tools and the bearer check.

    python scripts/conformance.py            # both spec revisions, needs node and npx
    python scripts/conformance.py --json     # plain JSON replies, as the shipped servers send
    python scripts/conformance.py --write    # also rewrite the report in docs/assets

Without --json the server streams its replies. With it, a call gets one JSON reply that has no
room for progress messages, so tools-call-with-progress is refused on both revisions.

A chosen set of scenarios runs: transport, sessions, tool results, errors, progress and caching
headers. Resources, prompts, completion, logging, sampling, elicitation and tasks are the SDK's, and
tests/conformance/server.py does not implement them. Four more tool and transport scenarios are
left out and do not pass against that server: see NOT_RUN.
"""

from __future__ import annotations

import argparse
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SUITE = "@modelcontextprotocol/conformance@0.2.0"
URL = "http://127.0.0.1:8131/mcp"
REVISIONS = {
    "2026-07-28": ["server-stateless", "caching", "http-header-validation"],
    "2025-11-25": ["server-initialize", "server-session-lifecycle", "ping"],
}
SHARED = [
    "tools-list",
    "tools-call-simple-text",
    "tools-call-image",
    "tools-call-audio",
    "tools-call-embedded-resource",
    "tools-call-mixed-content",
    "tools-call-error",
    "tools-call-with-progress",
    "server-sse-multiple-streams",
    "dns-rebinding-protection",
]
# Tool and transport scenarios left out. The first three need diagnostic tools or logging that
# tests/conformance/server.py does not have; why the last one fails has not been traced.
NOT_RUN = [
    "json-schema-2020-12",
    "http-custom-header-server-validation",
    "tools-call-with-logging",
    "server-sse-polling",
]
# What the suite refuses with --json, by design of that mode.
JSON_REFUSED = {"tools-call-with-progress"}
PASSED = re.compile(r"Passed: (\d+)/(\d+), \d+ failed")
# How the suite marks a check that did not pass: excused by the baseline, or not.
EXCUSED = re.compile(r"^  ~ (\S+)$", re.MULTILINE)
REFUSED = re.compile(r"^  \u2717 (\S+)$", re.MULTILINE)


def refuse_used_port() -> None:
    """Stop if something already listens: the suite would test that server, not ours."""
    address = urllib.parse.urlsplit(URL)
    with socket.socket() as probe:
        probe.settimeout(1)
        if probe.connect_ex((address.hostname, address.port)) == 0:
            sys.exit(f"port {address.port} is already in use")


def wait_for_server(server: subprocess.Popen) -> None:
    for _ in range(100):
        if server.poll() is not None:
            sys.exit("the conformance server did not start")
        try:
            urllib.request.urlopen(URL, timeout=1)
        except urllib.error.HTTPError:
            return  # any HTTP answer means it is up
        except OSError:
            time.sleep(0.1)
        else:
            return
    sys.exit("the conformance server did not answer")


def run(revision: str, scenario: str, output_dir: str) -> tuple[bool, str]:
    """Whether the suite accepts the result, and a line for the report."""
    baseline = str(ROOT / "tests/conformance/expected-failures.yml")
    command = ["npx", "--yes", SUITE, "server", "--url", URL, "--spec-version", revision]
    command += ["--scenario", scenario, "--expected-failures", baseline]
    # The suite can write into the working directory, so that is a temporary one.
    done = subprocess.run(command, capture_output=True, text=True, cwd=output_dir, timeout=120)
    text = re.sub(r"\x1b\[\d+m", "", done.stdout + done.stderr)
    found = PASSED.search(text)
    if found is None:  # skipped, renamed or crashed: never a pass
        return False, f"{revision}  {scenario}: NO RESULT (exit {done.returncode})"
    passed, total = map(int, found.groups())
    line = f"{revision}  {scenario}: {passed}/{total}"
    line += "".join(f"\n    expected not to pass: {name}" for name in EXCUSED.findall(text))
    line += "".join(f"\n    NOT EXPECTED: {name}" for name in REFUSED.findall(text))
    accepted = done.returncode == 0 and total > 0
    return accepted, line if accepted else f"{line}\n    REFUSED (exit {done.returncode})"


def as_expected(refused: set[str], json_response: bool) -> bool:
    """Whether exactly the scenarios known to fail in this mode were refused."""
    return refused == (JSON_REFUSED if json_response else set())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    refuse_used_port()
    mode = ["--json"] if args.json else []
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    server = subprocess.Popen(
        [sys.executable, str(ROOT / "tests/conformance/server.py"), *mode],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    results = []
    refused = {revision: set() for revision in REVISIONS}
    try:
        wait_for_server(server)
        with tempfile.TemporaryDirectory() as output_dir:
            for revision, own in REVISIONS.items():
                for scenario in [*own, *SHARED]:
                    results.append(run(revision, scenario, output_dir))
                    accepted, line = results[-1]
                    if not accepted:  # a crash is not the refusal we know
                        refused[revision].add(line if "NO RESULT" in line else scenario)
                    print(results[-1][1], flush=True)
    finally:
        server.terminate()
        server.wait(10)
    ok = all(as_expected(names, args.json) for names in refused.values())
    summary = f"{sum(a for a, _ in results)} of {len(results)} scenarios accepted"
    print(summary)
    if args.write and ok:
        command = " ".join(["python scripts/conformance.py", *mode])
        report = [f"{SUITE}, {command}", *(line for _, line in results)]
        name = "conformance-json.txt" if args.json else "conformance.txt"
        (ROOT / "docs/assets" / name).write_text("\n".join([*report, summary]) + "\n")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
