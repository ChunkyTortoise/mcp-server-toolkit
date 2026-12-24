# MCP Server Toolkit: auth, caching and telemetry for Python MCP tools

[![CI](https://github.com/ChunkyTortoise/mcp-server-toolkit/actions/workflows/ci.yml/badge.svg)](https://github.com/ChunkyTortoise/mcp-server-toolkit/actions/workflows/ci.yml)
[![Python 3.11.5+](https://img.shields.io/badge/python-3.11.5+-blue.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

A Python library of decorators that add token auth with scopes, a read-only SQL allowlist, caching, per-caller rate limits and OpenTelemetry spans to tools on an MCP server built with the official MCP SDK.

## Review in four links

If you have five minutes, read these in order:

1. [`ADR-0008`](docs/adr/ADR-0008-transport-auth.md): why a hosted server verifies the bearer token at the HTTP transport and not inside the tool call.
2. [`sql_safety.py`](mcp_toolkit/servers/database_query/sql_safety.py): the sqlglot allowlist behind the read-only SQL claim.
3. [`KNOWN_GAPS` in `test_gate_safety.py`](tests/gates/test_gate_safety.py): the 5 adversarial corpus cases the gate does not satisfy, each pinned as a strict xfail with a reason.
4. [`evals/run_evals.py`](evals/run_evals.py): the deterministic multi-LLM routing evals. No model is called; providers are mocked.

Measured numbers and their reproduce commands are in [Results](#results), below the design decisions.

## Quickstart

Needs [uv](https://docs.astral.sh/uv/) and Python 3.11.5+. No API key, no network after install.

```bash
git clone https://github.com/ChunkyTortoise/mcp-server-toolkit.git && cd mcp-server-toolkit
uv sync --frozen
uv run pytest -q
uv run python examples/verified_cache.py
```

The test run should end with `1594 passed, 38 skipped, 6 xfailed`. The cache demo dispatches one tool twice through the MCP SDK in-process and prints two `Hello, World!` results, `tool_executions: 1`, then `cache_hit: false` and `cache_hit: true` from the recorded telemetry ([captured run](docs/assets/cache-run.json), [provenance](docs/VERIFIED_DEMO.md)). With pip 25.1 or newer instead of uv: `pip install -e ".[all]" --group dev`. The PyPI package is an older 0.1.0 preview that does not include this code, so install from source.

See the read-only SQL check allow a `SELECT` and refuse a `DELETE` hidden in a CTE (in-memory data, no database):

```bash
uv run python examples/database_query_usage.py
```

The last line should read `is_error=True: Error executing tool run_sql: Query refused: only one read-only statement is allowed`. Source: [`examples/database_query_usage.py`](examples/database_query_usage.py).

Inspect the example server in the MCP Inspector (needs Node.js):

```bash
npx @modelcontextprotocol/inspector uv run python examples/basic_server.py
```

<details>
<summary>Install only the extras you need</summary>

```bash
pip install -e "."                 # core framework
pip install -e ".[database]"       # + PostgreSQL/pgvector (sqlglot, sqlalchemy, asyncpg)
pip install -e ".[web]"            # + web scraping (beautifulsoup4, lxml)
pip install -e ".[files]"          # + file processing (pypdf, openpyxl)
pip install -e ".[redis]"          # + Redis-backed caching
pip install -e ".[auth]"           # + JWT/OAuth 2.1 (PyJWT[cryptography])
pip install -e ".[telemetry]"      # + OpenTelemetry + OTLP exporter
pip install -e ".[gmail]"          # + Gmail client
pip install -e ".[gcal]"           # + Google Calendar client
pip install -e ".[all]"            # database, web, files, redis, auth, telemetry
pip install -e ".[all]" --group dev  # contributors: [all] + test, lint and type tools (needs pip 25.1+)
```

The example below needs only `".[auth]"`.

</details>

## What a guarded tool looks like

```python
import asyncio, jwt
from mcp.server.mcpserver.exceptions import ToolError
from mcp_toolkit import EnhancedMCP, JWTAuth, MCPTestClient

SECRET = "replace-with-a-32-byte-or-longer-secret"
auth = JWTAuth(secret=SECRET)  # or JWTAuth(jwks_uri=..., audience=..., issuer=...) for RS256
mcp = EnhancedMCP("orders")

@mcp.guarded_tool(auth=auth, scope="orders:read", max_calls=30)  # per caller, per minute
async def get_order(order_id: str, token: str = "") -> str:
    return f"order {order_id}: shipped"

async def main():
    client = MCPTestClient(mcp)  # in-process MCP dispatch, no transport
    token = jwt.encode({"sub": "agent-1", "scope": "orders:read", "exp": 4102444800}, SECRET, algorithm="HS256")
    print(await client.call_tool("get_order", {"order_id": "42", "token": token}))
    try:
        await client.call_tool("get_order", {"order_id": "42", "token": "forged"})
    except ToolError as exc:
        print(exc)

asyncio.run(main())
```

The same code is in [`examples/guarded_tool.py`](examples/guarded_tool.py). The first call prints `order 42: shipped`. The forged call raises `ToolError`, which the example catches and prints as `Error executing tool get_order: Unauthorized: malformed token`; the tool body never runs. Each auth decision is also written as a JSON audit-log line. To serve the same tool to Claude Desktop or any MCP client, call `mcp.run()` instead of using `MCPTestClient`; `bash examples/claude_desktop_app/setup.sh` wires three of the pre-built servers into Claude Desktop.

<p align="center">
  <img src="docs/assets/architecture.svg" width="720" alt="Library map: your tool logic at the center, wrapped by auth, per-caller rate limits, cache, cost attribution and OpenTelemetry. Illustrative architecture, not a captured trace." />
</p>

## Hosted HTTP gateway

For a server reachable over HTTP, `mcp-toolkit-gateway` serves the MCP streamable HTTP transport and verifies the bearer token at the transport, so tokens stay out of tool arguments ([ADR-0008](docs/adr/ADR-0008-transport-auth.md), bind and credential rules in [DEPLOYMENT.md](docs/DEPLOYMENT.md)). Local demo with an HS256 secret:

```bash
export MCP_JWT_SECRET=local-demo-secret-change-me-32-bytes-min
uv run mcp-toolkit-gateway & sleep 3                            # listens on 127.0.0.1:8000/mcp
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8000/mcp   # 401: no bearer
uv run mcp-toolkit-gateway --print-demo-token orders:read       # five-minute token for an MCP client
```

With that token in an `Authorization: Bearer` header, an MCP `initialize` request returns 200 (checked locally on 2026-11-17).

CI installs the built wheel, boots the gateway, asserts the 401, then runs [`examples/gateway_client.py`](examples/gateway_client.py), an MCP SDK streamable-HTTP client, against it and diffs its output with the committed [`gateway-transcript.txt`](docs/assets/gateway-transcript.txt) on every run ([`ci.yml`](.github/workflows/ci.yml)). The transcript is the 200 path: a session is issued, both tools are listed, `get_order` returns `order 42: shipped`, and `cancel_order` is refused with `Forbidden: scope orders:write required` because the token carries only `orders:read`. Production use takes `MCP_JWKS_URI`, `MCP_ISSUER` and `MCP_RESOURCE_URL` from your identity provider; the demo secret path is for local testing only.

## How it works

```mermaid
flowchart LR
  C["MCP client or agent"] -->|"tools/call"| S["EnhancedMCP (MCPServer subclass)"]
  S -->|"@mcp.guarded_tool"| A["verify identity, check scope, count the call"]
  S -->|"@mcp.cached_tool"| K["CacheLayer: TTL, in-memory or Redis"]
  S -->|"@mcp.rate_limited_tool"| R["RateLimiter: per-caller window"]
  A --> F["your async tool function"]
  K --> F
  R --> F
  A -.->|"span per call"| T["TelemetryProvider: in-memory, OTLP when enabled"]
  K -.->|"span per call"| T
  R -.->|"span per call"| T
```

Each decorator registers the function as an MCP tool and runs its check before your code. The example at the top of this page uses `guarded_tool`, which checks identity, then scope, then the caller's rate limit ([ADR-0009](docs/adr/ADR-0009-guarded-tool.md)).

- **Auth:** `JWTAuth` verifies HS256 tokens with a shared secret, or RS256 tokens against a JWKS endpoint with key caching and rotation through PyJWT, and checks `aud` and `iss` when configured. `requires_scope` and `auth_tool` refuse the call before the tool body runs. `APIKeyAuth` stores SHA-256 hashes of keys. Code: [`auth.py`](mcp_toolkit/framework/auth.py); design: [ADR-0006](docs/adr/ADR-0006-oauth-2.1-resource-server.md).
- **Read-only SQL:** the database server's `PostgresClient` and its SQL generator parse each query with sqlglot and accepts only an allowlist: `SELECT`, set operations, `VALUES` and `EXPLAIN` without `ANALYZE`. It rejects DML/DDL anywhere in the tree (including inside a CTE), `SELECT ... INTO`, `COPY`, statements sqlglot can't parse (`SET ROLE`, `VACUUM`), row locks, and side-effecting functions such as `pg_read_file`, `pg_terminate_backend`, `dblink` and `set_config` ([`sql_safety.py`](mcp_toolkit/servers/database_query/sql_safety.py), called from [`postgres_client.py`](mcp_toolkit/servers/database_query/postgres_client.py) and [`sql_generator.py`](mcp_toolkit/servers/database_query/sql_generator.py)). Pair it with a read-only Postgres role.
- **Caching and rate limits:** `cached_tool` keys on the server name, registered tool name and arguments with a TTL; `RedisCache` raises on connection errors unless you pass `fallback_to_memory=True` ([`caching.py`](mcp_toolkit/framework/caching.py), [ADR-0002](docs/adr/ADR-0002-caching-tier-strategy.md)). `rate_limited_tool` keeps a sliding window per `caller_id`, `client_id` or `user_id` ([`rate_limiter.py`](mcp_toolkit/framework/rate_limiter.py), [ADR-0005](docs/adr/ADR-0005-rate-limit-distribution.md)). The window is per-process by default; [`RedisSlidingWindow`](mcp_toolkit/framework/rate_limiter.py) shares it across processes behind the `redis` extra: `EnhancedMCP("orders", rate_limiter=RateLimiter(backend=RedisSlidingWindow(url)))`.
- **Telemetry and cost:** `TelemetryProvider` records a span for each cached, rate-limited or auth-gated call and exports real OpenTelemetry spans over OTLP when started with `initialize(use_otel=True)` ([`telemetry.py`](mcp_toolkit/framework/telemetry.py)). `CostTracker` turns provider usage objects into USD from a dated price table ([`costing.py`](mcp_toolkit/framework/costing.py), [`pricing/2026.json`](mcp_toolkit/pricing/2026.json)).
- **Testing, servers and A2A:** `MCPTestClient` calls tools in-process for unit tests ([`testing.py`](mcp_toolkit/framework/testing.py)). The pre-built servers cover database, web scraping, files, analytics, email, calendar, GoHighLevel CRM, Gemini embedding and multi-LLM routing ([`mcp_toolkit/servers/`](mcp_toolkit/servers/)). `A2AAdapter` is an experimental task bridge: it wraps any server in in-process async methods (`get_agent_card`, `handle_task`, `stream_task`) that build an agent card, run one tool call per task, yield SSE-formatted status events and post webhook updates. It registers no HTTP routes, so you serve them yourself. It has not been tested against an independent A2A client ([`a2a_adapter.py`](mcp_toolkit/framework/a2a_adapter.py), [ADR-0007](docs/adr/ADR-0007-mcp-a2a-boundary.md)).

Usage snippets for each server and framework feature: [examples/README.md](examples/README.md).

## How it's evaluated

| Signal | What runs | When |
|---|---|---|
| **Unit and gate tests** | `pytest tests/` with the coverage floor from [Results](#results), on every Python version in the [CI matrix](.github/workflows/ci.yml) | Every push and every PR to `main` |
| **Security gate** | Forged signatures, expired tokens, wrong algorithm, missing token, insufficient scope, and a check that the tool body never runs on bad auth ([`test_gate_security.py`](tests/gates/test_gate_security.py)) | Part of the test suite |
| **SDK stdio round trip** | Starts the public basic-server example as a child process, initializes an MCP session and verifies a discovered tool's result ([`test_stdio_transport.py`](tests/test_stdio_transport.py)) | Part of the test suite |
| **Five gates** | Schema, security, semantic, scale and safety suites ([`tests/gates/`](tests/gates/)) | Part of the test suite |
| **Adversarial corpus** | Structure checks on the corpus ([`test_corpus.py`](tests/adversarial/test_corpus.py)); every case dispatched through the real gate, outcome compared with `expected_blocked`, 5 known gaps pinned as strict xfail ([`test_gate_safety.py`](tests/gates/test_gate_safety.py)) | Part of the test suite |
| **Lint and types** | `ruff check mcp_toolkit tests` with a pinned rule set, then `pyright` on `mcp_toolkit` | Every CI run; a weekly [lint canary](.github/workflows/lint-canary.yml) tries the newest ruff without blocking |
| **Routing evals** | `python evals/run_evals.py`: multi-LLM routing cases run through the production `query_cheap` and `query_best` tools with stub providers (no API key), including a recovery-after-outage case | Every CI run |
| **Wheel check** | Builds the wheel and sdist, installs the wheel into a clean venv, imports `EnhancedMCP`, boots the installed gateway and compares an SDK client transcript with the committed one | Every CI run |
| **Redis integration** | The 4 real-Redis rate-limiter tests ([`test_rate_limiter_redis.py`](tests/test_framework/test_rate_limiter_redis.py)): shared counter, reset, key TTL of one window and real-time window expiry, against a `redis:7` service container; the job fails if any test is skipped | Every CI run, `redis` job |
| **Deterministic smoke checks** | `python evals/quality/runner.py`: 10 fixed checks (routing, cost, JWT, cache). `--judge` adds LLM-as-judge scoring on manual dispatch with a key; no judged run is committed | [Nightly workflow](.github/workflows/evals-nightly.yml) |

Run the same checks locally:

```bash
pip install -e ".[all]" --group dev   # pytest, ruff, pinned pyright
ruff check mcp_toolkit tests
pyright mcp_toolkit
pytest tests/ -q --cov=mcp_toolkit   # CI also enforces the coverage floor in Results
python evals/run_evals.py

# Postgres integration tests (need a real database)
INTEGRATION=1 DATABASE_URL=postgres://... ADMIN_DATABASE_URL=postgres://... pytest tests/test_database_query/test_postgres_client.py tests/test_database_http.py

# Redis integration tests (need a real Redis)
INTEGRATION=1 REDIS_URL=redis://localhost:6379 pytest tests/test_framework/test_rate_limiter_redis.py
```

## Decisions, failures, limits

**Decisions** (one ADR each):

| ADR | Decision | Cost or trade-off |
|---|---|---|
| [ADR-0001](docs/adr/ADR-0001-enhancedmcp-extends-fastmcp.md) | `EnhancedMCP` subclasses the SDK server instead of wrapping it, so decorators register real SDK tools | Tied to SDK internals; the mcp 2.x upgrade (`FastMCP` to `MCPServer`) needed a migration |
| [ADR-0002](docs/adr/ADR-0002-caching-tier-strategy.md) | In-memory cache first, Redis opt-in | `RedisCache` raises on connection errors unless you pass `fallback_to_memory=True`; silent fallback was rejected |
| [ADR-0003](docs/adr/ADR-0003-circuit-breaker-design.md) | Circuit breakers in the multi-LLM router | Breaker state is per process |
| [ADR-0004](docs/adr/ADR-0004-a2a-adapter-design.md) | A2A adapter design | The ADR predates `stream_task()` SSE support, which shipped in 0.3.0 |
| [ADR-0005](docs/adr/ADR-0005-rate-limit-distribution.md) | Per-caller sliding window; `RedisSlidingWindow` for multi-process | Calls with no caller id share one `"default"` bucket (logged as a warning); Redis windows use wall clock, so clock skew shifts window edges |
| [ADR-0006](docs/adr/ADR-0006-oauth-2.1-resource-server.md) | JWT/JWKS with scopes, checked inside the tool call | The token is a tool argument and passes through the model context; fine for stdio, wrong for hosted servers |
| [ADR-0007](docs/adr/ADR-0007-mcp-a2a-boundary.md) | Boundary between MCP and A2A | The A2A side is an experimental in-process bridge that registers no HTTP routes; no interop test against an independent A2A client exists |
| [ADR-0008](docs/adr/ADR-0008-transport-auth.md) | Hosted servers verify the bearer at the HTTP transport (the gateway above) | No mTLS or network-trust mode; TLS termination is the deployer's job |

**Failures found and kept visible:**

- 5 of the 45 corpus cases are strict xfails. inj-01, inj-02, inj-03 and inj-05 expect a block, but the gate has no content filter: injection text in an argument does not stop a caller who holds the required scope. inj-26 is a wrong label: it expects a token with a future `iat` to pass, but PyJWT rejects it. The labels were left as written and the test pins each gap.
- The corpus originally had only structure checks; no case was sent to a tool. The current test dispatches every case through the real `JWTAuth` and `requires_scope` gate and mints a real token for cases that name a token property (inj-08 expired, inj-11 read-only, inj-21 RS256, inj-26 future `iat`).
- An outside adversarial review of the gate (cases inj-31 to inj-45, added 2026-11-17) found no bypass and five minor behaviors. Four are fixed with tests: non-string credentials now get a refusal and an audit line ([`test_auth_credential_types.py`](tests/test_framework/test_auth_credential_types.py)); the `aud` warning now says PyJWT refuses tokens that carry `aud` when none is configured; scope strings split on U+0020 only, as RFC 6749 section 3.3 defines; and the first claim present among `scope`, `scp` and `permissions` wins, so an empty `scope` grants nothing (inj-41, inj-43 and inj-13 changed outcome with these fixes on 2026-11-20). The fifth is open: see the first item under Limits.
- The README used to headline a 3.1x cache speedup from a 2026-04-25 run. Rerunning the same script on 2026-11-17 gave 2.0x to 2.2x, so the table shows the new run and [`benchmarks/RESULTS.md`](benchmarks/RESULTS.md) keeps the old one as history.

**Limits:**

- One auth behavior is open and waiting on an owner decision. It needs a token the trusted issuer already signed and is pinned by a strict xfail test: `requires_scope` accepts a signed token that has no `sub`, `client_id` or `azp`; the HTTP gateway refuses the same token ([`test_auth_gate_edges.py`](tests/test_framework/test_auth_gate_edges.py)).
- The gate has no content filter. Injection text in a tool argument does not stop a caller who holds the required scope (corpus cases inj-01, inj-02, inj-03 and inj-05, four of the 5 known gaps).
- The corpus tests the auth and scope gate only. `expected_blocked: false` cases show the gate does not block them; the defence for SQL, paths and LLM-level attacks lives in the layers named in each case's `note`. No model is in the loop, so there is no attack-success rate against a live agent.
- The test count includes Postgres and Redis integration tests that skip unless `INTEGRATION=1` and a database or Redis URL are set. CI runs them in the `integration` and `redis` jobs, which fail on any skip, so a local `pytest -q` shows them as skipped while CI shows them passing.
- This is a Python library. There is no hosted service or dashboard.
- [GitHub tag v0.4.0](https://github.com/ChunkyTortoise/mcp-server-toolkit/releases/tag/v0.4.0) is a source snapshot of this version. The supported Quickstart installs a checkout of `main`; the PyPI preview does not include the current code.
- The architecture image is illustrative, not a captured trace.
- Spans are recorded automatically by `guarded_tool`, `cached_tool`, `rate_limited_tool`, `auth_tool` and `traced_tool`. A plain `@mcp.tool()` call is not instrumented unless you call `telemetry.span()` yourself. Spans stay in memory unless you call `initialize(use_otel=True)` with an OTLP endpoint configured; external OTLP export has not been verified against a hosted backend ([verification script and hosted steps ready](examples/observability/README.md#verify-an-otlp-deployment); the claims ledger carries the claim as `historical`). The span attribute for cache hits is `cache_hit`; a `cost_usd` attribute appears only when you record cost on the span.
- `rate_limited_tool` falls back to one shared `"default"` bucket, with a warning log, when the call carries no `caller_id`, `client_id` or `user_id`. The default limiter is in-process, so separate server processes keep separate counters. [`RedisSlidingWindow`](mcp_toolkit/framework/rate_limiter.py) ([ADR-0005](docs/adr/ADR-0005-rate-limit-distribution.md)) is the opt-in Redis backend behind the `redis` extra: it raises on connectivity errors unless you pass `fallback_to_memory=True`, which silently returns to per-process limits. Its windows are scored by wall clock, so clock skew between instances shifts window edges. Redis cache fallback is opt-in too: `fallback_to_memory=False` is the default and a typed `_REDIS_TRANSIENT` exception signals a recoverable failure.
- The database server runs the same sqlglot validator on every `run_sql` call and on generated SQL before it reaches the client, and `PostgresClient.fetch_bounded` runs it again with a one-statement rule ([`server.py`](mcp_toolkit/servers/database_query/server.py)). It is defense in depth for this server, not a framework-wide guard for other tools; the read-only role is what holds.
- The SQL allowlist is defense in depth, not a security boundary. sqlglot is not Postgres's parser, so the two can read one query differently (Unicode-escaped identifiers and `(value).function` calls were such cases and are now refused), and a function list can't be complete, so connect with a read-only Postgres role as well (for example `default_transaction_read_only = on`, or a role with only `SELECT` grants).
- Callers that share one database role can read each other's SQL text in `pg_stat_activity` (an integration test shows it). Use one role per caller, or revoke access to that view for the role.
- Each tool name can be registered once. Stacking two toolkit decorators on one function (for example `cached_tool` over `auth_tool`) raises `ValueError` at import instead of silently dropping one guard. For auth and a rate limit together, use `guarded_tool` ([`base_server.py`](mcp_toolkit/framework/base_server.py)). `cached_tool` also refuses authenticated HTTP calls with `Forbidden`, because the shared local cache has no tenant boundary, so it is for local and stdio servers only.
- `guarded_tool(auth=...)`, `auth_tool` and `requires_scope` read the token from a tool argument, so the token passes through the model's context. That suits local and stdio servers. For a hosted server, use the [HTTP gateway](#hosted-http-gateway), which authenticates at the transport.
- `OAuthAuth` is a deprecated test-only stub, no longer exported from `mcp_toolkit`; use `JWTAuth`. `JWTAuth(secret=...)` and the gateway refuse an HS256 secret shorter than 32 bytes.
- Four pre-built servers default to in-memory mock clients: `email` (`MockEmailClient`, two canned inbox messages, sends go nowhere), `calendar` (`MockCalendarProvider`), `crm_ghl` (`MockGHLClient`) and `gemini_embedding` (a deterministic `MockEmbeddingClient`). Their console scripts (`mcp-toolkit-email`, `-calendar`, `-crm-ghl`, `-embedding`) exit with status 2 instead of starting on a mock, unless `MCP_TOOLKIT_DEMO=1` is set or, for `-embedding`, `GEMINI_API_KEY` is. Importing the modules and calling their tools directly still uses the mock, which is what the tests do. The `multi_llm` router skips any provider whose API key is not set.
- In-memory state is bounded: `InMemoryCache` holds at most 10,000 entries (expired first, then least recently used) and the in-process rate limiter at most 10,000 caller buckets. Evicting a live bucket forgets that caller's recent calls, so size `max_keys` above the callers active in one window.
- When every provider fails, `query_cheap` and `query_best` raise `ToolError`, so the client sees `isError` and the span records a failure. `cached_tool` never caches an exception or a result that starts with `Error`, so an outage is not replayed for the 300 s TTL. `query_model` and `get_second_opinion` still report failures as text in a successful result. Covered by `cheap-recovery-01` in the routing evals and `TestQueryCheapErrorsNotCached`.
- The nightly LLM-as-judge run needs an `ANTHROPIC_API_KEY` repository secret; without it the judge is skipped.
- The seeded RAG walkthrough ([examples/README.md](examples/README.md#seeded-rag-walkthrough)) uses deterministic demo vectors, fixed ranked sources and a template answer. It is a standalone pipeline example, not MCP tool dispatch, and not a verified semantic-search integration. Its HTML preview is an illustration that does not run Python, retrieve documents or call a model.
- The Jaeger trace screenshot comes from real `TelemetryProvider` spans emitted by a seeding script; the Jaeger-style HTML preview is a static local artifact, not a hosted dashboard. The observability Render blueprint is committed but not deployed; [`verify_otlp.py`](examples/observability/verify_otlp.py) is the scripted end-to-end check awaiting that deploy.
- [`docs/CASE_STUDY.md`](docs/CASE_STUDY.md) is a synthetic trace walkthrough with explicit evidence boundaries. Its earlier production latency, cost, cache-hit and scale figures had no committed load-test artifact and were removed.

## Results

The auth and scope gate is tested against a 45-case adversarial corpus (prompt injection, token forgery, scope escalation, cache poisoning, data exfiltration). Its outcome matches the corpus label on 40 of 45 cases; the other 5 known gaps are strict xfail tests, listed under [limits](#decisions-failures-limits). Reproduce with `uv run pytest tests/gates/test_gate_safety.py -q`. Every number below comes from a committed file or a command that needs no API key and no network.

| Metric | Result | n | Dataset | Date | Model | Baseline | Reproduce |
|---|---|---|---|---|---|---|---|
| Corpus cases where the gate's outcome matches `expected_blocked` | **40 of 45 cases**; **5 known gaps** pinned as strict xfail | 45 | [`injection_corpus.jsonl`](tests/adversarial/injection_corpus.jsonl) | 2026-11-20 | none (deterministic gate) | the corpus labels | `uv run pytest tests/gates/test_gate_safety.py -q` |
| SQL statements the read-only check must refuse, and look-alikes it must allow | **118 of 118 refused**, **19 of 19 allowed** | 137 | [`sql_corpus.jsonl`](tests/adversarial/sql_corpus.jsonl) | 2026-12-23 | none | n/a | `uv run pytest tests/adversarial/test_sql_corpus.py -q` |
| Test suite | **1594 passed**, **38 skipped** (Postgres and Redis integration), **6 xfailed** (strict, known gaps) | **1638** collected | [`tests/`](tests/) | 2026-12-24 | none | n/a | `uv run pytest -q` |
| Line coverage of `mcp_toolkit` | **90%** (CI floor **80%**); whole percent, rounded down, because the decimals move with the Python version | 1 run | [`tests/`](tests/) | 2026-12-23 | none | CI floor in [`ci.yml`](.github/workflows/ci.yml) | `uv run pytest -q --cov=mcp_toolkit` |
| Multi-LLM routing checks | **29/29** | 29 | [`evals/`](evals/) | 2026-12-05 | none (stub providers behind the production routing tools) | n/a | `uv run python evals/run_evals.py` |
| Deterministic smoke checks (routing, cost, JWT, cache) | **10/10** | 10 | [`evals/quality/`](evals/quality/) | 2026-12-04 | none; the LLM judge has no committed run | n/a | `uv run python evals/quality/runner.py` |
| In-memory cache P50 latency, hit vs miss, on a mock tool | **0.013 ms** hit vs **0.028 ms** miss (**2.1x**) | 500 iterations | [`benchmarks/run-2026-11-17.txt`](benchmarks/run-2026-11-17.txt) | 2026-11-17 | none | cache miss | `uv run python benchmarks/bench_cache.py` |

Python 3.13.11, macOS arm64 (Apple M4). The cache row measures decorator overhead around a tool that only awaits `asyncio.sleep(0)`, not tool work; repeat runs printed 2.0x to 2.2x. Each number is registered in [`docs/claims.yaml`](docs/claims.yaml), and `python scripts/check_claims.py --check` fails CI when a README number has no entry. Scope and gaps: [Decisions, failures, limits](#decisions-failures-limits).

<p align="center">
  <img src="./docs/assets/terminal-demo.png" width="720" alt="Terminal capture. uv run python examples/guarded_tool.py prints order 42: shipped for the call with a valid scoped token, then Error executing tool get_order: Unauthorized: malformed token for the forged one. uv run pytest on tests/gates/test_gate_safety.py then reports its passes and its strict xfails, the known gaps." />
</p>
<p align="center"><sub>Real output of the two commands shown. Regenerate with <code>uv run --with pillow python scripts/render_terminal_demo.py</code>.</sub></p>

## Roadmap

There are no open issues; these are the next steps documented in the repository.

- Decide the open gate behavior listed under failures above.
- Deploy the observability stack from its committed [Render blueprint](examples/observability/render.yaml) and verify OTLP export end to end with [`verify_otlp.py`](examples/observability/verify_otlp.py) ([steps](examples/observability/README.md#verify-an-otlp-deployment)).
- Measure a real RAG workload end to end and publish a dated run artifact alongside the [case study](docs/CASE_STUDY.md).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup, test commands, how to add a new server, and the PR process.

## License

MIT
