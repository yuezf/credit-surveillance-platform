# Stage 5: durable investigation history

This stage adds PostgreSQL audit history around the existing agent loop. It does
not add an upfront planner, framework, HTTP agent endpoint, background worker,
notification, or restart/resume mechanism. The in-memory `run_investigation()`
interface remains available. Use `run_persisted_investigation()` to opt into
incremental durable recording.

## Minimal schema

Migration `0004_agent_traces` creates two tables:

| Table | Stored data |
| --- | --- |
| `agent_runs` | UUID, tenant/borrower/period identity, initial snapshot, configuration, run status, final result, termination reason, and timestamps |
| `agent_steps` | Run ID, global sequence, operation kind/number, started/completed status, request/response payloads, and timestamps |

`JSONB` stores the nested facts, measurement definitions, rule calculations,
messages, results, evidence, and usage without inventing a table for every tool
output. Ordinary columns provide ownership, ordering, and lifecycle queries.
Amounts and ratios are decimal STRINGS; dates and UUIDs are explicit strings in
JSON. A version label identifies the leverage rule, and the system prompt plus
its SHA-256 hash and actual tool schemas are recorded. The configured model
adapter reports its explicit generation settings; omitted provider defaults are
not invented. Each model request records its timeout budget.

The initial snapshot contains borrower/period metadata, canonical facts, their
source-page text and document identity, and the deterministic calculation/rule
result. Invalid or missing financial data remains invalid/missing in the saved
snapshot; persistence does not repair or certify it. Later page-tool results
preserve full inspected text; search/fact tools preserve the exact evidence they
returned. The final result preserves the accepted quotes and draft/review outcome.
Original PDF bytes still belong to the original-storage layer, not these tables.

A run references its tenant with a foreign key. Borrower/period IDs are historical
identity fields without foreign keys, so changing or deleting live source rows
does not break the saved history. Deleting the tenant purges its runs and steps.
The writer does not provide update/delete APIs for finished runs; this is not a
tamper-proof ledger against direct database access.

## Execution and transactions

```text
Authorize case and capture a consistent starting snapshot
    -> commit agent_runs(status=running)
    -> commit a started model/tool step
    -> execute that operation
    -> commit its completed response
    -> repeat
    -> commit the terminal result
```

The investigation uses its own READ ONLY, REPEATABLE READ transaction. All fact
and page reads, including the final deterministic reevaluation, see one database
snapshot. A concurrent canonical-fact update cannot silently change the rule
halfway through the saved run. This does not freeze external model services or
original PDF storage. The tradeoff is holding a bounded read transaction open
while the model works; it is suitable for this local slice, not a background-job
architecture for arbitrarily long runs.

Trace writes use separate short transactions, committed before moving on. A
rollback of the investigation session therefore cannot erase its trace. The
engine needs at least TWO available connections. SQL statements in this wrapper
have a 5-second timeout; the existing run deadline covers the loop and its event
writes, while bootstrap/finalization are outside that loop deadline. Each trace
write failure stops execution and raises `TracePersistenceError` with `run_id`.
Do not treat an in-memory model response as a saved success after that exception.
A lost connection during commit can leave an ambiguous write; inspect the saved
run instead of automatically replaying the operation.

The existing main-thread macOS/Linux deadline limitation remains. No new model
API calls are introduced merely by saving/loading history. It adds database
writes; the model-selected calls still follow the normal loop budgets.

## Status semantics

- Run `running`: no final result has been committed. After an abrupt crash, it
  may be abandoned rather than actively executing; no heartbeat/reconciler exists.
- Run `finished`: execution returned a result. Inspect `termination_reason`:
  timeout, limits, and model/tool failure are also finished executions.
- Run `interrupted`: a catchable interruption such as notebook KeyboardInterrupt
  was recorded. The interruption still propagates to the caller.
- Step `started`: request committed, but no response durably completed. Whether
  an external provider processed it may be unknown.
- Step `completed`: response or handled error committed; it does not imply success.

A SIGKILL/process exit cannot run cleanup. Its running record and pending step
remain visible. This is forensic history, not a checkpoint that can resume work.
Persistence errors likewise leave an incomplete run rather than a false success.

Provider exception messages are not stored; the trace uses generic error codes.
Stored assistant messages omit private reasoning fields and opaque provider
signatures; the original provider message is still retained in live conversation
history for API compatibility. Tool requests, outputs, and document text are
intentional audit data, so they need the same access and retention treatment as
borrower documents. Reading history always filters by the authenticated tenant;
a run UUID alone does not grant access. No public history endpoint is added.

## Code walkthrough

1. `app/models/entities.py`: `AgentRun` and `AgentStep`, JSONB columns, check
   constraints, and unique per-run operation/sequence keys.
2. `app/agent_loop.py`: `AgentTraceEvent` and `emit()`. Started events precede
   execution; completed events follow responses. Trace errors propagate instead
   of becoming an ordinary recoverable model/tool error.
3. `app/agent_history.py`: `_starting_snapshot()` copies exact inputs and source
   evidence. `_TraceWriter` commits one operation at a time. The wrapper owns
   separate read/write transactions. `load_investigation()` reconstructs history
   without reading mutable financial facts or pages again.
4. `app/agent_model.py`: `trace_settings()` shares the adapter's actual explicit
   request options. No API keys, client objects, or full environment are stored.

## Notebook usage

Keep the setup from [the bounded-loop guide](bounded-agent-stage.md): explicitly
load `.env`, set the LOCAL database URL before importing configuration, and build
`engine`, `context`, `model`, and `backend`. Use the real-index database for real
retrieval; fake-vector databases remain separate.

First apply the migration from `rag-document-assistant/` in Terminal:

```sh
DATABASE_URL=postgresql+psycopg://rag_app:rag_app_local@127.0.0.1:55432/rag_credit_embedding_20261025_test .venv/bin/python -m alembic upgrade head
```

Then replace the old execution cell with:

```python
from app.agent_history import run_persisted_investigation, load_investigation

def show_step(step):
    if step.kind == 'tool':
        print(step.number, step.tool_name, step.result['ok'], flush=True)

# This can make real model/query-embedding requests, just like the original loop.
# The wrapper owns its sessions: pass the engine, not an open Session.
result = run_persisted_investigation(
    engine, context, model, embeddings=backend,
    max_steps=12, max_tool_calls=24, timeout_seconds=120,
    on_step=show_step,
)
print('Run ID:', result.run_id)
print('Termination:', result.termination_reason)
```

Load it afterward without any model calls:

```python
saved = load_investigation(
    engine, tenant_id=context.tenant_id, run_id=result.run_id,
)
print(saved.status, saved.termination_reason)
print(saved.snapshot['rule'])
for step in saved.steps:
    print(step.sequence, step.kind, step.number, step.status)
    print(step.payload)
if saved.result is not None and saved.result.outcome is not None:
    print(saved.result.outcome.model_dump_json(indent=2))
```

Record the printed run ID. In a fresh kernel/process, recreate the configured
engine and use `UUID('the-saved-run-id')` plus the trusted tenant ID to load it.
There is no need to reseed, recalculate, or call the model just to inspect history.
A notebook restart still requires its normal import-path and explicit `.env` setup.

## Validation and practice

Unit tests cover precision-preserving serialization, exclusion of provider
reasoning/signature fields, and fail-closed event recording. PostgreSQL tests
cover successful reconstruction, incremental visibility, tenant isolation,
source mutation/deletion, concurrent fact updates, missing facts, model failure,
step limits, timeouts, KeyboardInterrupt, a real subprocess exit, rejected writes
to finished runs, and failures before/after a model response. No live model is
used in these automated tests.

Use a fresh disposable local database ending `_test`, never the application or
an existing investigation database. CI now runs seven integration-test modules,
with the history suite and loop suite first because they own an empty fixture DB.

Practice: implement a scoped history query in your notebook. Given a trusted
`tenant_id` and `run_id`, return steps ordered by global `sequence`. Give missing
and foreign-owned runs the same error. Explain why joining to `agent_runs` for
ownership remains necessary even when a caller knows an `agent_steps.run_id`.

The next stage is broader evaluation and later durable human-review resumption.
A formal upfront plan is not required for this investigation.

## Saved local example from this stage

A scripted synthetic investigation was saved and loaded through a fresh engine
on December 1, 2026. It used `NamedFakeModel` and `FixtureEmbeddings`, so it tests
persistence mechanics rather than autonomous investigation or retrieval quality.
No real model/embedding calls or AWS changes were made.

- Local database: `rag_credit_trace_demo_20261201_test` (retained).
- Run ID: `b8ce6039-ed32-4b9a-9a46-b18cbdac1cb3`.
- Tenant ID: `c6a8f469-108c-5cc4-9af0-0b07632d6ec4`.
- Loaded outcome: `finished` / `draft_finding`, eight completed operation records,
  eight initial canonical facts, source-page text, and a critical leverage result.
- Temporary JSON copy: `/private/tmp/credit-persisted-demo.json`.
- Validation: 180 passing tests (79 PostgreSQL), migration downgrade/upgrade and
  no Alembic drift.

You can inspect it without sending any model requests:

```python
from uuid import UUID
from sqlalchemy import create_engine
from app.agent_history import load_investigation

reader = create_engine(
    'postgresql+psycopg://rag_app:rag_app_local@127.0.0.1:55432/'
    'rag_credit_trace_demo_20261201_test'
)
try:
    saved = load_investigation(
        reader,
        tenant_id=UUID('c6a8f469-108c-5cc4-9af0-0b07632d6ec4'),
        run_id=UUID('b8ce6039-ed32-4b9a-9a46-b18cbdac1cb3'),
    )
    print(saved.status, saved.termination_reason)
    for step in saved.steps:
        print(step.sequence, step.kind, step.status)
finally:
    reader.dispose()
```

These tenant IDs are trusted local exercise inputs. In a future HTTP history
route, derive the tenant from authenticated identity instead of accepting it as
an authorization claim from the request. Do not use this fake-vector database
for real-model retrieval measurements.
