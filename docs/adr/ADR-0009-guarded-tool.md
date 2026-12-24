# ADR-0009: One decorator for identity, scope and rate limit

Status: Proposed
Date: 2026-12-23

## Problem

A tool could check a token or limit its callers, not both. `auth_tool` and
`rate_limited_tool` each register the function with the MCP SDK, which keeps only the
first registration of a name. Stacking them would have dropped a guard, so it raises.
That was safe, and it left the common case without an answer.

## Options

1. **Make the decorators stackable.** The writer then picks the order, and some orders
   are wrong. A limit counted before the token check lets anonymous calls use up a real
   caller's allowance.
2. **A list of middleware.** More flexible, with the same ordering mistake available.
3. **One decorator with a fixed order.** Less flexible, and the order cannot be written
   wrongly.

## Decision

Option 3. [`guarded_tool`](../../mcp_toolkit/framework/base_server.py) checks identity,
then scope, then the rate limit, then runs the tool.

- An identity verified by the HTTP transport always wins. A token in the tool arguments
  passes through the model, so it must never replace one that did not.
- Without `auth`, a call that has no HTTP identity is refused. Forgetting `auth` closes
  the tool instead of opening it.
- `auth.check_scope` decides the scope for a token argument, so a subclass with a stricter
  rule is obeyed, as in `auth_tool`. For an HTTP identity the scopes of the verified token
  decide, and `auth` is not used. A stricter rule there belongs in the token verifier.
- The allowance is keyed by server, tool, a hash of the issuer and a hash of the subject.
  Two issuers may both have a user called `42`.
- A function with `Resolve(...)` parameters is refused at registration. The SDK fills them
  before it calls the tool, so before any of these checks.
- Caching is not part of it. A cached answer would skip the check that decides who may
  see it, which is also why `cached_tool` refuses authenticated calls.

`rate_limited_tool`, `cached_tool` and `traced_tool` still run resolvers first, because
they do not decide who may call. `auth_tool` refuses them too.

## What this does not do

- The allowance is per process unless the server is built with a Redis-backed limiter,
  so four workers allow four times the limit.
- A signed token that names no subject or client is accepted by `JWTAuth` today. All such
  tokens from one issuer share one allowance.
- The scope covers the tool, not the row. Which orders a caller may refund is still a
  decision for the tool body.

## Checks

[`test_guarded_tool.py`](../../tests/test_framework/test_guarded_tool.py) covers the order,
separate callers and one span per call.
[`test_transport_auth.py`](../../tests/test_gateway/test_transport_auth.py) covers the HTTP
identity over real HTTP dispatch.
