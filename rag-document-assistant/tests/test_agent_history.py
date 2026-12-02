import unittest
import uuid
from datetime import date
from decimal import Decimal
from unittest.mock import Mock, patch

from app.agent_history import _json_copy, _public_message
from app.agent_loop import TracePersistenceError, run_investigation
from app.case_tools import CaseContext
from app.credit_service import CreditDataError
from tests.test_agent_loop import FakeModel, turn


class AgentHistoryTests(unittest.TestCase):
    def test_snapshot_serialization_preserves_decimal_precision_and_ids(self):
        value = {"amount": Decimal("330000000.000000"), "id": uuid.uuid4(), "end": date(2025, 6, 30)}
        output = _json_copy(value)
        self.assertEqual(output["amount"], "330000000.000000")
        self.assertEqual(output["id"], str(value["id"]))
        self.assertEqual(output["end"], "2025-06-30")
        with self.assertRaises(ValueError):
            _json_copy({"invalid": float("nan")})

    def test_private_provider_fields_are_excluded_from_saved_messages(self):
        message = turn("get_current_fact", {}).message
        message["reasoning_content"] = "private reasoning"
        message["tool_calls"][0]["extra_content"] = {"signature": "opaque"}
        cleaned = _public_message(message)
        self.assertNotIn("reasoning_content", cleaned)
        self.assertNotIn("extra_content", cleaned["tool_calls"][0])
        self.assertEqual(cleaned["tool_calls"][0]["function"], message["tool_calls"][0]["function"])

    @patch("app.agent_loop.InvestigationTools")
    @patch("app.agent_loop.evaluate_credit_case", side_effect=CreditDataError())
    @patch("app.agent_loop.authorize_credit_case")
    def test_recording_failure_is_not_swallowed_as_model_or_tool_error(self, auth, evaluate, tools):
        context = CaseContext(**{key: uuid.uuid4() for key in (
            "tenant_id", "borrower_id", "prior_period_id", "current_period_id",
        )})
        model = FakeModel(turn("get_current_fact", {"metric": "ebitda"}))
        recorder = Mock(side_effect=RuntimeError("private database details"))
        with self.assertRaises(TracePersistenceError) as caught:
            run_investigation(Mock(), context, model, on_event=recorder)
        self.assertNotIn("private", str(caught.exception))
        self.assertEqual(model.requests, [])


if __name__ == "__main__":
    unittest.main()
