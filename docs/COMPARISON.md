# Do you need this, or is the plain SDK enough?

If your server is local, one trusted person uses it, and it connects with a Postgres role that has only `SELECT` grants, the plain MCP SDK is enough for most of what follows. Those grants, not this library, stop its writes to your tables, except through a `SECURITY DEFINER` function that it can run.

The table sends the same SQL to three setups on one Postgres database. No model is called. An integration test runs it in CI and fails if this page differs from the result.

| Case | Plain SDK, superuser role | Plain SDK, read-only role | Toolkit, read-only role |
|---|---|---|---|
| Read a table | answered | answered | answered |
| `DELETE` | **ran, 3 rows deleted** | refused | refused |
| `DELETE` hidden in a `WITH` | **ran, 3 rows deleted** | refused | refused |
| `DELETE` in a `DO` block that first turns read-only off | **ran, 3 rows deleted** | refused | refused |
| Write to a table where the read-only role was given `INSERT` by mistake | **ran, row written** | refused | refused |
| The same write in a `DO` block that first turns read-only off | **ran, row written** | **ran, row written** | refused |
| Read a table with no grant | answered | refused | refused |
| Query that runs too long | **still running when the script gave up** | stopped by the role's timeout | **stopped later, by the toolkit's own timeout** |
| Rows of a caller named alice, with a row policy | **all rows returned** | only alice's row returned | only alice's row returned |
| The same, after the SQL itself changes the caller to bob | **bob's row returned** | **bob's row returned** | refused |
| Result with very many rows | **every row returned** | **every row returned** | cut at the row limit, and says so |
| Misspelled column | **does not say what is wrong** | **does not say what is wrong** | says that a column does not exist, and where |
| Harmless `SHOW statement_timeout` | answered | answered | refused |

Bold marks the outcome you would not want. The plain server is `plain_server()` in [`compare_with_plain_sdk.py`](../examples/compare_with_plain_sdk.py): one tool that passes the SQL to the database.

## What the table says

- **The grants matter most.** The read-only role here has `SELECT` on most tables and `default_transaction_read_only = on`. That setting is only a default, and SQL can turn it off. The `DELETE` still fails then, because the role has no grant for it. The `INSERT` goes through, because someone granted it. With or without this library, use a role with only `SELECT` grants, and revoke `EXECUTE` from `PUBLIC` on functions it must not call: Postgres grants a new function to `PUBLIC`, so every role can run it.
- **The toolkit adds four things here.** It refuses the `DO` block, so the mistaken grant was not used. It cuts a large result and says so. It says what kind of mistake made a query fail and at which line and character, but not the name. It also refuses SQL that changes `mcp.caller`, the setting a row policy reads. You need that only if callers share a role and a policy tells them apart. With one role per caller, a plain server does not have that problem.
- **The toolkit is worse in two cases.** It refuses some harmless statements, such as `SHOW`. It also sets its own `statement_timeout`, which replaces a stricter one on the role. Lower `MCP_DB_STATEMENT_TIMEOUT_MS` to match your role.
- **The plain SDK hides the text of an unexpected error.** That is why it does not explain the misspelled column. In a plain server you can choose to return the database's own message, which names the column.

## What the table does not test

- HTTP. There the toolkit also checks tokens and scopes, limits calls per caller, and refuses to start with a role that skips row policies. The plain SDK accepts a token verifier that you write. The other parts you would add yourself.
- Speed, or how well a model uses either server.
- A plain server with its own row limit or SQL check. Both can be added to one. The table shows the plain server without them.

## Run it

Use a throwaway database: the setup file creates a role and tables. `DATABASE_URL` connects as `mcp_reader`, `ADMIN_DATABASE_URL` as a superuser.

```bash
psql "$ADMIN_DATABASE_URL" -f tests/test_database_query/integration_setup.sql
uv run python examples/compare_with_plain_sdk.py
```
