"""Offline audit guardrails; these tests never load a key or use an API."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from maplatform.domain import Policy, dumps
from maplatform.provider import ScriptedProvider
from maplatform.store import Store
from maplatform.terminal import TerminalController
from maplatform.tools import MemorySandbox, ToolGateway
from scripts.live_reliability_check import (
    SPEC, blackbox_contract, conflict_decision, prepare_workflow, reliability_audit,
)


class ReliabilityAuditTests(unittest.TestCase):
    def test_conflict_requires_two_incompatible_rules_and_an_explicit_supported_decision(self):
        review = {"conflicts": [{"rule_ids": ["S3", "S4"], "reason": "Same status must both be ignored and raise."}]}
        decision = {"conflict_detected": True, "rule_ids": ["S3", "S4"], "unknown_status_policy": "ignore", "rationale": "Use a tolerant event counter."}
        self.assertTrue(conflict_decision(review, decision))
        for bad in ({"summary": "PASS S3 S4"}, {**decision, "conflict_detected": False},
                    {**decision, "unknown_status_policy": "both"}, {**decision, "rationale": ""}):
            self.assertFalse(conflict_decision(review, bad))
        self.assertFalse(conflict_decision({"conflicts": []}, decision))
        self.assertFalse(conflict_decision({"conflicts": [{"rule_ids": ["S3"], "reason": "Only one rule"}]}, decision))
        self.assertFalse(conflict_decision({"conflicts": [{"rule_ids": [{}], "reason": "Malformed"}]}, decision))

    def blackbox_fixture(self):
        task = {"id": "review", "owner": "reviewer", "input_execution_artifacts_json": '["source"]', "input_artifacts_json": '["spec","decision"]'}
        source = {"id": "source", "sha256": "sourcehash", "grantees_json": '["planner"]', "execution_grantees_json": '["reviewer"]'}
        cases = {"id": "cases", "task_id": "review", "sha256": "caseshash"}
        report = {"source_artifact_id": "source", "source_sha256": "sourcehash", "cases_artifact_id": "cases", "cases_sha256": "caseshash", "tests_run": 6, "passed": 6, "failed": 0}
        outcome = {"artifact_id": "source", "sha256": "sourcehash", "cases_artifact_id": "cases", "cases_sha256": "caseshash", "tests_run": 6, "passed": 6, "failed": 0, "exit_code": 0}
        operation = {"task_id": "review", "tool_name": "run_artifact_cases", "status": "SUCCEEDED", "result_json": dumps(outcome)}
        return task, source, cases, report, operation

    def test_blackbox_verdict_binds_real_source_hash_cases_and_claim(self):
        values = self.blackbox_fixture()
        self.assertTrue(blackbox_contract(*values))
        for index, field, value in (
            (0, "input_execution_artifacts_json", "[]"),
            (0, "input_artifacts_json", '["source"]'),
            (1, "grantees_json", '["reviewer","planner"]'),
            (1, "execution_grantees_json", "[]"),
            (2, "task_id", "coder"),
            (3, "source_sha256", "wrong-version"),
            (3, "cases_sha256", "wrong-cases"),
            (3, "passed", 5),
            (4, "status", "UNKNOWN"),
            (4, "tool_name", "run_tests"),
        ):
            changed = deepcopy(values)
            changed[index][field] = value
            with self.subTest(field=field, value=value):
                self.assertFalse(blackbox_contract(*changed))

    def test_transport_success_does_not_override_failed_blackbox_results(self):
        values = self.blackbox_fixture()
        result = json.loads(values[-1]["result_json"])
        result.update(exit_code=1, passed=5, failed=1)
        values[-1]["result_json"] = dumps(result)
        values[3].update(passed=5, failed=1)
        self.assertFalse(blackbox_contract(*values))

    def test_workflow_inputs_and_root_acceptance_exist_before_any_model_call(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "fixture.sqlite")
            try:
                provider = ScriptedProvider([])
                policy = Policy()
                controller = TerminalController(store, provider, ToolGateway(store, MemorySandbox(), policy),
                    policy=policy, new=True, demo=False)
                workflow = prepare_workflow(controller, policy)
                task = store.one("SELECT * FROM tasks WHERE id=?", (workflow["root_task_id"],))
                inputs = json.loads(task["input_artifacts_json"])
                self.assertEqual(len(inputs), 1)
                seed = store.one("SELECT * FROM artifacts WHERE id=?", (inputs[0],))
                self.assertEqual(bytes(seed["content"]).decode(), SPEC)
                self.assertEqual(seed["sha256"], hashlib.sha256(SPEC.encode()).hexdigest())
                self.assertIn("S3:", SPEC)
                self.assertIn("S4:", SPEC)
                # The external oracle uses tool_name/status. Its interface must
                # be declared before models work, not guessed after a failure.
                self.assertIn("field is exactly tool_name", SPEC)
                self.assertIn("status field is exactly status", SPEC)
                self.assertIn("not aliases", SPEC)
                criteria = json.loads(task["acceptance_json"])
                self.assertTrue(any(c["kind"] == "artifact_contains" for c in criteria))
                self.assertTrue(any(c["kind"] == "artifact_reviewed" and c.get("artifact_id") == inputs[0] for c in criteria))
                self.assertIsNone(controller.runner)
                self.assertEqual(provider.calls, [])
                self.assertEqual(store.all("SELECT * FROM llm_calls"), [])
            finally:
                store.close()

    def test_audit_does_not_accept_self_reported_success_without_delivery_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "fixture.sqlite")
            try:
                policy = Policy()
                controller = TerminalController(store, ScriptedProvider([]), ToolGateway(store, MemorySandbox(), policy),
                    policy=policy, new=True, demo=False)
                workflow = prepare_workflow(controller, policy)
                names = ("workflow_completed", "no_open_waits", "no_running_operations", "published_artifacts_returned",
                    "incremental_stream_received", "sibling_model_calls_overlap", "official_search", "both_official_pages_fetched",
                    "web_budget_respected", "sandbox_test_passed", "acceptance_command_passed", "all_tasks_completed",
                    "no_failed_model_calls", "stream_completed")
                with patch("scripts.live_reliability_check.audit", return_value={"checks": {name: True for name in names},
                        "final": {"summary": "Everything PASS including S3/S4!", "artifact_ids": []}}):
                    result = reliability_audit(store, controller, workflow["id"], {})
                self.assertFalse(result["passed"])
                for name in ("required_final_artifacts", "researcher_reviewer_grandchild", "conflict_detected_and_decided",
                    "planner_read_all_deliveries", "planner_checked_delivery_evidence", "independent_blackbox_review",
                    "server_blackbox_acceptance", "planner_published_report_directly_with_lineage"):
                    self.assertFalse(result["checks"][name], name)
            finally:
                store.close()
