# Examples and usage reference

Runnable examples live in this directory. Run every command below from the repository root after the [source install](../README.md#try-it). The sections below were moved here from the top-level README unchanged apart from link paths; [Decisions, failures and limits](../docs/LIMITS.md) covers what each demo does and does not show.

## Install only the extras you need

```bash
pip install -e "."                 # core framework
pip install -e ".[database]"       # + PostgreSQL/pgvector (sqlglot, sqlalchemy, asyncpg)
pip install -e ".[web]"            # + web scraping (beautifulsoup4, lxml)
pip install -e ".[files]"          # + file processing (pypdf, openpyxl)
pip install -e ".[redis]"          # + Redis-backed caching
pip install -e ".[auth]"           # + JWT/OAuth 2.1 (PyJWT[cryptography])
pip install -e ".[telemetry]"      # + OpenTelemetry + OTLP exporter
pip install -e ".[all]"            # database, web, files, redis, auth, telemetry
pip install -e ".[all]" --group dev  # contributors: [all] + test, lint and type tools (needs pip 25.1+)
```

## Example index

Working implementations in this directory:

- [`basic_server.py`](basic_server.py): minimal server with 2 tools
- [`cached_tools.py`](cached_tools.py): caching with `@mcp.cached_tool()`
- [`database_query_usage.py`](database_query_usage.py): pre-built SQL database server
- [`crm_ghl_usage.py`](crm_ghl_usage.py): GoHighLevel CRM contact and pipeline management
- [`gemini_embedding_usage.py`](gemini_embedding_usage.py): embedding, vector indexing, semantic search
- [`a2a_bridge/`](a2a_bridge/): A2A bridge, Starlette server + client, SSE streaming, webhooks
- [`agentic_rag/`](agentic_rag/): Streamlit RAG app; the default seeded mode uses fixed demo vectors and a template answer, with optional pgvector retrieval and model synthesis when configured
- [`claude_desktop_app/`](claude_desktop_app/): one-command Claude Desktop setup wiring 3 servers
- [`multi_agent_research/`](multi_agent_research/): orchestrator, parallel web search + multi-LLM synthesis + A2A output
- [`observability/`](observability/): Jaeger docker-compose + OTel span demo

## Seeded RAG walkthrough

This optional example uses deterministic demo vectors, fixed ranked sources and a template answer. The Python UI is a standalone pipeline example, not MCP tool dispatch. The HTML preview is an illustration; it does not run Python, retrieve documents or call a model.

| Open | What to expect |
|---|---|
| [Walkthrough GIF](../assets/agentic-rag-demo.gif) | Earlier fixture demonstration, optional motion |
| [HTML source, download then open](../assets/agentic-rag-demo-preview.html) | GitHub displays source; use Download raw file, then open the saved HTML in your browser |
| `streamlit run examples/agentic_rag/app.py` | Optional Streamlit 1.64+ required for tracked expanders; seeded mode needs no keys |

For a rendered preview from a local checkout, no package installation is needed:

```bash
python -m http.server 8613 --bind 127.0.0.1 --directory assets
```

Open http://127.0.0.1:8613/agentic-rag-demo-preview.html. The downloaded HTML also works offline with `file://`. Both illustrations use the five sources in `examples/agentic_rag/fixtures.json`; regenerate the embedded HTML data with `python examples/agentic_rag/build_preview.py` after editing them. Source summaries are complete, cited, and independent of the question.

Configured synthesis and retrieval require separate dependencies and services. Retrieval still uses deterministic demo vectors, so it is not a verified semantic-search integration. Provider failures are shown explicitly instead of silently becoming fixture success.

## Local demos (no hosted dependency)

| What | How | What you see |
|---|---|---|
| OTel + Jaeger traces | `cd examples/observability && docker compose up -d && OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318 python seed_traces.py` | Spans carrying `llm.cost_usd`, `workflow.cache_hit`, `llm.input_tokens` and `llm.output_tokens` ([`seed_traces.py`](observability/seed_traces.py)). [Screenshot preview](../assets/jaeger-trace-demo.png) from real `TelemetryProvider` spans. Render blueprint committed but not yet deployed ([`render.yaml`](observability/render.yaml)). |
| Agentic RAG app | [`examples/agentic_rag/app.py`](agentic_rag/app.py) | Standalone seeded pipeline; optional configured services, not MCP tool calls |
| Worked case study | [`docs/CASE_STUDY.md`](../docs/CASE_STUDY.md) | Synthetic trace walkthrough with explicit limits; no production latency or hit-rate measurement |

**Observability preview (secondary; no deploy required):** open [`assets/jaeger-trace-preview.html`](../assets/jaeger-trace-preview.html) for a static Jaeger-style cost/cache span view. The actual cache receipt in the top-level README is the first-screen evidence; this HTML preview is a secondary local artifact, not a hosted dashboard.

## Pre-built servers

These are in the installed package.

| Server | Description | Install extra |
|--------|-------------|---------------|
| `database_query` | Natural language to SQL with sqlglot validation and schema introspection | `[database]` |
| `web_scraping` | Agent-driven web scraping with structured data extraction | `[web]` |
| `file_processing` | PDF/CSV/Excel/TXT parsing with RAG-optimized chunking | `[files]` |
| `analytics` | Metrics recording, aggregation, anomaly detection (z-score), chart generation | core |
| `multi_llm` | Multi-provider LLM router: Gemini/OpenAI/xAI with cost routing, circuit breakers, parallel second opinions | core |

### Example servers on mock data

These four are not in the installed package. Each starts on a mock client. From the repository root, `MCP_TOOLKIT_DEMO=1 uv run python -m examples.servers.email.server` runs one over stdio.

| Server | Description | Real client |
|--------|-------------|-------------|
| `email` | Email composition with template engine | SMTP, or Gmail with the packages below |
| `calendar` | Availability checking and scheduling | Google Calendar with the packages below |
| `crm_ghl` | GoHighLevel CRM: contacts, pipeline summaries, opportunities with field mapping | none; implement the `GHLClient` protocol |
| `gemini_embedding` | Text embedding, semantic search, vector indexing, cosine similarity | set `GEMINI_API_KEY` |

```bash
uv pip install google-api-python-client google-auth-httplib2 google-auth-oauthlib   # Gmail and Google Calendar
```

<details>
<summary><strong>database_query</strong>: Natural language to SQL with sqlglot validation and schema introspection</summary>

```python
import os

from mcp_toolkit.servers.database_query import DatabaseServerSettings, create_server
from mcp_toolkit.servers.database_query.postgres_client import PostgresClient

# Read-only role DSN; the server lifespan opens and closes the pool.
client = PostgresClient(dsn=os.environ["DATABASE_URL"], read_only=True)
server = create_server(DatabaseServerSettings(max_rows=100), client, llm=my_llm_provider)

# Tools available to agents:
# - run_sql("SELECT id, name FROM items")   (always)
# - list_tables()                            (always)
# - query_database("How many users signed up last week?")  (only with llm=)
# - explain_query("Show me top customers by revenue")      (only with llm=)
```

</details>

<details>
<summary><strong>analytics</strong>: Metrics recording, aggregation, anomaly detection, chart generation</summary>

```python
from mcp_toolkit.servers.analytics.server import mcp, configure, MetricsStore

store = MetricsStore()
store.record("response_time", 145.2, timestamp="2024-01-15T10:00:00Z")
configure(store=store)

# Tools available:
# - query_metrics(metric="response_time", aggregation="avg")
# - detect_anomalies(metric="error_rate", z_threshold=2.0)
# - generate_chart(metric="response_time", chart_type="line")
```

</details>

<details>
<summary><strong>web_scraping</strong>: Agent-driven web scraping with structured data extraction</summary>

```python
from mcp_toolkit.servers.web_scraping.server import mcp

# Tools available:
# - scrape_url(url="https://example.com", css_selector=".price")
# - extract_data(url="...", description="product prices", schema={"name": "str", "price": "float"})
```

</details>

<details>
<summary><strong>crm_ghl</strong>: GoHighLevel CRM contact management, pipeline tracking, and opportunity creation</summary>

Contact management, pipeline tracking, and opportunity creation for GoHighLevel CRM. Includes a `GHLFieldMapper` for resolving natural language field names to GHL custom field IDs. Falls back to a `MockGHLClient` when no real client is configured, so agents can demo the tools without API credentials.

```python
from examples.servers.crm_ghl.server import mcp, configure

# Use the mock client for demos (default), or provide your own GHL API client
# configure(client=my_ghl_client)

# Tools available to agents:
# - search_contacts("John", limit=10)
# - create_contact(first_name="John", last_name="Doe", email="john@example.com")
# - get_pipeline_summary(pipeline_id="")
# - create_opportunity(contact_id="c1", name="Website Redesign", value=5000)
```

</details>

<details>
<summary><strong>gemini_embedding</strong>: Semantic search and vector indexing powered by Gemini Embedding 2</summary>

Semantic search and vector indexing powered by Gemini Embedding 2. Embeds text, indexes documents into an in-memory vector store, and performs cosine-similarity search. Uses a deterministic `MockEmbeddingClient` by default so agents can test without a Gemini API key.

```python
from examples.servers.gemini_embedding.server import mcp, configure

# Set GEMINI_API_KEY env var for real embeddings, or use the mock client (default)
# Tools available:
# - embed_text("hello world", task_type="SEMANTIC_SIMILARITY")
# - index_text(text="document content", item_id="doc1", metadata='{"source": "readme"}')
# - search(query="async patterns", top_k=5)
# - similarity(text_a="Python", text_b="JavaScript")
# - list_indexed()
# - clear_index()
```

</details>

<details>
<summary><strong>multi_llm</strong>: Multi-provider LLM router with cost routing, circuit breakers, and parallel second opinions</summary>

Route prompts across Gemini, OpenAI, and xAI/Grok based on cost or quality. Includes per-provider circuit breakers, parallel second-opinion queries, and automatic fallback.

```python
from mcp_toolkit.servers.multi_llm.server import mcp, configure
from mcp_toolkit.servers.multi_llm.providers import GeminiProvider, OpenAICompatibleProvider
from mcp_toolkit.servers.multi_llm.models import ProviderName

configure(providers={
    ProviderName.GEMINI: GeminiProvider(api_key="...", default_model="gemini-2.5-pro"),
    ProviderName.OPENAI: OpenAICompatibleProvider(
        api_key="...", base_url="https://api.openai.com/v1",
        provider=ProviderName.OPENAI, default_model="gpt-5.5",
    ),
})

# Tools available to agents:
# - query_model(provider="gemini", model="gemini-2.5-pro", prompt="...")
# - query_cheap(prompt="...")          # routes to cheapest available model
# - query_best(prompt="...")           # routes to highest-quality available model
# - get_second_opinion(prompt="...")   # queries all providers in parallel
# - list_providers()                   # shows status and circuit breaker state
```

Set `GEMINI_API_KEY`, `OPENAI_API_KEY`, and/or `XAI_API_KEY` to enable each provider. Providers without a key are skipped; `query_cheap` and `query_best` fall through to the next available option automatically.

</details>

<details>
<summary><strong>email</strong>: Email composition with template engine</summary>

```python
from examples.servers.email.server import mcp

# Tools available to agents for email composition and templating
```

</details>

<details>
<summary><strong>calendar</strong>: Availability checking and scheduling</summary>

```python
from examples.servers.calendar.server import mcp

# Tools available to agents for availability checking and scheduling
```

</details>

<details>
<summary><strong>file_processing</strong>: PDF/CSV/Excel/TXT parsing with RAG-optimized chunking</summary>

```python
from mcp_toolkit.servers.file_processing.server import mcp

# Tools available:
# - process_file(file_content_base64="...", filename="report.pdf")
# - chunk_text(text="...", chunk_size=512)
# - detect_file_type(filename="report.pdf")
```

</details>

## Framework features

### Caching

Built-in L1 (in-memory) cache with optional Redis backend:

```python
from mcp_toolkit.framework.caching import CacheLayer, RedisCache

cache = CacheLayer(backend=RedisCache(redis_url="redis://localhost:6379"))
```

Redis fallback is opt-in, not silent: `fallback_to_memory=False` is the default and a typed `_REDIS_TRANSIENT` exception signals a recoverable failure.

### Rate limiting

Per-caller rate limiting with configurable windows:

```python
@mcp.rate_limited_tool(max_calls=100, window_seconds=60)
async def my_tool(query: str) -> str:
    ...
```

### Authentication

API key authentication with SHA-256 hashed key storage:

```python
from mcp_toolkit.framework.auth import APIKeyAuth

auth = APIKeyAuth()
auth.register_key("my-api-key", client_id="my-client", scopes=["read", "write"])
result = await auth.authenticate("my-api-key")
# AuthResult(authenticated=True, client_id="my-client", scopes=["read", "write"])
```

`JWTAuth` supports HS256 (symmetric) and RS256 via a JWKS endpoint. Add `requires_scope(auth, "db:read")` to any tool for scope-based RBAC. See [ADR-0006](../docs/adr/ADR-0006-oauth-2.1-resource-server.md).

### Telemetry

> Note: in the current code, spans are recorded automatically only by `cached_tool`, `rate_limited_tool` and `auth_tool`, the cache attribute is named `cache_hit`, and `cost_usd` appears only when you add it. See [Decisions, failures, limits](../docs/LIMITS.md).

Tools wrapped with `cached_tool`, `rate_limited_tool` or `auth_tool` record a span automatically. Other tools are instrumented only when you call `telemetry.span()` yourself. Set up the provider:

```python
from mcp_toolkit.framework.telemetry import TelemetryProvider

telemetry = TelemetryProvider("my-server")
telemetry.initialize()                 # in-memory only (good for tests)

import os
os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://localhost:4318"
telemetry.initialize(use_otel=True)    # real OTel spans via OTLP (Jaeger, Grafana Cloud)
```

See [`examples/observability/`](observability/) for a Docker Compose Jaeger setup.

### Testing

Test client for unit testing your MCP servers:

```python
from mcp_toolkit import MCPTestClient

client = MCPTestClient(mcp)
result = await client.call_tool("greet", {"name": "World"})
assert result == "Hello, World!"
```

### Cost attribution

Track per-call USD cost across LLM providers using the dated, versioned pricing table in `mcp_toolkit/pricing/2026.json`:

```python
from mcp_toolkit import CostTracker

tracker = CostTracker()
cost = tracker.record_from_anthropic_usage(message.usage, model="claude-sonnet-4-6", tool_name="query_db")
cost = tracker.record_from_response_dict(response, provider="google", model="gemini-2.5-pro")

print(tracker.summary())
# {'total_cost_usd': 0.00042, 'total_calls': 3, 'by_model': {'openai/gpt-5.5': 0.00018, ...}}
```

To see cost on a trace, set it as an attribute on the span yourself; `CostTracker` does not write it to spans automatically.

### Quality evals

10-task deterministic eval suite covering routing logic, auth correctness, cost accuracy, and cache semantics. Runs in CI without API keys:

```bash
python evals/quality/runner.py           # deterministic (no API key)
python evals/quality/runner.py --judge   # + LLM-as-judge scoring (needs ANTHROPIC_API_KEY)
```

The nightly GitHub Actions workflow runs the deterministic quality evals and uploads `evals/RESULTS.md` as an artifact. LLM-as-judge scoring runs only on a manual `workflow_dispatch` with `judge=true`, and needs the `ANTHROPIC_API_KEY` secret.

### Adversarial safety corpus

45-case injection corpus at `tests/adversarial/injection_corpus.jsonl` covering prompt injection, token forgery (`alg:none`, wrong secret, expired), scope escalation, cache poisoning, and data exfiltration. Each case documents whether the toolkit layer blocks the threat and the defence mechanism.

## A2A protocol support

Every MCP server in this toolkit can be exposed as a [Google Agent-to-Agent (A2A)](https://a2a-protocol.org/) compatible agent. The `A2AAdapter` bridges MCP tool invocations to the A2A task protocol. SSE streaming and webhook push notifications are both implemented; the agent card advertises `streaming: true` and `pushNotifications: true` when a webhook endpoint is registered.

```python
from mcp_toolkit import EnhancedMCP
from mcp_toolkit.framework.a2a_adapter import A2AAdapter

mcp = EnhancedMCP("my-server")

@mcp.tool()
async def answer(question: str) -> str:
    return f"Answer to: {question}"

adapter = A2AAdapter(mcp, base_url="https://my-server.example.com")

# Agent card auto-derived from live MCP tool schemas
agent_card = await adapter.get_agent_card()

# Synchronous task: returns final status; posts webhook callbacks on each state change
status = await adapter.handle_task(
    "task-123", "answer", {"question": "What is 2+2?"},
    webhook_url="https://caller.example.com/webhook",   # optional
)

# Streaming task: yields SSE events (submitted, working, completed)
async for sse_chunk in adapter.stream_task("task-456", "answer", {"question": "..."}):
    print(sse_chunk, end="")
```

State transitions emitted: `submitted` to `working` to `completed` or `failed`. Push notifications POST JSON to the caller's webhook on every transition; delivery failures are logged and do not affect the task result. See [`examples/a2a_bridge/`](a2a_bridge/) for a Starlette server + client demo, and [ADR-0007](../docs/adr/ADR-0007-mcp-a2a-boundary.md) for the MCP/A2A boundary design.
