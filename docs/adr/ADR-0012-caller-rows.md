# ADR-0012: Tell Postgres who the caller is, for row-level security

Status: Proposed
Date: 2026-12-28

## Problem

The database server checks who may call `run_sql`, then runs every query as one shared
database role. A caller with `db:read` could read every row that role can read, and an
operator had no way to write a rule per caller, because Postgres never learned who called.

## Options

1. **One database role per caller.** The strongest separation. It needs a role, grants and
   a pool for each user, which does not fit callers from an identity provider.
2. **Add a condition to the caller's SQL.** No database setup. The server would have to
   rewrite any query correctly, and one missed case shows another caller's rows.
3. **Set the caller in the transaction and let a policy decide.** Postgres applies the
   policy to every read of the table. The operator has to write that policy.

## Decision

Option 3. Over HTTP, `PostgresClient(identify_caller=True)` runs `SET LOCAL mcp.caller`
with the verified `sub` before each query, in the same read-only transaction.
[`row_level_security.sql`](../../examples/row_level_security.sql) is a policy that reads it.

- `SET LOCAL` ends with the transaction, so a pooled connection does not keep the value.
- A call with no verified user sets the empty value, which also hides a value left on the
  session. The example policy shows such a call no rows.
- A token with no `sub` counts as no user. Its client id is not used, because a client may
  be called like a user.
- The value is written as a quoted string, not passed to `set_config()` as a parameter.
  That way an operator can revoke `set_config()` from `PUBLIC`.
- It is off by default in `PostgresClient` and on in `mcp-toolkit-db` over HTTP. Off means
  a policy shows no rows, so forgetting it hides data instead of showing it.

## What this does not do

- Without a policy, nothing changes: every caller sees every row the role can read.
- Postgres lets any role change a setting like `mcp.caller`. The SQL check refuses the ways
  to do it, but its function list cannot be complete. Revoking `set_config()` from `PUBLIC` adds a layer
  in the database. It is optional because asyncpg calls that function to look up types it
  does not know, so columns with an enum, a composite or some arrays then need a cast.
- `fetch` and `vector_search` do not set the caller, so a policy shows them no rows.
- The `sub` appears in the server statistics (`pg_stat_activity`), which Postgres shows to
  every session of the same role, like the rest of their SQL. The SQL check refuses the views
  and functions that show it. In the database, `ALTER ROLE mcp_reader SET track_activities = off`,
  run by a superuser, hides it. Revoking `SELECT` on the view does not: `PUBLIC` holds that
  grant, and two functions return the same text. The setting does not cover the
  `pg_stat_statements` extension, whose view and function need a revoke from `PUBLIC`.
- A pooled connection keeps the text of earlier queries in `pg_prepared_statements`, literals
  included, without the `sub`. The SQL check refuses that view. A pool made with
  `statement_cache_size=0` keeps no such text.

## Checks

[`test_database_http.py`](../../tests/test_database_http.py) sends two tokens to one server on
Postgres 16: own rows only, one pooled connection, concurrent calls, and SQL that tries to
change the setting. [`test_postgres_client.py`](../../tests/test_database_query/test_postgres_client.py)
covers a missing identity, a stale session value, views over the table, the `set_config()`
revoke, with and without it, `track_activities`, on and off, and
earlier queries on a pooled connection.
