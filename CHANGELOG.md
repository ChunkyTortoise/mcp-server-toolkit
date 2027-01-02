# Changelog

All notable changes to mcp-server-toolkit are documented here.

## [Unreleased]

### Breaking Changes

- The `email`, `calendar`, `crm_ghl` and `gemini_embedding` servers moved out of the package to `examples/servers/`. Import them as `examples.servers.<name>` from a checkout. Their console scripts (`mcp-toolkit-email`, `-calendar`, `-crm-ghl`, `-embedding`), the `gmail` and `gcal` extras and `mcp_toolkit.framework.demo_mode` are gone. They start on mock data, so they are examples, not part of the library. Run from a checkout, they exit with an error when they would start on a mock client, unless `MCP_TOOLKIT_DEMO=1` is set.
- Python 3.11.5 is now the minimum. The `soupsieve` releases that fix the CSS selector denial-of-service advisories do not support older versions, and the web scraping server passes a caller's selector to that library.
- `database_query`: the module-level `mcp` server and `configure()` are gone. Build a server with `create_server(DatabaseServerSettings(...), db_client, llm=None)`. `DefaultLLMProvider` is removed and `SQLGenerator(llm=...)` requires a provider: `query_database` and `explain_query` are registered only when an explicit `llm` is passed.
- `database_query`: the server always validates as Postgres (the client it ships with); there is no `dialect` setting. Schema inspection reads columns with one fixed query and needs `table_schema` and `table_name` in each `information_schema.columns` row.
- `web_scraping`: `extract_data` is offered only after `configure(llm=...)`. Before, the `mcp-toolkit-web` command had no model and answered every `extract_data` call with an empty object and no error. The `DataExtractor` class itself is unchanged: built without an `llm` it still returns an empty result. A failed extraction now raises `ToolError`, so the result has `isError` set.
- `_extract_scopes` splits a scope string on U+0020 only (RFC 6749 section 3.3) and takes the first claim present among `scope`, `scp` and `permissions`, so an empty `scope` grants nothing. Corpus cases inj-41 and inj-43 now match their labels (40 of 45, 5 known gaps); inj-13 (`read\nadmin`) is relabelled blocked. Breaking for issuers that separate scopes with tabs or newlines, or send `scope: ""` with grants in `scp` or `permissions`.

- `JWTAuth`, `JWTTokenVerifier` and the gateway refuse an HS256 secret shorter than 32 bytes with `ValueError` (RFC 7518 section 3.2); the gateway CLI exits 2 on a short `MCP_JWT_SECRET`. Use `python -c 'import secrets; print(secrets.token_hex(32))'`.
- `OAuthAuth` is no longer exported from `mcp_toolkit` or `mcp_toolkit.framework`; import it from `mcp_toolkit.framework.auth` if a test still needs the stub.

- `query_cheap` and `query_best` raise `ToolError` when no provider answers, so the result has `isError` set and the span records a failure. Before, they returned `Error: No ... providers available.` as a successful result.
- `RedisCache` stores entries under `mcp:cache:` instead of `mcp:`. Entries written by an older version are not read again and expire by their TTL; `clear()` no longer removes them.
- `cached_tool` entries have a new key format, so `CacheLayer.make_key(...)` alone no longer names one and deleting by it does nothing. Use the new `EnhancedMCP.cache_key(tool_name, **arguments)` with `cache.delete()`. It converts arguments and fills in defaults as a call does, and raises `ValueError` for a tool or argument it does not know.
- `auth_tool`, `guarded_tool` and `requires_scope` raise `ValueError` for a function with `Resolve(...)` parameters. The SDK fills those before it calls the tool, so before any check these decorators make. Load the value in the tool body instead.
- `rate_limited_tool` counts under new keys: server name, tool name, whether the caller was verified or named by an argument, then the caller. Code that passes an old key to `rate_limiter.reset()` or `configure()` must change, and counts already in Redis start again.
- `SQLGenerator.validate()` raises `SQLCheckUnavailable` (an `ImportError`) when sqlglot is not installed. Before, it returned `(False, "SQL parsing error: ...")`, which read as a verdict on the SQL.

### Added

- `database_query.run_sql(sql)`: one read-only statement, validated by the shared AST validator, read one row at a time through a server-side cursor in a READ ONLY transaction, with a row cap (`MCP_DB_MAX_ROWS`, default 100), a byte budget on the rows read (`MCP_DB_MAX_RESULT_BYTES`, default 1000000), a server-side `statement_timeout` set on every transaction (`MCP_DB_STATEMENT_TIMEOUT_MS`, default 5000), an output size cap (`MCP_DB_MAX_OUTPUT_CHARS`, default 20000) and a truncation note. sqlglot log records are dropped while caller SQL is parsed, so statement text does not reach the logs, and `ts_stat` and `ts_rewrite` (which run SQL from a string) join the function denylist.
- `mcp-toolkit-db` serves authenticated streamable HTTP with `MCP_TRANSPORT=streamable-http`: it requires `DATABASE_URL`, `MCP_ISSUER`, `MCP_RESOURCE_URL` and one of `MCP_JWKS_URI` or `MCP_JWT_SECRET`, applies the gateway bind/Host/Origin rules, and requires `db:read` on every call. The server lifespan opens and closes the asyncpg pool (`PostgresClient(dsn=...)`).
- `mcp-toolkit-db` over HTTP sets `mcp.caller` to the `sub` of the verified token inside each read-only transaction, so a row-level-security policy can limit a caller to their own rows. `examples/row_level_security.sql` is a tested policy. In your own server, pass `PostgresClient(identify_caller=True)`. Tables without a policy behave as before (ADR-0012).
- `mcp-toolkit-db` over HTTP checks its database role when the connection pool opens, and exits with status 1 if the role is a superuser, has `BYPASSRLS`, can `SET ROLE` to such a role, can reach the server's files or programs, or cannot be checked. Write grants and other wide rights are logged as warnings, and stdio only warns. For your own server there is `PostgresClient(role_check="refuse")`; the default for a `dsn` is `"warn"`, and a `pool` you pass is not checked. Over HTTP, a failed connection at startup now also exits with status 1 and one line.
- `DatabaseServerSettings.max_cell_chars` (default 1000): a longer cell is cut with a `... (+N chars)` marker, so one huge value cannot fill the output.
- `EnhancedMCP.guarded_tool(scope=, auth=, max_calls=)`: identity, scope and a per-caller rate limit on one tool, in that fixed order (ADR-0009). An identity verified by the HTTP transport wins over a token argument. The scope of a token argument is decided by `auth.check_scope`, so an override is obeyed; an HTTP identity is judged by the scopes of its verified token. A call refused for identity or scope does not spend the caller's allowance.
- `EnhancedMCP(cache=, rate_limiter=)` accept a Redis-backed cache or limiter. Before, the decorators had no public way to use a shared limiter.
- `mcp-toolkit-db` over HTTP limits `run_sql` to 60 calls a minute per caller in each process (`MCP_DB_MAX_CALLS_PER_MINUTE`). Local stdio use stays unlimited.
- `PostgresClient(acquire_timeout_ms=, max_queries_per_caller=)`: how long a query waits for its turn (default 2000) and how many queries one caller verified over HTTP can run at a time (default 2; never more than the pool size minus one, but at least one). `mcp-toolkit-db` uses both defaults. The acquire timeout is one wait for two things: first for room under the caller's limit, then for a free place in the pool. Opening a connection counts only against the query's own time limit. A query whose turn does not come in time fails with `DatabaseBusyError`, or with its subclass `CallerBusyError` when the caller's own queries were in the way, and the client reads an error that contains `Query not run`.
- `EnhancedMCP.traced_tool`: one span per call with the hashed HTTP subject, no caching or rate limiting.
- README rewritten around a refused `DELETE`, and shortened. The decisions, failures and limits moved to `docs/LIMITS.md`, and the parts, tests and full results to `docs/EVIDENCE.md`. The claims check scans both.
- `examples/database_query_usage.py --serve` runs the in-memory database server over stdio for any MCP client. `docs/EVIDENCE.md` shows it refusing a `DELETE` in MCP Inspector.
- `evals/live_model`: three Claude models answer questions through the HTTP server, with and without row policies, with the call log and a scorer that needs no model.
- `scripts/conformance.py` runs the official MCP conformance suite against `guarded_tool`, `traced_tool` and the bearer check, on both current spec revisions, with streamed replies or (`--json`) the plain JSON replies the database server over HTTP and the gateway send. The results are in `docs/assets/conformance.txt` and `docs/assets/conformance-json.txt`.
- `scripts/cold_run.py` runs the README's own commands in an empty folder with an empty uv cache and times them.
- CI `integration` job boots the database server on HTTP against the `mcp_reader` role with an in-process RSA JWKS (`tests/test_database_http.py`).
- `examples/observability/verify_otlp.py`: end-to-end OTLP verification: a probe span through the real OTLP exporter plus a backend query check, writing a dated JSON artifact (header values never recorded). Hosted deploy-and-verify steps live in the observability README; the claims ledger registers `otlp-hosted-verification` as historical until a hosted run is captured.
- `docs/RELEASING.md`: the release checklist: Trusted Publishing setup, pre-publish gates, the `v0.4.0` tag-timing caveat, and the documentation truth flip that must land the day a version publishes.
- Opt-in Redis backend for `RateLimiter`: `RedisSlidingWindow` (ADR-0005) shares the sliding window across processes behind the `redis` extra. Failure semantics follow `RedisCache`: transient errors raise unless `fallback_to_memory=True`, which returns to per-process limits. `RateLimiter.get_remaining_async()` reads the count from either store; the synchronous `get_remaining()` stays per-process and raises `RuntimeError` naming the async twin when a Redis backend is configured.
- `docs/COMPARISON.md` and `examples/compare_with_plain_sdk.py`: the same SQL through a plain SDK server and through the toolkit, with the cases where a role with only `SELECT` grants is just as good, one where the `default_transaction_read_only` setting does not stop a write, and two where the toolkit is worse. No model is called.

### Changed

- `database_query`: a query that fails for a mistake in its SQL now says which kind and where, for example `Query failed: no such column (line 2, character 3)`. Before, every such mistake was `Query failed`. The text is still fixed: no SQL, value, name or driver message is returned.
- `query_cheap` and `query_best` log a warning with the provider's name and the exception type when a provider fails and the next one is tried. Before, the failure left no log line. The exception message is left out because it can hold an API key.
- Dependency minimums: PyJWT 2.15.1, `opentelemetry-exporter-otlp-proto-http` 1.45.2, and for development pytest-asyncio 1.5.0 and ruff 0.17.7. The `auth` extra now asks for `PyJWT[crypto]`. It named an extra that PyJWT does not have, so `cryptography`, needed for RS256, was installed only because `mcp` requires it.
- `cached_tool` accepts JSON values, tuples, pydantic models, enums, bytes, dates, datetimes, decimals and UUIDs as cacheable arguments. A call with any other type, such as `SecretStr`, a set or a dataclass, runs uncached and logs one warning per tool; `cache_key()` raises `ValueError` for it. Keys for plain JSON arguments are unchanged. For a model, `cache_key()` needs the same fields the call sent, because a field left out and a field sent with its default are different arguments.
- `database_query` tools report failures as `ToolError` (`isError`) with fixed messages; SQL text, driver messages and credentials are not returned or logged (logs carry the exception class only). Every tool has a title and `readOnlyHint`.
- Publishing moves to PyPI Trusted Publishing (OIDC) via `.github/workflows/publish.yml`: no API token, gated by the `release` environment, with a manual trigger because the `v0.4.0` tag predates the workflow.
- `pyproject.toml` description now names the streamable-HTTP gateway command and calls the bundled servers "pre-built", matching what 0.4.0 ships.
- `tests/gates/test_gate_safety.py` now dispatches every adversarial corpus case through the real auth and scope gate and compares the outcome with `expected_blocked`. The corpus grows from 30 to 45 cases (inj-31 to inj-45, from an outside review): 38 match, 7 are strict xfails (inj-01, inj-02, inj-03, inj-05: no content filter; inj-26: the corpus expects a future-`iat` token to pass, but PyJWT rejects it; inj-41: an empty `scope` falls through to `permissions`; inj-43: a scope value is split on U+00A0). Placeholder token names in the corpus are replaced by real tokens minted in the test. README and claims ledger state the real figures.
- Test count: from 877 collected at the `v0.4.0` tag to 1185 collected. The Redis integration tests run under `INTEGRATION=1` with `REDIS_URL`, like the Postgres ones.
- Docs: the fixed checks in `evals/run_evals.py` and `evals/quality/` are now called behavior checks and smoke checks in the docs, and `evals/RESULTS.md` says that no model is called. They test this library's code with stubs. The live-model results are in `evals/live_model`.

### Fixed

- `database_query`: `MCP_DB_STATEMENT_TIMEOUT_MS` now limits a whole query, from the wait for a connection to the last row. Before, Postgres started its clock again for each row, so a query whose rows were each just inside the limit could hold a connection for up to 101 times the limit with the default row cap. Nor was there a limit on the wait for a connection or on how many connections one caller held, so one caller's slow queries could keep everybody else waiting. A connection on which Postgres stops answering is now closed instead of being waited for.
- `database_query`: `list_tables`, and the schema text sent to an `llm`, now show primary and foreign keys. The code for printing them existed, but nothing read them from the database. A key that names a table or column the role cannot see is left out, and the list says so when the keys could not be read.
- `database_query`: a column whose name is not a plain identifier (letters, digits and `_`, not starting with a digit) is left out of `list_tables` and of the schema text sent to an `llm`, with the keys that use it. Before, such a name was printed as it is, so a name with a line break could put instructions in the prompt. The listing says how many columns each table has left out. The same identifier check, also used for vector search names, no longer accepts a line break at the end.
- `database_query`: the schema is read again after 60 seconds (`DatabaseServerSettings.schema_cache_seconds`). Before, a server kept the first listing until it was restarted, so new tables never appeared and dropped ones stayed.
- The shipped servers and the gateway example report the package version to clients. Before, `serverInfo.version` was empty. The conformance suite found it.
- `explain_query` refuses generated SQL that holds more than one statement, as `run_sql` and `query_database` already did. Before, it showed two reads such as `SELECT 1; SELECT 2` as valid SQL. `SQLGenerator.validate()` and `generate_and_validate()` now apply the same one-statement rule.
- The README reported the adversarial corpus as one figure over cases to block and cases to let through. The two are now counted apart: 20 of 24 blocked, 4 of 5 passed. 16 cases that the gate cannot fail still run and are not counted. Case inj-07 now carries a well-formed token signed with another secret; before, it was refused as malformed and never reached the signature check.
- `mcp-toolkit-gateway`: a call refused for its scope no longer uses up the caller's rate limit. Both example tools now use `guarded_tool`, which checks the scope first.
- `mcp-toolkit-db`: `--help` says that the command has only `run_sql` and `list_tables`, and that stdio has no call limit. Over stdio the server also prints the second point to stderr when it starts.
- `examples/database_query_usage.py` also tries a plain `DELETE`, which SQLite would run. Before, its only refused statement was one that SQLite rejects by itself, so the row count at the end proved nothing.
- `database_query`: the schema text sent to the LLM and shown by `list_tables` and `explain_query` no longer says `Estimated rows: 0` for every table. Nothing counts rows, so the line now appears only when `TableInfo.row_count_estimate` is set. Its default is `None` instead of `0`.
- `A2AAdapter`: a completed task carries the text the tool returned, in `handle_task` and in `stream_task`. It used to carry the printed form of the SDK's result object (`meta=None content=[...]`). Text blocks and embedded text files are joined by newlines, a result with only structured content is given as JSON, and images, audio and links are left out. A result marked as an error, or one that asks for more input, now ends the task as `failed`; before, both ended as `completed`.
- `InMemorySlidingWindow`: when the table is full, every expired bucket is dropped before a live one is evicted. Before, the search stopped at the least recently used live bucket, so with mixed window lengths a caller still over its limit could be forgotten and allowed again.
- `query_database` and `explain_query`, which call a model, now have the same per-caller limit over HTTP as `run_sql`. Only servers built with an `llm` have these tools.
- `run_sql` shows `path` and `polygon` values as Postgres writes them, such as `((0,0),(1,1))`, also inside arrays and rows. They used to appear as `<asyncpg.pgproto.types.Polygon object at 0x...>`. A composite value is now shown as a dict of its fields.
- `MCP_DB_MAX_RESULT_BYTES` counts UTF-8 bytes, also for text inside arrays. It used to count characters, so text outside ASCII could pass it by up to four times.
- The database server's character limit now covers the whole reply. The notice about a cut result, the SQL shown by `query_database` and the schema shown by `explain_query` used to come on top of it. `query_database` and `explain_query` show the generated SQL in full or fail with `ToolError`; `query_database` then runs nothing.
- `traced_tool`, `cached_tool`, `rate_limited_tool` and `auth_tool` now use a tool's registered name in spans, audit lines and rate-limit keys. Tools built by one factory function shared one allowance and one span name. The name is percent-encoded in rate-limit keys, so no two tools can share one. `requires_scope(auth, scope, tool_name=...)` sets the name for its audit lines when the tool is registered under another name than its function.
- Only text that starts with the word `Error` counts as a failed call. `Errors found: 0` no longer does.
- The database example runs its SQL on an in-memory SQLite table. It used to return the same three rows for any query.
- Messages about a missing package now say how to install it from a checkout. They used to name `pip install mcp-server-toolkit[...]`, which installs the old 0.1.0 preview from PyPI.
- A tool that returns text starting with `Error` is now recorded as a failed call (`tool.outcome=error`, `tool.success=false`). Before, the span said `ok`, while `cached_tool` already treated the same text as a failure.
- Every toolkit decorator now runs a plain (non-async) function in a worker thread. Before, the function ran, then the call failed because its result was awaited. The threads are the ones the SDK uses for plain tools, not asyncio's default pool, so slow tools do not delay the signing-key lookup of another caller's sign-in.
- A function that a toolkit decorator has registered cannot be decorated again under a different `name`; it raises `ValueError`, as stacking under one name already did. The same rule covers a function registered with the SDK's own `@mcp.tool()`. Register each function through one decorator.
- `cached_tool` no longer caches a result that starts with `Error`. Before, `query_cheap` stored `Error: No cheap providers available.` for 300 s, so an identical call after providers recovered still returned the error. The routing eval pinned as `cheap-xfail-01` is now the passing case `cheap-recovery-01` (29/29), and `TestQueryCheapErrorsNotCached` covers it.
- `cached_tool` on a `RedisCache` no longer stores a result that is not plain JSON, such as a pydantic model. A hit used to return altered data, which the client saw as an error. Such a call runs uncached and logs one warning per tool; return a dict, for example `model.model_dump(mode="json")`, to have it cached. The in-memory cache still stores any result.

### Security

- `examples/claude_desktop_app/setup.sh` writes `claude_desktop_config.json` readable by its owner only (mode 0600), both when it creates the file and when it merges into an existing one, because the config can hold API keys. A merge tightens a config that other users could read.
- `database_query`: a Unicode-escaped identifier (`U&"..."`) is refused. sqlglot kept the escapes while Postgres decoded them, so a denied function such as `pg_terminate_backend` passed the validator. The read-only role still blocked writes and ungranted tables, but the role could end its own other sessions. A live Postgres test covers it. Tested on sqlglot 30.24, 30.31 and 30.40, because newer versions decode these names themselves.
- `database_query`: a denied function called in dot notation, `(value).function`, is refused. Postgres runs it as a normal call and the function check did not see it, so a caller could reach functions such as `pg_terminate_backend` within the limits of its database role. Writes stayed blocked by the statement check and the read-only transaction.
- `database_query`: `EXPLAIN` options must be plain words, so a quoted or escaped `ANALYZE` is refused. The function list now also covers index maintenance, snapshot export, server configuration files and functions added in Postgres 17 and 18.
- `database_query`: the read-only check refuses the Postgres views and functions that show the SQL text of other sessions, or of earlier queries on a pooled connection, because callers share one database role. It also refuses the `tablefunc` and `xml2` functions that run SQL from a string. The earlier advice to revoke access to one view was not enough. `examples/row_level_security.sql` now sets `track_activities = off` on the role, which needs a superuser and hides that role's queries from monitoring. It does not cover prepared statements (`docs/LIMITS.md`). Live Postgres tests cover both layers.
- `database_query`: the SQL check refuses a statement when sqlglot keeps part of it as unread text, except after a leading `EXPLAIN`, whose text is checked on its own.
- `database_query`: the SQL check refuses a string that comes right after an `E'...'` string. Postgres and sqlglot could end the second string at different places, so a denied function could run unseen, within the limits of the database role.
- `database_query`: the SQL check now also splits each statement by Postgres's own rules for strings, names and comments (`postgres_lexer.py`), and refuses it if sqlglot splits it differently. A name with a non-ASCII space in it, often pasted from a web page, is one such case.
- `database_query`: the SQL check refuses a denied function name before an opening parenthesis wherever it stands. sqlglot read some calls as an alias, as in `SELECT 1 join limit nextval(1)`, so they passed the check and ran within the limits of the database role. The read-only transaction of `run_sql` still stopped the ones that write. A CTE or alias with such a name and a list of columns is refused too.
- `database_query`: the SQL check refuses `EXPLAIN` of an `EXPLAIN`, which Postgres refuses as well. Each one made the check read the statement again.
- A written corpus of 202 SQL statements for the read-only check (`tests/adversarial/sql_corpus.jsonl`).
- `APIKeyAuth.register_key(scopes=[])` grants no scope. Before, an empty list silently became `["read"]`; only an omitted `scopes` does now.
- `cached_tool` keys on the server name and the registered tool name. Before, two tools built by one factory function shared entries and could return each other's results.
- Servers that share one `rate_limiter` keep separate allowances for tools of the same name, and an id passed as an argument never counts against a caller verified over HTTP.
- `RedisCache.clear()` deletes cache entries only. Before, it also deleted the rate limiter's windows when both used one Redis database, which reset every caller's limit.
- `database_query` reports "SQL checking is unavailable" when `sqlglot` is not installed, instead of reporting a refusal. No query ran in either case.
- Outbound calls share one address classifier (`mcp_toolkit.framework.net_safety`) covering IPv4 embedded in IPv6 (mapped, NAT64, 6to4); the A2A webhook is checked and never follows redirects, and DNS lookups run off the event loop. The scraper drops client auth, not just headers, when a redirect leaves the original origin, and scrape tools return a generic `ToolError` on refusal.
- Gemini API keys are sent in the `x-goog-api-key` header, not URL query strings; the A2A example binds `127.0.0.1`.
- Dependency bumps for advisories tracked by Dependabot: the `files` extra floor moves to `pypdf>=6.21.4` (GHSA-6c7f-9265-g8fw, GHSA-jr96-gvgh-j3r4, GHSA-gmh7-3g9r-mjh5: repeated/malformed xref and missing-object references could blow up runtimes; the bump also picks up the 6.20.x to 6.21.1 fixes), and the lock resolves `certifi` to 2026.10.23 (GHSA-6q48-6c7w-9gw2: emSign root CAs with compromised intermediate keys). `certifi` is transitive (via `httpx`); the floor applies to this repo's lockfile and environments, and a fresh downstream resolve takes the patched release by default.
- `database_query`: `run_sql` cells escape `|`, `\`, and line breaks and print `NULL` explicitly, so a stored value cannot add rows or columns to the table; the header row counts against `max_output_chars`. `list_tables` output is capped at `max_output_chars`, and a table with a non-identifier name is skipped instead of failing the whole listing. Repeated column names (`SELECT a.id, b.id`) keep every value (`id`, `id_2`). `PostgresClient.open()` counts a user only after the pool exists and creates one pool under concurrent opens.
- HTTP gateway: a non-loopback bind now requires `MCP_BIND_PUBLIC=1`, `MCP_ISSUER`, `MCP_RESOURCE_URL` and an exact `MCP_ALLOWED_HOSTS` list. `MCP_ALLOWED_HOSTS` and `MCP_ALLOWED_ORIGINS` feed SDK Host/Origin checks on every bind, forwarded identity headers are ignored, and `docs/DEPLOYMENT.md` documents the rules.

## [0.4.0] - 2026-10-24

<!-- TODO(Cayman): the v0.4.0 tag is dated 2026-10-25 and v0.3.0 is dated 2026-10-02 (heading below says 2026-04-26). Pick release dates or tag dates. -->

### Breaking Changes

- Requires `mcp>=2.3,<3`; mcp 1.x is no longer supported. `EnhancedMCP` now extends `mcp.server.mcpserver.MCPServer` (FastMCP's 2.x name), and the toolkit's `Unauthorized`, `Forbidden` and `RateLimited` subclass `mcp.server.mcpserver.exceptions.ToolError`. Transport options such as `host`, `port` and `json_response` are no longer constructor arguments: pass them to `run()` or `streamable_http_app()`. The gateway keeps its JSON responses through `mcp_toolkit.gateway.app.HTTP_OPTIONS`.
- mcp 2.x reports any tool exception that is not a `ToolError` to the client as `Error executing tool <name>`, without the original message. Raise `ToolError` (or a toolkit subclass) for failures the caller should read.
- `MCPTestClient` takes an `MCPServer` and drives `call_tool_result` through `mcp.Client` (2.x removed `mcp.shared.memory.create_connected_server_and_client_session`). Results and SDK models use snake_case attributes, for example `result.is_error`, `result.structured_content`, `tool.input_schema` and `annotations.read_only_hint`; `MCPTestClient.list_tools()` still returns the wire key `inputSchema`.
- Under mcp 2.x every pre-built server negotiates protocol `2026-07-28` and advertises `listChanged: true` for tools, prompts and resources and `resources.subscribe: true` (1.x advertised `false` plus an empty `experimental` block). The servers still expose no prompts, resources or resource templates; `tests/test_capability_snapshot.py` pins both the capability object and the empty lists.

### Security

- HTTP gateway on mcp 2.x: per-tool scope checks read the bearer token of the request that carried the tool call. 2.x removed `mcp.server.lowlevel.server.request_ctx`, which `get_request_access_token` used under 1.x; 2.x runs each call in its own request's auth context instead. The regression test (a session opened with one token, a later call sent with another) now runs in both JSON and SSE response modes. The gateway sets `AuthSettings.validate_token_resource=True` as a config guard: `JWTTokenVerifier` checks `aud` and reports the configured audience as the token's resource, so the SDK check refuses every token if that audience and `resource_server_url` ever differ; it is not a second check of the token itself. The `cached_tool` refusal and verified-subject rate-limit tests also run in both response modes. A new test pins the loopback DNS-rebinding guard: a foreign `Host` header gets 421 before dispatch.
- Web scraping: a redirect could reach private and cloud-metadata addresses, because only the first URL was checked and httpx followed redirects. The scraper now follows up to 5 redirects itself, validates every hop (robots.txt included), connects to the IP it validated with the original Host header and TLS SNI, and treats any non-global address as forbidden. This holds for a caller-supplied client built with `follow_redirects=True`, and, as httpx does, the client's Authorization and Cookie headers are dropped once a hop leaves the original origin. Deprecated site-local IPv6 (`fec0::/10`), which Python reports as global, is also refused.

### Changed

- The streamable HTTP app moved from `examples/http_server.py` into `mcp_toolkit/gateway/` and ships in the wheel as the `mcp-toolkit-gateway` command (also `python -m mcp_toolkit.gateway`). `examples/http_server.py` is now a thin launcher.
- MCP SDK internals used by the gateway and `framework.http_auth` are imported only from `mcp_toolkit/gateway/sdk_bridge.py`; `tests/test_gateway/test_sdk_bridge.py` pins that surface and fails if another module imports it directly.
- `evals/quality/runner.py` prints the results markdown to stdout and no longer rewrites `evals/RESULTS.md` on every run. Pass `--write-results [PATH]` (default `evals/RESULTS.md`) to write a file; `--output PATH` still works as an alias. The nightly workflow passes the flag, and the claims ledger now executes the runner (`recovery-quality-evals`).

### Added

- `[console]` extra (`jinja2`) for the upcoming server-rendered console.

## [0.3.0] - 2026-04-26

### Breaking Changes

- `OAuthAuth` is now a **deprecated test-only stub**. Replace with `JWTAuth` (see Migration below).
- `RedisCache` now **raises on connection errors by default** (was silent fallback). Pass `fallback_to_memory=True` to restore old behavior.
- `RateLimiter` `caller_id` falls back to `"default"` with a warning log instead of silently applying global limits.

### Added

**Auth:** `JWTAuth` (HS256/RS256/JWKS, audience+issuer verify, scope-based RBAC), `requires_scope` decorator, audit log sink.

**Telemetry:** Full OTel rewrite, real spans via `BatchSpanProcessor`, OTLP HTTP exporter, env-var config (`OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_SERVICE_NAME`). Fixed hardcoded `0.1ms` cache-hit duration.

**Cost Attribution:** `CostTracker` reads token counts from Anthropic/OpenAI/Gemini/xAI responses; `mcp_toolkit/pricing/2026.json` price table.

**A2A Bridge:** `stream_task()` SSE generator (`submitted → working → completed`); `handle_task(webhook_url=…)` push notifications; agent card `pushNotifications: true` flag.

**Production Backends:** `SMTPEmailClient` (stdlib), `GmailEmailClient` (`[gmail]`), `GoogleCalendarProvider` (`[gcal]`), `PostgresClient` with sqlglot read-only enforcement + pgvector `vector_search()` (`[database]`).

**Evals + Safety:** 10-task quality eval suite (LLM-as-judge, nightly CI), 30-case adversarial corpus, Five Gates test suite (`tests/gates/`).

**Examples:** `a2a_bridge/`, `agentic_rag/`, `claude_desktop_app/`, `multi_agent_research/`, `observability/`.

**ADRs:** 0005 (rate-limit distribution), 0006 (OAuth 2.1), 0007 (MCP↔A2A boundary).

### Changed

- Test count: 412 → 598.
- New extras: `[auth]`, `[gmail]`, `[gcal]`.

### Migration from 0.2.0

```python
# OAuthAuth → JWTAuth
from mcp_toolkit import JWTAuth
auth = JWTAuth(secret="my-32-byte-or-longer-secret-here")

# RedisCache fallback is now opt-in
from mcp_toolkit.framework.caching import RedisCache
cache = RedisCache(fallback_to_memory=True)  # dev only
```

## [0.2.0] - 2026-03-18

### Added
- **Multi-LLM router server** (`multi_llm`): route prompts to Gemini, OpenAI, and xAI/Grok with cost-based routing, circuit breakers, and `get_second_opinion` parallel queries. Now documented in README with full usage example.
- **A2A protocol adapter** (`A2AAdapter`): bridges MCP servers to Google's Agent-to-Agent protocol for multi-vendor agent interoperability. Now documented in README with usage example.
- CI badge and coverage badge in README
- `examples/multi_llm_router.py`: working example for multi-LLM router server

### Fixed
- `auth.add_key(...)` example in README corrected to `auth.register_key(api_key, client_id, scopes)`
- `DataExtractor` no longer uses `"raw" in dir()` sentinel pattern; uses explicit `raw = ""` initialization instead
- `caller_id` in `rate_limited_tool` now checks kwargs for common identifier fields before falling back to `"default"`

### Changed
- Ruff config tightened: removed global `F841` and `F401` ignores; test-specific relaxation narrowed to only `F401` and unused variable rules
- Fixed unused import in `chart_generator.py` (`matplotlib` availability check now uses `importlib.util.find_spec`)
- 412 tests (up from 387)

### Documentation
- README: updated server count from 8 to 9 throughout
- README: added `multi_llm` to pre-built servers table
- README: added Multi-LLM Router Server usage section
- README: added A2A Protocol Support section
- CLAUDE.md: updated test count (233 → 420+) and server count (8 → 9)

## [0.1.0] - 2026-03-05

### Added
- Initial PyPI release
- 8 pre-built MCP servers: `DatabaseServer`, `WebServer`, `FileServer`, `AnalyticsServer`, `EmailServer`, `CalendarServer`, `CrmGhlServer`, `GeminiEmbeddingServer`
- `@mcp.tool()` decorator for simple tool registration
- `@mcp.cached_tool()` decorator with configurable TTL
- `@mcp.rate_limited_tool()` decorator with per-caller limits
- `EnhancedMCP` base class extending FastMCP with `run()` entrypoint
- `MCPTestClient` for unit testing MCP servers
- Full async support via `asyncio`
- Pydantic v2 input/output validation
- 233 tests with 100% core coverage

### Servers
- **DatabaseServer**: query any SQL database (PostgreSQL, MySQL, SQLite)
- **WebServer**: HTTP fetch, scraping, and link extraction
- **FileServer**: read/write/search local files safely
- **AnalyticsServer**: data aggregation and statistics tools
- **EmailServer**: SMTP send + IMAP read tools
- **CalendarServer**: iCal read/write tools
- **CrmGhlServer**: GoHighLevel CRM integration tools
- **GeminiEmbeddingServer**: Gemini-powered embedding and vector search tools
