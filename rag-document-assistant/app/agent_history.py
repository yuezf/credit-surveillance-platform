"""Durable audit history for the local agent; not resumable execution.

This wrapper owns a read-only REPEATABLE READ investigation transaction and
separate short write transactions. Callers supply trusted identity/model objects.
No credentials, private reasoning, or opaque provider signatures are stored.
"""

import hashlib
import json
import uuid
from dataclasses import asdict
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.agent_loop import (
    AgentRunResult, AgentTraceEvent, SYSTEM_PROMPT, TracePersistenceError,
    run_investigation,
)
from app.case_tools import CaseContext, ToolModel
from app.credit_indexing import embedding_model_name
from app.credit_service import CreditDataError, authorize_credit_case, evaluate_credit_case
from app.leverage import LEVERAGE_RULE_VERSION
from app.models import AgentRun, AgentStep, Borrower, Document, DocumentPage, FinancialFact


class SavedStep(ToolModel):
    sequence: int
    kind: Literal["model", "tool"]
    number: int
    status: Literal["started", "completed"]
    created_at: datetime
    updated_at: datetime
    payload: dict[str, Any]


class SavedInvestigation(ToolModel):
    run_id: uuid.UUID
    context: CaseContext
    status: Literal["running", "finished", "interrupted"]
    created_at: datetime
    finished_at: datetime | None
    termination_reason: str | None
    configuration: dict[str, Any]
    snapshot: dict[str, Any]
    result: AgentRunResult | None
    steps: tuple[SavedStep, ...]


def _json_copy(value):
    """Explicit Decimal/date/UUID conversion; never silently stringify objects."""
    def encode(item):
        if isinstance(item, Decimal):
            return format(item, "f")
        if isinstance(item, (date, datetime)):
            return item.isoformat()
        if isinstance(item, uuid.UUID):
            return str(item)
        raise TypeError("Unsupported trace value")
    return json.loads(json.dumps(value, default=encode, allow_nan=False))


def _columns(row):
    return {column.name: getattr(row, column.name) for column in row.__table__.columns}


def _starting_snapshot(session, context):
    prior, current = authorize_credit_case(session, **context.model_dump())
    facts = session.scalars(select(FinancialFact).where(
        FinancialFact.borrower_id == context.borrower_id,
        FinancialFact.reporting_period_id.in_((context.prior_period_id, context.current_period_id)),
        FinancialFact.is_canonical.is_(True),
    ).order_by(FinancialFact.reporting_period_id, FinancialFact.metric_name)).all()
    # Snapshot supporting pages, including their metadata, independently of FKs.
    rows = session.execute(select(DocumentPage, Document).join(Document).where(
        Document.tenant_id == context.tenant_id,
        Document.borrower_id == context.borrower_id,
        Document.reporting_period_id.in_((context.prior_period_id, context.current_period_id)),
        DocumentPage.id.in_([fact.source_page_id for fact in facts if fact.source_page_id]),
    ).order_by(Document.id, DocumentPage.page_number)).all()
    try:
        rule = asdict(evaluate_credit_case(session, **context.model_dump()))
    except CreditDataError:
        rule = {"error": "case_not_evaluable"}
    borrower = session.scalar(select(Borrower).where(Borrower.id == context.borrower_id, Borrower.tenant_id == context.tenant_id))
    return _json_copy({
        "borrower": _columns(borrower),
        "schema_version": 1, "rule_version": LEVERAGE_RULE_VERSION,
        "periods": [_columns(prior), _columns(current)],
        "facts": [_columns(fact) for fact in facts], "rule": rule,
        "source_pages": [{"page": _columns(page), "document": {
            key: getattr(document, key) for key in (
                "id", "tenant_id", "borrower_id", "reporting_period_id",
                "original_filename", "content_hash",
            )
        }} for page, document in rows],
    })


def _public_message(message):
    """Store visible conversation/tool choices, not provider reasoning fields."""
    clean = {key: message[key] for key in ("role", "content", "tool_call_id") if key in message}
    calls = message.get("tool_calls")
    if isinstance(calls, list):
        clean["tool_calls"] = [
            {key: call[key] for key in ("id", "type", "function") if key in call}
            if isinstance(call, dict) else call for call in calls
        ]
    elif "tool_calls" in message:
        clean["tool_calls"] = calls
    return clean


def _event_payload(event):
    payload = dict(event.payload)
    if event.kind == "model":
        if "messages" in payload:
            payload["messages"] = [_public_message(message) for message in payload["messages"]]
        if isinstance(payload.get("message"), dict):
            payload["message"] = _public_message(payload["message"])
    payload["elapsed_seconds"] = event.elapsed_seconds
    return _json_copy(payload)


class _TraceWriter:
    def __init__(self, engine, context, snapshot, configuration):
        self.engine, self.context = engine, context
        self.run_id = uuid.uuid4()
        self.sequence = 0
        try:
            with self._session() as session:
                session.add(AgentRun(id=self.run_id, **context.model_dump(),
                    snapshot=snapshot, configuration=_json_copy(configuration)))
                session.commit()
        except Exception as exc:
            raise TracePersistenceError(self.run_id) from exc

    def _session(self):
        session = Session(self.engine, expire_on_commit=False)
        try:
            session.execute(text("SET LOCAL statement_timeout = '5000ms'"))
        except BaseException:
            session.close()
            raise
        return session

    def _run(self, session):
        row = session.scalar(select(AgentRun).where(
            AgentRun.id == self.run_id, AgentRun.tenant_id == self.context.tenant_id,
        ).with_for_update())
        if row is None or row.status != "running":
            raise ValueError("Run is not writable")
        return row

    def record(self, event: AgentTraceEvent):
        try:
            with self._session() as session:
                self._run(session)
                payload = _event_payload(event)
                if event.phase == "started":
                    self.sequence += 1
                    session.add(AgentStep(run_id=self.run_id, sequence=self.sequence,
                        kind=event.kind, number=event.number, status="started", payload={"request": payload}))
                else:
                    step = session.scalar(select(AgentStep).where(
                        AgentStep.run_id == self.run_id, AgentStep.kind == event.kind,
                        AgentStep.number == event.number,
                    ))
                    if step is None or step.status != "started":
                        raise ValueError("Operation is not pending")
                    step.status = "completed"
                    step.payload = step.payload | {"response": payload}
                session.commit()
        except Exception as exc:
            raise TracePersistenceError(self.run_id) from exc

    def finish(self, result=None, *, interrupted=False):
        try:
            with self._session() as session:
                row = self._run(session)
                row.status = "interrupted" if interrupted else "finished"
                row.finished_at = datetime.now(timezone.utc)
                row.termination_reason = "interrupted" if interrupted else result.termination_reason
                row.result = None if interrupted else result.model_dump(mode="json")
                session.commit()
        except Exception as exc:
            raise TracePersistenceError(self.run_id) from exc


def run_persisted_investigation(
    engine, context, model, *, embeddings=None, max_steps=12, max_tool_calls=24,
    timeout_seconds=120, on_step=None,
) -> AgentRunResult:
    """Own the read session and trace writes; return a run_id for scoped lookup.

    Requires two available database connections. Existing in-memory API remains
    available. Never use this wrapper with an uncommitted fixture/index session.
    No automatic model calls are made beyond those selected by the bounded loop.
    """
    context = CaseContext.model_validate(context)
    # Validate budgets before creating a durable run or contacting a model.
    from app.agent_loop import validate_run_limits
    validate_run_limits(max_steps, max_tool_calls, timeout_seconds)
    model_name = getattr(model, "model_name", None)
    if not isinstance(model_name, str) or not model_name.strip() or len(model_name) > 200:
        raise ValueError("Persisted investigations require an explicit model_name")
    configuration = {
        "schema_version": 1, "model_name": model_name,
        "model_adapter": type(model).__name__,
        "model_settings": model.trace_settings() if callable(getattr(model, "trace_settings", None)) else {},
        "embedding_model": embedding_model_name(embeddings) if embeddings is not None else None,
        "limits": {"max_steps": max_steps, "max_tool_calls": max_tool_calls, "timeout_seconds": timeout_seconds},
        "system_prompt": SYSTEM_PROMPT,
        "prompt_sha256": hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest(),
    }
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection:
        with connection.begin():
            with Session(bind=connection, autoflush=False) as session:
                session.execute(text("SET TRANSACTION READ ONLY"))
                session.execute(text("SET LOCAL statement_timeout = '5000ms'"))
                snapshot = _starting_snapshot(session, context)  # Authorize BEFORE creating any run.
                writer = _TraceWriter(engine, context, snapshot, configuration)
                try:
                    result = run_investigation(session, context, model,
                        embeddings=embeddings, max_steps=max_steps, max_tool_calls=max_tool_calls,
                        timeout_seconds=timeout_seconds, on_step=on_step, on_event=writer.record)
                except TracePersistenceError as exc:
                    # Do not report success after an ambiguous/failed trace commit.
                    raise TracePersistenceError(writer.run_id) from exc
                except BaseException:
                    # SIGKILL cannot be handled: such runs remain running/incomplete.
                    writer.finish(interrupted=True)
                    raise
                result = result.model_copy(update={"run_id": writer.run_id})
                writer.finish(result)
                return result


def load_investigation(engine, *, tenant_id: uuid.UUID, run_id: uuid.UUID) -> SavedInvestigation:
    """Use tenant identity from authentication. Missing/foreign IDs look alike.

    Historical access does not depend on current facts/pages or borrower records.
    """
    with Session(engine) as session:
        run = session.scalar(select(AgentRun).where(AgentRun.id == run_id, AgentRun.tenant_id == tenant_id))
        if run is None:
            raise LookupError("Investigation is unavailable")
        steps = session.scalars(select(AgentStep).join(AgentRun).where(
            AgentRun.id == run_id, AgentRun.tenant_id == tenant_id,
        ).order_by(AgentStep.sequence)).all()
        return SavedInvestigation(
            run_id=run.id, context=CaseContext(**{key: getattr(run, key) for key in (
                "tenant_id", "borrower_id", "prior_period_id", "current_period_id",
            )}), status=run.status, created_at=run.created_at, finished_at=run.finished_at,
            termination_reason=run.termination_reason, configuration=run.configuration,
            snapshot=run.snapshot, result=AgentRunResult.model_validate(run.result) if run.result is not None else None,
            steps=tuple(SavedStep(sequence=s.sequence, kind=s.kind, number=s.number, status=s.status,
                created_at=s.created_at, updated_at=s.updated_at, payload=s.payload) for s in steps),
        )
