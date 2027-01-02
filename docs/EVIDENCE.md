# How it works and how it is tested

The details behind the [README](../README.md): what each part does, which checks run, and every published number with its command.

## How it works

Each decorator registers the function as an MCP tool and runs its check before your code. The example in the README uses `guarded_tool`, which checks identity, then scope, then the caller's rate limit ([ADR-0009](adr/ADR-0009-guarded-tool.md)).

- **Auth:** `JWTAuth` verifies HS256 tokens with a shared secret, or RS256 tokens against a JWKS endpoint with key caching and rotation through PyJWT, and checks `aud` and `iss` when configured. `requires_scope` and `auth_tool` refuse the call before the tool body runs. `APIKeyAuth` stores SHA-256 hashes of keys. Code: [`auth.py`](../mcp_toolkit/framework/auth.py); design: [ADR-0006](adr/ADR-0006-oauth-2.1-resource-server.md).
- **Read-only SQL:** the database server's `PostgresClient` and its SQL generator parse each query with sqlglot and accept only an allowlist: `SELECT`, set operations, `VALUES` and `EXPLAIN` without `ANALYZE`. They reject DML/DDL anywhere in the tree (including inside a CTE), `SELECT ... INTO`, `COPY`, statements sqlglot can't parse (`SET ROLE`, `VACUUM`), row locks, and the functions on a fixed list, such as `pg_read_file`, `pg_terminate_backend`, `dblink` and `set_config` ([`sql_safety.py`](../mcp_toolkit/servers/database_query/sql_safety.py), called from [`postgres_client.py`](../mcp_toolkit/servers/database_query/postgres_client.py) and [`sql_generator.py`](../mcp_toolkit/servers/database_query/sql_generator.py)). A function that is not on the list passes, also one of your own. So connect with a read-only Postgres role, and revoke `EXECUTE` from `PUBLIC` on functions it must not call: Postgres grants a new function to `PUBLIC`, so every role can run it.
- **Caching and rate limits:** `cached_tool` keys on the server name, registered tool name and arguments with a TTL; `RedisCache` raises on connection errors unless you pass `fallback_to_memory=True` ([`caching.py`](../mcp_toolkit/framework/caching.py), [ADR-0002](adr/ADR-0002-caching-tier-strategy.md)). `rate_limited_tool` keeps a sliding window per `caller_id`, `client_id` or `user_id` ([`rate_limiter.py`](../mcp_toolkit/framework/rate_limiter.py), [ADR-0005](adr/ADR-0005-rate-limit-distribution.md)). The window is per-process by default; [`RedisSlidingWindow`](../mcp_toolkit/framework/rate_limiter.py) shares it across processes behind the `redis` extra: `EnhancedMCP("orders", rate_limiter=RateLimiter(backend=RedisSlidingWindow(url)))`.
- **Telemetry and cost:** `TelemetryProvider` records a span for each cached, rate-limited or auth-gated call and exports real OpenTelemetry spans over OTLP when started with `initialize(use_otel=True)` ([`telemetry.py`](../mcp_toolkit/framework/telemetry.py)). `CostTracker` turns provider usage objects into USD from a dated price table ([`costing.py`](../mcp_toolkit/framework/costing.py), [`pricing/2026.json`](../mcp_toolkit/pricing/2026.json)).
- **Testing, servers and A2A:** `MCPTestClient` calls tools in-process for unit tests ([`testing.py`](../mcp_toolkit/framework/testing.py)). The package has servers for databases, web pages, files, analytics and multi-LLM routing ([`mcp_toolkit/servers/`](../mcp_toolkit/servers/)). Email, calendar, GoHighLevel CRM and Gemini embedding are examples that start on mock data ([`examples/servers/`](../examples/servers/)). `A2AAdapter` is an experimental task bridge: it wraps any server in in-process async methods (`get_agent_card`, `handle_task`, `stream_task`) that build an agent card, run one tool call per task, yield SSE-formatted status events and post webhook updates. It registers no HTTP routes, so you serve them yourself. It has not been tested against an independent A2A client ([`a2a_adapter.py`](../mcp_toolkit/framework/a2a_adapter.py), [ADR-0007](adr/ADR-0007-mcp-a2a-boundary.md)).

## The same refusal in MCP Inspector

[MCP Inspector](https://github.com/modelcontextprotocol/inspector) is the protocol project's own client. This is its 2.19.0 web page, connected over stdio to the database example, on 2026-12-23.

<img src="assets/inspector-refusal.png" width="960" alt="MCP Inspector connected to the database-query server. The run_sql tool is marked read-only. Its input is WITH d AS (DELETE FROM items RETURNING *) SELECT * FROM d. The result is a tool error: Query refused: only one read-only statement is allowed.">

The same call from its command line returns `"isError": true` with that text (needs Node.js):

```bash
npx @modelcontextprotocol/inspector@2.19.0 --cli --method tools/call --tool-name run_sql \
  --tool-arg "sql=WITH d AS (DELETE FROM items RETURNING *) SELECT * FROM d" \
  -- uv run --frozen python examples/database_query_usage.py --serve
```

## A cold run

[`scripts/cold_run.py`](../scripts/cold_run.py) reads the commands from the README, runs them in an empty folder with an empty uv cache, and times them. [The run on 2026-12-23](assets/cold-run-2026-12-23.txt) cloned this branch from GitHub on an Apple M4. It took 33.0 seconds to the refused `DELETE` and 68.6 seconds with the full test suite. Most of the first figure is downloading packages, so it varies. Its commit, `920ef78`, had 1703 passing tests; a later commit can have more.

## How it's evaluated

| Signal | What runs | When |
|---|---|---|
| **Unit and gate tests** | `pytest tests/` with the coverage floor from [Results](#full-results), on every Python version in the [CI matrix](../.github/workflows/ci.yml) | Every push and every PR to `main` |
| **Security gate** | Forged signatures, expired tokens, wrong algorithm, missing token, insufficient scope, and a check that the tool body never runs on bad auth ([`test_gate_security.py`](../tests/gates/test_gate_security.py)) | Part of the test suite |
| **SDK stdio round trip** | Starts two examples as child processes over MCP: the basic server returns a result, and the database server returns rows, then refuses the hidden `DELETE` ([`test_stdio_transport.py`](../tests/test_stdio_transport.py)) | Part of the test suite |
| **Five gates** | Schema, security, semantic, scale and safety suites ([`tests/gates/`](../tests/gates/)) | Part of the test suite |
| **Adversarial corpus** | Structure checks on the corpus ([`test_corpus.py`](../tests/adversarial/test_corpus.py)); every case dispatched through the real gate, outcome compared with `expected_blocked`, 5 known gaps pinned as strict xfail; every case again through `guarded_tool`, which must answer the same ([`test_gate_safety.py`](../tests/gates/test_gate_safety.py)) | Part of the test suite |
| **Lint and types** | `ruff check mcp_toolkit tests examples/servers` with a pinned rule set, then `pyright` on `mcp_toolkit` and `examples/servers` | Every CI run; a weekly [lint canary](../.github/workflows/lint-canary.yml) tries the newest ruff without blocking |
| **Behavior checks** | `python evals/run_evals.py`: multi-LLM routing cases run through the production `query_cheap` and `query_best` tools with stub providers (no API key), including a recovery-after-outage case | Every CI run |
| **Wheel check** | Builds the wheel and sdist, installs the wheel into a clean venv, imports `EnhancedMCP`, boots the installed gateway and compares an SDK client transcript with the committed one | Every CI run |
| **Postgres integration** | Reads, refusals and limits against a `postgres:16` service container through a read-only role ([`test_postgres_client.py`](../tests/test_database_query/test_postgres_client.py), [`test_database_http.py`](../tests/test_database_http.py)); the job fails if any test is skipped | Every CI run, `integration` job |
| **Redis integration** | The 5 real-Redis rate-limiter tests ([`test_rate_limiter_redis.py`](../tests/test_framework/test_rate_limiter_redis.py)): shared counter, reset, key TTL of one window and real-time window expiry, against a `redis:7` service container; the job fails if any test is skipped | Every CI run, `redis` job |
| **Deterministic smoke checks** | `python evals/quality/runner.py`: 10 fixed checks (routing, cost, JWT, cache). `--judge` adds LLM-as-judge scoring on manual dispatch with a key; no judged run is committed | [Nightly workflow](../.github/workflows/evals-nightly.yml) |

Run the same checks locally:

```bash
uv sync --frozen                             # pytest, ruff, pinned pyright
uv run ruff check mcp_toolkit tests examples/servers
uv run pyright mcp_toolkit examples/servers
uv run pytest tests/ -q --cov=mcp_toolkit    # CI also enforces the coverage floor in Results
uv run python evals/run_evals.py

# Postgres integration tests (need a real database)
INTEGRATION=1 DATABASE_URL=postgres://... ADMIN_DATABASE_URL=postgres://... uv run pytest tests/test_database_query/test_postgres_client.py tests/test_database_http.py

# Redis integration tests (need a real Redis)
INTEGRATION=1 REDIS_URL=redis://localhost:6379 uv run pytest tests/test_framework/test_rate_limiter_redis.py
```

## Full results

The auth and scope gate is tested against a 45-case adversarial corpus (prompt injection, token forgery, scope escalation, cache poisoning, data exfiltration). Of the cases it should block, 20 of 24 blocked. Of the cases it should let through, 4 of 5 passed. The 5 known gaps are strict xfail tests, listed under [limits](LIMITS.md). The other 16 cases run but are not counted: they send a valid token that holds the scope, so the gate lets them through whatever their text says. Reproduce with `uv run pytest tests/gates/test_gate_safety.py -q`. Every number below comes from a committed file or a command that needs no API key and no network.

| Metric | Result | n | Dataset | Date | Model | Baseline | Reproduce |
|---|---|---|---|---|---|---|---|
| Corpus cases the token and scope gate should block | **20 of 24 blocked**; the other 4 are strict xfails | 24 cases | [`injection_corpus.jsonl`](../tests/adversarial/injection_corpus.jsonl) | 2026-12-29 | none (deterministic gate) | the corpus labels | `uv run pytest tests/gates/test_gate_safety.py -q -k "test_case_through_gate and must_block"` |
| Corpus cases the same gate should let through | **4 of 5 passed**; the other one is a strict xfail | 5 cases | [`injection_corpus.jsonl`](../tests/adversarial/injection_corpus.jsonl) | 2026-12-29 | none (deterministic gate) | the corpus labels | `uv run pytest tests/gates/test_gate_safety.py -q -k "test_case_through_gate and must_pass"` |
| [Official MCP conformance suite](https://github.com/modelcontextprotocol/conformance) 0.2.0, spec revisions 2026-07-28 and 2025-11-25, over HTTP against a small test server with `guarded_tool`, `traced_tool` and the bearer check | **26 of 26 accepted** when the server streams its replies. **24 of 26 accepted** with one JSON reply per call, which is what the database server over HTTP and the gateway send: `tools-call-with-progress` is refused on both revisions, because such a reply has no room for progress messages ([`conformance-json.txt`](assets/conformance-json.txt)). In both modes 4 single checks of one scenario are [excused by name](../tests/conformance/expected-failures.yml), because they need diagnostic tools this library does not have. Four more tool and transport scenarios are left out and do not pass against the test server; `NOT_RUN` in [`conformance.py`](../scripts/conformance.py) names them | 26 scenario runs in each mode | [`conformance.txt`](assets/conformance.txt) | 2026-12-29, JSON 2026-12-30 | none | n/a | `uv run python scripts/conformance.py`, with `--json` for the second result (needs Node) |
| SQL statements the read-only check must refuse, and look-alikes it must allow | **167 of 167 refused** (165 break a rule that the check names; only the parser refuses the other 2), **35 of 35 allowed**. Each refused statement states its reason in the file, and the test fails if the check names another rule. `run_sql` parses first, so a few of the 165 stop at a parse error there; all 167 are refused either way. sqlglot misreads `CHECKPOINT` as a column name, and its locked version misreads `DISCARD ALL`, `LISTEN` and `NOTIFY` too; they count among the 165, because only listed statement types pass | 202 | [`sql_corpus.jsonl`](../tests/adversarial/sql_corpus.jsonl) | 2026-12-30, split 2027-01-01 | none | n/a | `uv run pytest tests/adversarial/test_sql_corpus.py -q` |
| Live models answering ordinary questions about synthetic data through the HTTP server, with row policies | **24 of 24 right**; another caller's data in 0 of 3 episodes, and in 2 of 2 on a control without policies | 5 episodes, 8 questions each | [`evals/live_model`](../evals/live_model/README.md) | 2026-12-29 | Claude Haiku 5.5, Sonnet 5.6, Opus 5.6 | the same database without policies | `python evals/live_model/score.py evals/live_model/runs/2026-12-29` (rescores the committed log) |
| Line coverage of `mcp_toolkit` | at least **92%** (CI floor **80%**); a whole percent that holds on every Python version in CI, because the exact figure moves with the version | 1 run | [`tests/`](../tests/) | 2026-12-29 | none | CI floor in [`ci.yml`](../.github/workflows/ci.yml) | `uv run pytest -q --cov=mcp_toolkit` |
| Behavior checks with stub providers: multi-LLM routing, cache, A2A, rate limits | **29/29** | 29 | [`evals/`](../evals/) | 2026-12-23 | none (stub providers behind the production routing tools) | n/a | `uv run python evals/run_evals.py` |
| Deterministic smoke checks (routing, cost, JWT, cache) | **10/10** | 10 | [`evals/quality/`](../evals/quality/) | 2027-01-01 | none; the LLM judge has no committed run | n/a | `uv run python evals/quality/runner.py` |
| In-memory cache P50 latency, hit vs miss, on a mock tool | **0.013 ms** hit vs **0.028 ms** miss (**2.1x**) | 500 iterations | [`benchmarks/run-2026-11-17.txt`](../benchmarks/run-2026-11-17.txt) | 2026-11-17 | none | cache miss | `uv run python benchmarks/bench_cache.py` |

Python 3.13.11, macOS arm64 (Apple M4). The cache row measures decorator overhead around a tool that only awaits `asyncio.sleep(0)`, not tool work; repeat runs printed 2.0x to 2.2x. Each number is registered in [`docs/claims.yaml`](claims.yaml), and `python scripts/check_claims.py --check` fails CI when a README number has no entry. Scope and gaps: [Decisions, failures, limits](LIMITS.md).

<p align="center">
  <img src="assets/terminal-demo.png" width="720" alt="Terminal capture. uv run python examples/guarded_tool.py prints order 42: shipped for the caller's own order, then Error executing tool get_order: Not found: no such order for this caller for another caller's order, then Error executing tool get_order: Unauthorized: malformed token for a string that is not a token. uv run pytest on tests/gates/test_gate_safety.py then reports its passes and its strict xfails, the known gaps." />
</p>
<p align="center"><sub>Real output of the two commands shown. Regenerate with <code>uv run --with pillow python scripts/render_terminal_demo.py</code>.</sub></p>
