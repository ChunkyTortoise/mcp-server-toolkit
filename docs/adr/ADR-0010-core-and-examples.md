# ADR-0010: Keep servers that start on mock data out of the package

Status: Proposed
Date: 2026-12-23

## Problem

The package shipped nine servers. Four of them (`email`, `calendar`, `crm_ghl` and
`gemini_embedding`) start on mock data, because each needs an outside account. They sat
beside the token and SQL checks as if they were equally finished, and a PyPI release
would have made their names part of the public API.

## Options

1. **Leave them, and explain in the docs.** Nothing breaks. The reader still has to work
   out which servers are real.
2. **Publish them as a second package.** Clear separation, with a second release to
   maintain and nobody asking for it.
3. **Move them to `examples/servers/`.** They stay runnable and tested from a checkout,
   and the installed package holds only servers that work without a mock.

## Decision

Option 3. The package keeps `database_query`, `web_scraping`, `file_processing`,
`analytics` and `multi_llm`. The four examples keep their tests, and still refuse to start
on a mock unless `MCP_TOOLKIT_DEMO=1` is set.

Their console scripts are gone, and so are the `gmail` and `gcal` extras. Dropping those
two took the Google client libraries out of `uv.lock`.

## What this costs

- It breaks imports of `mcp_toolkit.servers.email` and the other three. The only release on
  PyPI is the 0.1.0 preview, so the change comes before the first real release.
- The examples count toward the test total, but not toward the coverage figure, which
  measures `mcp_toolkit` only. Coverage rose from 90% to 92% because of the move, not
  because of new tests.
