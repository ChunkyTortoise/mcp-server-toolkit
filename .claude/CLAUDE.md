# MCP Server Toolkit

## Rules
- Every public number goes through `docs/claims.yaml` and `scripts/check_claims.py`; never invent or round one.
- Keep "Decisions, failures, limits" in the README honest: label mock, synthetic and unverified results as such.
- Gates stay green: pytest with the coverage floor, the pinned ruff rule set, pyright, `evals/run_evals.py`.
- CHANGELOG for user-visible changes; an ADR for trade-off decisions; PR-sized scope.
- Do not publish or deploy anything without owner approval.

## Stack
Python | MCP protocol (mcp 2.x, >=2.3,<3) | pydantic | httpx | hatchling (build) | PyPI

## Architecture
5 pre-built MCP servers in the package: db, web, file, analytics, multi-llm. 4 example servers on mock data in `examples/servers/`: email, calendar, crm-ghl, gemini-embedding. Build with `hatch build`; publish runs from a version tag via `.github/workflows/publish.yml` (PyPI Trusted Publishing, OIDC). `examples/` dir shows usage per server.
- `mcp_toolkit/`: main package with 5 server modules
- `mcp_toolkit/framework/a2a_adapter.py`: A2A protocol bridge
- `examples/`: usage examples per server
- `tests/`: test suite (run `pytest --collect-only -q` for the current count)
- `pyproject.toml`: hatchling build config

## Deploy
Install from source: `pip install -e ".[all]" --group dev` (or `uv sync --frozen`). Repo version 0.4.0 (tag v0.4.0 pushed); PyPI
still serves the stale 0.1.0 preview — publishing 0.4.0 is an owner gate. Release checklist and
post-publish docs flip: docs/RELEASING.md. After publish: GitHub release object + MCP registry /
awesome-mcp listing. Submit to awesome-mcp-servers after updates.

## Test
```pytest tests/```
Also: `python evals/run_evals.py`; claims gate `python scripts/check_claims.py --check`.
Test count: run `pytest --collect-only -q` (README Results table holds the dated figure; update
both together when it changes).

## Key Env
None for publishing: PyPI trusted publishing (OIDC) via publish.yml, gated by the `release` environment; no token secret.
