# Deployment

HTTP bind and credential rules for `mcp-toolkit-gateway` (`mcp_toolkit/gateway/app.py`). Later deployment
notes extend this file. The behavior below is the one exercised by
`tests/test_gateway/test_http_config_security.py` and recorded in
[ADR-0008](adr/ADR-0008-transport-auth.md).

## Try the gateway locally

For a server reachable over HTTP, `mcp-toolkit-gateway` serves the MCP streamable HTTP transport and verifies the bearer token at the transport, so tokens stay out of tool arguments ([ADR-0008](adr/ADR-0008-transport-auth.md); bind and credential rules are [below](#http-bind)). Local demo with an HS256 secret:

```bash
export MCP_JWT_SECRET=local-demo-secret-change-me-32-bytes-min
uv run mcp-toolkit-gateway & sleep 3                            # listens on 127.0.0.1:8000/mcp
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8000/mcp   # 401: no bearer
uv run mcp-toolkit-gateway --print-demo-token orders:read       # five-minute token for an MCP client
```

With that token in an `Authorization: Bearer` header, an MCP `initialize` request returns 200 (checked locally on 2026-11-17).

CI installs the built wheel, boots the gateway, asserts the 401, then runs [`examples/gateway_client.py`](../examples/gateway_client.py), an MCP SDK streamable-HTTP client, against it and diffs its output with the committed [`gateway-transcript.txt`](assets/gateway-transcript.txt) on every run ([`ci.yml`](../.github/workflows/ci.yml)). The transcript is the 200 path: a session is issued, both tools are listed, `get_order` returns `order 42: shipped`, and `cancel_order` is refused with `Forbidden: scope orders:write required` because the token carries only `orders:read`. Production use takes `MCP_JWKS_URI`, `MCP_ISSUER` and `MCP_RESOURCE_URL` from your identity provider; the demo secret path is for local testing only.

## HTTP bind

`MCP_HOST` defaults to `127.0.0.1`. `MCP_PORT` defaults to `8000`.
`MCP_RESOURCE_URL` is the token audience. On a loopback bind it defaults to
the local `/mcp` URL. Deploy mode, any non-loopback bind, does not use that
default.

A non-loopback bind does not start unless `MCP_BIND_PUBLIC=1`. Deploy mode
also requires `MCP_ISSUER`, `MCP_RESOURCE_URL`, and an exact `MCP_ALLOWED_HOSTS`
list. Wildcard host entries are rejected. `MCP_ALLOWED_ORIGINS` is the Origin
allow list. An empty list rejects every request that sends Origin and accepts
a request that omits Origin. Both lists are passed to the SDK
`transport_security` settings.

Deploy mode has no network-trust or mTLS mode. A gateway that will not forward
the user access token cannot be the client of this process. Only the
Authorization bearer is identity. `X-Forwarded-User` and
`X-Forwarded-Access-Token` are not.

## Database server limits

`mcp-toolkit-db` over streamable HTTP reads these. Each must be a positive integer.

| Variable | Default | Limits |
|---|---|---|
| `MCP_DB_MAX_CALLS_PER_MINUTE` | 60 | `run_sql` calls per verified caller, counted in each process |
| `MCP_DB_STATEMENT_TIMEOUT_MS` | 5000 | time for one query, from the wait for a connection to the last row |
| `MCP_DB_MAX_ROWS` | 100 | rows returned |
| `MCP_DB_MAX_RESULT_BYTES` | 1000000 | bytes read before the server stops; the row that crosses the limit is kept |
| `MCP_DB_MAX_OUTPUT_CHARS` | 20000 | characters in the reply, notices included |

If you build the server with an `llm`, `query_database` and `explain_query` get the same call limit, each counted on its own. The call limit applies to HTTP only. The others also apply to stdio.

A query that is running at its time limit is cancelled in Postgres. The server then ends the transaction and resets the connection, with up to one second for each. A connection that does not answer in that time is closed, and the pool opens another when it needs one. Only then the caller gets the error, which contains `Query cancelled: statement timeout`.

A query may have to wait for its turn. Over HTTP, a verified caller who already runs as many queries as allowed waits until one of them ends. Then the query needs a free place in the connection pool. The two are one wait of at most two seconds (`acquire_timeout_ms`), or until the query's time limit if that comes first. A query whose turn does not come in that time fails with an error that contains `Query not run`. Opening a connection is not part of this wait: a slow connect uses the rest of the query's time limit.

The limit on queries per caller is never more than the pool size minus one, but at least one. So one caller's queries cannot take every connection of a pool of two or more. The command uses the defaults of `PostgresClient` for the size of the pool (`max_pool_size`), the wait (`acquire_timeout_ms`) and the queries per caller (`max_queries_per_caller`). In your own server you can set them.

`list_tables` does not count as a query here. Each statement it sends has the limit of `MCP_DB_STATEMENT_TIMEOUT_MS`, and its wait for a connection has no limit.

## Database role check

`mcp-toolkit-db` checks the role it connected as when it opens its connection pool. Over HTTP it does not start, prints one line and exits with status 1, when that role:

- is a superuser or has `BYPASSRLS`, or can `SET ROLE` to a role that is or has. `NOINHERIT` does not prevent that. A membership granted `WITH SET FALSE` (Postgres 16 or newer) is accepted, unless it comes with `ADMIN`, because an admin of a role can grant itself the rest. The check follows such grants from role to role.
- is a member of `pg_execute_server_program`, `pg_read_server_files` or `pg_write_server_files`. They reach the server's programs and files, past every grant and policy.
- could not be checked, because a query failed or gave an unexpected answer.

It starts, but logs a warning, when `default_transaction_read_only` is off, when the role (or one it can `SET ROLE` to) can write to a table outside the system schemas or owns a table whose policies it skips for want of `FORCE ROW LEVEL SECURITY`, or when the role is a member of a wide predefined role such as `pg_read_all_data`, `pg_write_all_data`, `pg_read_all_stats` or `pg_monitor`. The table warnings name one table, not all of them.

Over stdio every finding is a warning on stderr, and the server starts. In your own server, `PostgresClient(dsn=...)` also only warns. Pass `role_check="refuse"` for the HTTP behavior, or `"off"` for no check. A pool you pass in yourself is checked only if you set `role_check`, and only when `open()` runs, which `create_server` does at startup.

The check runs once, on one connection. It does not see an attribute, a grant or a table owner that changes while the server runs, so restart the server after changing the role. It does not look at views, `SECURITY DEFINER` functions, `CREATEROLE`, `REPLICATION`, other extensions' functions, or whether a table has a policy at all.

## Each caller's own rows

All callers of `mcp-toolkit-db` share the database role in `DATABASE_URL`, so by default every caller with `db:read` can read every row that role can. To limit a table to each caller's own rows, add a row-level-security policy. [`examples/row_level_security.sql`](../examples/row_level_security.sql) is a complete one, and CI runs it.

Over HTTP, each query runs in a read-only transaction that first sets `mcp.caller` to the `sub` claim of the verified token. The setting ends with the transaction, so a pooled connection does not carry it to the next caller. In your own server, pass `PostgresClient(identify_caller=True)`.

- A call with no verified user sees no rows in such a table: stdio, or a token with no `sub`. The client id of such a token is not used.
- The value holds no issuer. One server accepts tokens from one `MCP_ISSUER`. If you write your own verifier for several issuers, two of them may both have a user called `42`.
- Do not connect as a superuser, or as a role with `BYPASSRLS`. Postgres skips every policy for them, and over HTTP the server [does not start](#database-role-check) as one.
- A view can skip the policy. By default Postgres checks a view's tables as the view's owner, so a view made by a superuser or a `BYPASSRLS` role shows every caller all rows. Create views over such a table `WITH (security_invoker = true)` (Postgres 15 or newer). A materialized view, or a `SECURITY DEFINER` function, made by such a role shows all rows too and has no such option: do not let the server's role use one over the table. Postgres lets every role run a new function until you revoke that from `PUBLIC`. An integration test shows all four cases.
- Postgres lets any role change `mcp.caller`. The SQL check refuses `set_config()` and `SET`. That check is one layer, so the example also shows how to revoke `set_config()` from `PUBLIC` in the database, and what that costs.
- Postgres shows a role the SQL text of all its own sessions, and here that includes other callers' queries and their `sub`. The SQL check refuses the views and functions that show it. As a second layer, the example sets `track_activities = off` on the server's role. Only a superuser can run that line, and the role cannot undo it. The cost: monitoring no longer shows what that role is running. Restart the server afterwards, because open sessions keep the old value. Revoking `SELECT` on `pg_stat_activity` does not hide the text. The `pg_stat_statements` extension ignores the setting: if you use it, revoke its view and its function from `PUBLIC`. Pooled connections also keep the text of earlier queries in `pg_prepared_statements`. The SQL check refuses that view too, and `track_activities` does not affect it: in your own server, pass a pool made with `statement_cache_size=0`, which keeps none.
- `list_tables` still shows the names and columns of every table the role can read. It shows a primary or foreign key only when the role can see every table and column in it, so a key with a hidden part is missing from the list. The list can be up to 60 seconds old (`schema_cache_seconds` in Python).

## Credentials

The SDK verifies the inbound bearer and retains it in request/session context.
The tool input schemas omit credentials; trusted tool code can read the SDK
context. This is not a claim of memory erasure. The example has no application
token store and makes no downstream HTTP call. It is not an OAuth proxy.
Backend credentials, such as `DATABASE_URL`, belong in the process environment
of an integrating server, separate from the inbound bearer.

Every loopback spelling receives explicit SDK Host/Origin protection. Public
settings are field-frozen and revalidated before use. Published issuer/resource
URLs cannot contain userinfo or fragments, and configuration errors do not echo
invalid URL or port values. TLS termination remains a deployment responsibility.
