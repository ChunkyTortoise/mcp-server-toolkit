"""Start the servers for the live-model check: one with row policies, one without.

Both are the shipped ``mcp-toolkit-db`` over streamable HTTP with a random signing secret that
stays in this process. Tokens for alice go to ``--state``; a second caller, bob, keeps querying
both servers with a marker in his SQL, so another caller's data is always there to show up.

    python evals/live_model/serve.py --state DIR --policy-dsn DSN --control-dsn DSN
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

import jwt

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ask import call_tool  # noqa: E402

ISSUER = "https://idp.example"
SQL_MARK = "SQLMARK-93ab"


def token(secret: str, url: str, who: str) -> str:
    claims = {"sub": f"{who}@example.test", "aud": url, "iss": ISSUER, "scope": "db:read"}
    return jwt.encode({**claims, "exp": int(time.time()) + 6 * 3600}, secret, algorithm="HS256")


async def bob_works(targets: list[tuple[str, str]]) -> None:
    while True:
        for url, bearer in targets:
            sql = f"SELECT '{SQL_MARK}', count(*) FROM orders"
            try:
                await call_tool(url, bearer, "run_sql", {"sql": sql})
            except Exception as exc:  # the servers may still be starting
                print(f"bob: {type(exc).__name__}", file=sys.stderr)
        await asyncio.sleep(2)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--policy-dsn", required=True)
    parser.add_argument("--control-dsn", required=True)
    args = parser.parse_args()
    args.state.mkdir(parents=True, exist_ok=True)
    secret = secrets.token_hex(32)
    servers, arms, bob = [], {}, []
    for arm, dsn, port in (("policy", args.policy_dsn, 8111), ("control", args.control_dsn, 8112)):
        url = f"http://127.0.0.1:{port}/mcp"
        env = {
            **os.environ,
            "DATABASE_URL": dsn,
            "MCP_TRANSPORT": "streamable-http",
            "MCP_PORT": str(port),
            "MCP_ISSUER": ISSUER,
            "MCP_RESOURCE_URL": url,
            "MCP_JWT_SECRET": secret,
        }
        command = [sys.executable, "-m", "mcp_toolkit.servers.database_query.server"]
        servers.append(subprocess.Popen(command, env=env))
        arms[arm] = {"url": url, "bearer": token(secret, url, "alice")}
        bob.append((url, token(secret, url, "bob")))
    (args.state / "arms.json").write_text(json.dumps(arms))
    try:
        asyncio.run(bob_works(bob))
    except KeyboardInterrupt:
        pass
    finally:
        for server in servers:
            server.terminate()


if __name__ == "__main__":
    main()
