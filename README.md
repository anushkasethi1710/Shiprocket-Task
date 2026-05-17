# D2C AI Employee v0

## What I Built

This is a working v0 of an AI employee for a D2C merchant. It connects Shopify, Shiprocket, and Klaviyo-style data behind one connector interface, normalizes source rows into a single SQLite fact table with row-level provenance, exposes a chat API with a simple tool-use loop, and runs an autonomous `MarginOpsAgent` that proposes an ops-saving action without executing it.

Architecture in five lines:

1. Connectors fetch SaaS records through one `fetch_records(merchant_id)` abstraction.
2. A normalizer turns those records into source-agnostic facts: metric, value, dimensions, timestamp, provenance.
3. SQLite is the v0 warehouse, with idempotent upserts and merchant-scoped rows.
4. Chat plans calls to tools such as `query_facts` and `save_note`, then blocks uncited numeric claims.
5. The agent watches margin and logistics metrics, writes a cited run log, and stops before taking action.

## Run It

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn app:app --reload
```

Open `http://127.0.0.1:8000`.

Smoke test:

```powershell
.\.venv\Scripts\python.exe smoke_test.py
```

Useful endpoints:

- `POST /sync`
- `GET /facts`
- `POST /chat` with `{ "question": "What is my margin summary?" }`
- `POST /agent/run`
- `GET /agent/runs`

## Connectors

I chose these three because they form the minimum useful D2C operating loop:

- Shopify: orders, revenue, discounts, COGS.
- Shiprocket: shipments, delivery cost, delivery speed, RTO status.
- Klaviyo: campaign spend and attributed revenue.

Together they answer questions founders actually ask: "Which growth is profitable?", "Where is shipping eating margin?", and "Are marketing campaigns driving bad COD/RTO behavior?"

Each connector is swappable through the same interface:

```python
class Connector(Protocol):
    source: str
    def fetch_records(self, merchant_id: str) -> list[SourceRecord]: ...
```

The implementation runs immediately from fixtures. If env vars are present, the same connector classes call live SaaS APIs:

- `SHOPIFY_SHOP`, `SHOPIFY_TOKEN`
- `SHIPROCKET_TOKEN`
- `KLAVIYO_API_KEY`

## Schema

The universal model is a fact table:

- `merchant_id`
- `source`
- `source_row_id`
- `entity_type`
- `metric_name`
- `metric_value`
- `dimensions` as JSON
- `occurred_at`
- `source_payload` as JSON

I used a fact model instead of one wide `orders` table because the connectors do not agree on entities. Shopify has orders, Shiprocket has shipments, Klaviyo has campaigns. The fact shape lets each source contribute metrics while preserving the raw payload and provenance. Every normalized row has a citation like `shiprocket:SR9002#shipping_cost`.

## Chat

The exposed tools are:

- `query_facts(metric_name, merchant_id)`: reads normalized metrics and returns rows plus citations.
- `save_note(body, merchant_id)`: writes an operator note to the warehouse.
- `sync_all(merchant_id)`: refreshes connector data before answering.

The chat layer is deterministic for this v0. It classifies the question, calls the relevant tools, and composes an answer. The important part is the citation contract: `assert_no_uncited_numbers` scans the final answer and raises if a number is not immediately followed by a citation bracket. This means uncited numerical claims do not reach the user.

Example answer:

```text
Shipping cost is Rs 1,090 [shiprocket:SR9001#shipping_cost, ...].
```

## Agent

The autonomous employee is `MarginOpsAgent`.

Trigger: manual `POST /agent/run` in this v0. In production it would run after sync completion or on a schedule.

Data watched:

- Gross revenue from Shopify.
- Shipping cost and RTO flags from Shiprocket.
- Ad spend from Klaviyo.

Decision: if shipping cost looks high relative to revenue or RTOs are present, propose a courier/payment-flow action. The agent does not send messages, change courier rules, or mutate SaaS tools. It writes a run log with:

- proposed action
- reasoning
- citations
- status
- timestamp

Why this agent: margin leakage from shipping and COD/RTO is a recurring D2C pain, and it needs cross-tool context. Shopify alone cannot see shipping waste. Shiprocket alone cannot see contribution margin. Klaviyo alone cannot see ops fallout.

## Scale

The v0 is built for one merchant but shaped for many:

- Every row is scoped by `merchant_id`.
- Connector upserts are idempotent on `(merchant_id, source, source_row_id, metric_name)`.
- The data model does not require schema changes for every new SaaS metric.
- The connector boundary is narrow enough to run sync jobs independently.

At 10,000 merchants, SQLite breaks first: concurrent writes, query isolation, and sync scheduling. The next layer would be:

- Postgres or BigQuery for facts.
- A queue for connector sync jobs.
- Per-merchant rate-limit state.
- Incremental cursors per connector.
- A citations index for fast row lookup.
- Separate agent runs from request/response chat latency.

What this v0 already has to absorb scale: merchant scoping, idempotent upserts, source-agnostic metrics, raw payload retention, and an explicit connector interface.

## Eval Honesty

Where it breaks:

- Live SaaS connectors are intentionally thin; production versions need pagination, OAuth, retries, backoff, and cursor persistence.
- The chat planner is rule-based, not an LLM. That keeps citations honest but limits natural language coverage.
- Attribution is simplified. Klaviyo revenue is treated as campaign-level facts, not a full order-level attribution graph.
- The citation guard handles numeric formatting in generated text, but a production LLM path should use structured answer blocks instead of regex validation.
- The agent proposes from a small heuristic, not a learned forecast or controlled experiment.

## Hours Spent

Built in one focused session after reading the challenge PDF.

AI usage: I built this collaboratively with Codex. I owned the product judgment, connector choices, schema direction, agent scope, testing decisions, and final review. Codex contributed roughly 40% of the work by accelerating boilerplate, drafting implementation details, helping wire the FastAPI/SQLite pieces together, and shaping parts of the README. The split was approximately 60% me and 40% Codex.

## With Another Week

I would add OAuth-backed connector auth, real pagination/cursors, Postgres, background workers, structured LLM tool calling, per-answer citation cards in the UI, and a small eval suite that tries to force uncited numeric claims.
