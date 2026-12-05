"""Fail-closed start-up for the pre-built servers that ship a mock client.

``mcp-toolkit-email``, ``-calendar``, ``-crm-ghl`` and ``-embedding`` default to
an in-memory mock so the tools can be explored without credentials. A mock that
starts silently looks like a working integration, so the console scripts refuse
to start on a mock unless ``MCP_TOOLKIT_DEMO=1`` is set. Library use is
unchanged: importing a server module and calling its tools still uses the mock.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping

DEMO_ENV = "MCP_TOOLKIT_DEMO"
_TRUE = {"1", "true", "yes", "on"}


def demo_enabled(env: Mapping[str, str] | None = None) -> bool:
    """True when ``MCP_TOOLKIT_DEMO`` is set to 1, true, yes or on."""
    source = os.environ if env is None else env
    return source.get(DEMO_ENV, "").strip().lower() in _TRUE


def require_real_client_or_demo(
    server: str,
    *,
    using_mock: bool,
    how_to_configure: str,
    env: Mapping[str, str] | None = None,
) -> None:
    """Exit with status 2 when ``server`` would start on a mock without the demo flag.

    With the flag set, a mock start is allowed and announced on stderr (stdout
    carries the MCP stdio stream, so it must stay clean).
    """
    if not using_mock:
        return
    if demo_enabled(env):
        print(
            f"{server}: running with the built-in MOCK client ({DEMO_ENV} is set). "
            "Data is fake and nothing leaves this process.",
            file=sys.stderr,
        )
        return
    raise SystemExit(
        f"{server}: no real client is configured, and this server defaults to a mock. "
        f"{how_to_configure} Or set {DEMO_ENV}=1 to run the mock deliberately."
    )
