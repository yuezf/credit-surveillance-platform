import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, delete, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.agent_history import load_investigation, run_persisted_investigation, _TraceWriter
from app.agent_loop import AgentTraceEvent, TracePersistenceError
from app.case_tools import CaseContext
from app.credit_fixture import local_database_url, seed_credit_fixture
from app.credit_indexing import index_case_document
from app.models import AgentRun, Borrower, Document, FinancialFact, Tenant
from tests.investigation_support import FixtureEmbeddings
from tests.test_agent_loop import FakeModel, turn


class NamedFakeModel(FakeModel):
    model_name = "scripted-test-model"


@unittest.skipUnless(os.getenv("RUN_DATABASE_TESTS") == "1", "Set RUN_DATABASE_TESTS=1 for history tests")
class AgentHistoryIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        url = local_database_url(os.environ["DATABASE_URL"])
        if not (make_url(url).database or "").endswith("_test"):
            raise RuntimeError("History tests require a disposable local _test database")
        cls.engine = create_engine(url)
        cls.storage = tempfile.TemporaryDirectory()

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()
        cls.storage.cleanup()

    def setUp(self):
        with Session(self.engine) as session:
            if session.scalar(select(Tenant.id)) is not None:
                raise RuntimeError("History integration suite requires an empty database")
            scope = seed_credit_fixture(session, storage_root=Path(self.storage.name))
            self.context = CaseContext(**scope.__dict__)
            self.document_id = session.scalar(select(Document.id))
        self.backend = FixtureEmbeddings()
        self.page_args = {"document_id": str(self.document_id), "page_number": 2}

    def tearDown(self):
        with self.engine.begin() as connection:
            connection.execute(delete(Tenant).where(Tenant.id == self.context.tenant_id))

    def index(self):
        with Session(self.engine) as session:
            index_case_document(session, self.context, self.document_id, self.backend)
            session.commit()

    def success_model(self, model_class=NamedFakeModel):
        return model_class(
            turn("get_current_fact", {"metric": "ebitda"}, "fact"),
            turn("search_documents", {"query": "Why did EBITDA decline?"}, "search"),
            turn("get_document_page", self.page_args, "page"),
            turn("create_finding", {"claims": [{
                "text": "Lower volumes contributed to the EBITDA decline.",
                "citations": [self.page_args | {"quote": "Lower customer volumes: USD 45 million reduction in EBITDA."}],
            }]}, "finding"),
        )

    def run_model(self, model, **kwargs):
        return run_persisted_investigation(self.engine, self.context, model, embeddings=self.backend, **kwargs)

    def load(self, run_id):
        return load_investigation(self.engine, tenant_id=self.context.tenant_id, run_id=run_id)

    def test_saved_success_reconstructs_inputs_evidence_outcome_and_usage(self):
        self.index()
        model = self.success_model()
        # Include metadata that must remain in live history but not the audit export.
        first = next(model.turns)
        first.message["reasoning_content"] = "DO-NOT-PERSIST-REASONING"
        first.message["tool_calls"][0]["extra_content"] = {"signature": "DO-NOT-PERSIST-SIGNATURE"}
        from app.agent_loop import ModelTurn
        model.turns = iter([ModelTurn(first.message, {"prompt_tokens": 100, "completion_tokens": 20}), *model.turns])
        result = self.run_model(model)
        saved = self.load(result.run_id)
        self.assertEqual(saved.status, "finished")
        self.assertEqual(saved.result, result)
        self.assertEqual(saved.result.termination_reason, "draft_finding")
        self.assertEqual(len(saved.snapshot["facts"]), 8)
        self.assertEqual(len(saved.snapshot["source_pages"]), 2)
        self.assertEqual(saved.snapshot["rule"]["current"]["calculation"]["ebitda"]["value"], "330000000.000000")
        self.assertEqual(saved.snapshot["rule"]["prior"]["calculation"]["ratio"], "3.75")
        self.assertEqual([s.sequence for s in saved.steps], list(range(1, 9)))
        self.assertTrue(all(s.status == "completed" for s in saved.steps))
        self.assertEqual(saved.steps[0].payload["response"]["usage"]["prompt_tokens"], 100)
        page_step = next(s for s in saved.steps if s.kind == "tool" and s.payload["request"]["tool_name"] == "get_document_page")
        self.assertIn("Lower customer volumes", page_step.payload["response"]["result"]["data"]["text"])
        self.assertEqual(saved.configuration["model_name"], "scripted-test-model")
        self.assertIn("system_prompt", saved.configuration)
        self.assertNotIn("DO-NOT-PERSIST", saved.model_dump_json())
        self.assertEqual(saved.result.outcome.claims[0].citations[0].source.page_number, 2)

    def test_started_step_is_visible_from_another_connection_before_model_execution(self):
        parent = self
        class ObservingModel(NamedFakeModel):
            def next_turn(self, *args, **kwargs):
                with Session(parent.engine) as session:
                    run_id = session.scalar(select(AgentRun.id))
                saved = parent.load(run_id)
                parent.assertEqual(saved.status, "running")
                parent.assertEqual(saved.steps[-1].status, "started")
                parent.assertEqual(saved.steps[-1].kind, "model")
                return super().next_turn(*args, **kwargs)
        result = self.run_model(ObservingModel(turn("request_human_review", {"reason": "Missing evidence"})))
        self.assertEqual(self.load(result.run_id).termination_reason, "human_review")

    def test_missing_and_foreign_run_ids_are_indistinguishable(self):
        result = self.run_model(NamedFakeModel(turn("request_human_review", {"reason": "Review"})))
        messages = []
        for tenant_id, run_id in ((uuid.uuid4(), result.run_id), (self.context.tenant_id, uuid.uuid4())):
            with self.assertRaises(LookupError) as caught:
                load_investigation(self.engine, tenant_id=tenant_id, run_id=run_id)
            messages.append(str(caught.exception))
        self.assertEqual(messages[0], messages[1])

    def test_history_survives_source_fact_changes_and_borrower_deletion(self):
        self.index()
        result = self.run_model(self.success_model())
        before = self.load(result.run_id).model_dump(mode="json")
        with self.engine.begin() as connection:
            connection.execute(update(FinancialFact).values(value=999))
            connection.execute(delete(Document).where(Document.id == self.document_id))
            connection.execute(delete(Borrower).where(Borrower.id == self.context.borrower_id))
        self.assertEqual(self.load(result.run_id).model_dump(mode="json"), before)

    def test_concurrent_fact_change_does_not_change_the_investigation_snapshot(self):
        self.index()
        parent = self
        class ChangingModel(NamedFakeModel):
            def next_turn(self, *args, **kwargs):
                if not self.requests:
                    with parent.engine.begin() as connection:
                        connection.execute(update(FinancialFact).where(
                            FinancialFact.reporting_period_id == parent.context.current_period_id,
                            FinancialFact.metric_name == "total_debt",
                        ).values(value=1000000000))
                return super().next_turn(*args, **kwargs)
        result = self.run_model(self.success_model(ChangingModel))
        self.assertEqual(result.termination_reason, "draft_finding")
        self.assertTrue(result.outcome.rule.current_leverage.startswith("4.8484"))
        saved = self.load(result.run_id)
        self.assertEqual(saved.snapshot["rule"]["current"]["calculation"]["debt"]["value"], "1600000000.000000")

    def test_missing_fact_review_is_persisted_without_guessing(self):
        with self.engine.begin() as connection:
            connection.execute(delete(FinancialFact).where(
                FinancialFact.metric_name == "ebitda", FinancialFact.reporting_period_id == self.context.current_period_id,
            ))
        result = self.run_model(NamedFakeModel(turn("request_human_review", {"reason": "Current EBITDA is missing"})))
        saved = self.load(result.run_id)
        self.assertEqual(saved.termination_reason, "human_review")
        self.assertIsNone(saved.snapshot["rule"]["current"]["calculation"]["ratio"])
        self.assertEqual(len(saved.snapshot["facts"]), 7)

    def test_model_failure_and_step_limit_are_durable(self):
        for model, kwargs, reason in (
            (NamedFakeModel(), {}, "model_error"),
            (NamedFakeModel(turn("unknown", {})), {"max_steps": 1}, "step_limit"),
        ):
            result = self.run_model(model, **kwargs)
            saved = self.load(result.run_id)
            self.assertEqual(saved.status, "finished")
            self.assertEqual(saved.termination_reason, reason)
            self.assertIsNone(saved.result.outcome)
        self.assertEqual(saved.steps[-1].payload["response"]["result"]["error"]["code"], "unknown_tool")

    def test_timeout_preserves_pending_operation_and_explicit_termination(self):
        class SlowModel(NamedFakeModel):
            def next_turn(self, *args, **kwargs):
                time.sleep(1)
        result = self.run_model(SlowModel(), timeout_seconds=0.08)
        saved = self.load(result.run_id)
        self.assertEqual(saved.status, "finished")
        self.assertEqual(saved.termination_reason, "timeout")
        self.assertEqual(saved.steps[-1].status, "started")

    def test_keyboard_interrupt_is_recorded_and_propagated(self):
        class InterruptedModel(NamedFakeModel):
            def next_turn(self, *args, **kwargs):
                raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.run_model(InterruptedModel())
        with Session(self.engine) as session:
            run_id = session.scalar(select(AgentRun.id))
        saved = self.load(run_id)
        self.assertEqual(saved.status, "interrupted")
        self.assertIsNone(saved.result)
        self.assertEqual(saved.steps[-1].status, "started")

    def test_abrupt_process_exit_leaves_durable_running_record_and_pending_step(self):
        script = '''
import os
from sqlalchemy import create_engine
from app.agent_history import run_persisted_investigation
from app.case_tools import CaseContext
class ExitModel:
    model_name = 'crash-test-model'
    def next_turn(self, *args, **kwargs):
        os._exit(23)
context = CaseContext.model_validate_json(os.environ['HISTORY_TEST_CONTEXT'])
run_persisted_investigation(create_engine(os.environ['DATABASE_URL']), context, ExitModel())
'''
        env = os.environ | {"HISTORY_TEST_CONTEXT": self.context.model_dump_json()}
        completed = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, timeout=15)
        self.assertEqual(completed.returncode, 23, completed.stderr.decode())
        with Session(self.engine) as session:
            run_id = session.scalar(select(AgentRun.id))
        saved = self.load(run_id)
        self.assertEqual(saved.status, "running")
        self.assertIsNone(saved.result)
        self.assertIsNone(saved.finished_at)
        self.assertEqual(saved.steps[0].status, "started")
        self.assertEqual(len(saved.snapshot["facts"]), 8)

    def test_trace_write_failure_stops_before_any_model_call(self):
        model = NamedFakeModel(turn("request_human_review", {"reason": "Review"}))
        with patch.object(_TraceWriter, "record", side_effect=RuntimeError("private details")):
            with self.assertRaises(TracePersistenceError) as caught:
                self.run_model(model)
        self.assertEqual(model.requests, [])
        self.assertNotIn("private", str(caught.exception))
        saved = self.load(caught.exception.run_id)
        self.assertEqual(saved.status, "running")
        self.assertEqual(saved.steps, ())

    def test_failure_after_model_response_does_not_produce_success(self):
        original = _TraceWriter.record
        def fail_completion(writer, event):
            if event.phase == "completed":
                raise RuntimeError("private details")
            return original(writer, event)
        model = NamedFakeModel(turn("request_human_review", {"reason": "Review"}))
        with patch.object(_TraceWriter, "record", fail_completion):
            with self.assertRaises(TracePersistenceError) as caught:
                self.run_model(model)
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(self.load(caught.exception.run_id).steps[0].status, "started")

    def test_unexpected_tool_error_is_completed_and_redacted(self):
        with patch("app.agent_loop.dispatch_tool", side_effect=RuntimeError("private tool details")):
            result = self.run_model(NamedFakeModel(turn("get_current_fact", {"metric": "ebitda"})))
        saved = self.load(result.run_id)
        self.assertEqual(saved.termination_reason, "tool_error")
        self.assertEqual(saved.steps[-1].status, "completed")
        self.assertEqual(saved.steps[-1].payload["response"]["error"]["code"], "tool_error")
        self.assertNotIn("private", saved.model_dump_json())

    def test_final_commit_failure_never_returns_a_saved_success(self):
        original = Session.commit
        def fail_final(session):
            if any(isinstance(row, AgentRun) and row.status == "finished" for row in session.dirty):
                raise RuntimeError("private commit details")
            return original(session)
        with patch.object(Session, "commit", fail_final):
            with self.assertRaises(TracePersistenceError) as caught:
                self.run_model(NamedFakeModel(turn("request_human_review", {"reason": "Review"})))
        saved = self.load(caught.exception.run_id)
        self.assertEqual(saved.status, "running")
        self.assertIsNone(saved.result)
        self.assertTrue(all(step.status == "completed" for step in saved.steps))

    def test_completed_runs_refuse_additional_steps(self):
        result = self.run_model(NamedFakeModel(turn("request_human_review", {"reason": "Review"})))
        writer = _TraceWriter.__new__(_TraceWriter)
        writer.engine, writer.context, writer.run_id, writer.sequence = self.engine, self.context, result.run_id, 2
        with self.assertRaises(TracePersistenceError):
            writer.record(AgentTraceEvent("model", 2, "started", 0.0, {}))
        self.assertEqual(len(self.load(result.run_id).steps), 2)

    def test_unauthorized_scope_creates_no_trace_and_calls_no_model(self):
        wrong = CaseContext(**(self.context.model_dump() | {"borrower_id": uuid.uuid4()}))
        model = NamedFakeModel()
        with self.assertRaises(PermissionError):
            run_persisted_investigation(self.engine, wrong, model)
        self.assertEqual(model.requests, [])
        with Session(self.engine) as session:
            self.assertIsNone(session.scalar(select(AgentRun.id)))

    def test_invalid_budget_or_model_name_is_rejected_before_creating_run(self):
        for kwargs in ({"max_steps": 0}, {"timeout_seconds": -1}):
            with self.assertRaises(ValueError):
                self.run_model(NamedFakeModel(), **kwargs)
        with self.assertRaises(ValueError):
            self.run_model(FakeModel())
        with Session(self.engine) as session:
            self.assertIsNone(session.scalar(select(AgentRun.id)))


if __name__ == "__main__":
    unittest.main()
