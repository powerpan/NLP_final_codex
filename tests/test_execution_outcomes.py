"""Execution outcomes stay separate from transport success and historical failures."""
import json
from pathlib import Path
import tempfile
import unittest

from maplatform.domain import Policy
from maplatform.provider import ScriptedProvider
from maplatform.sessions import SessionService
from maplatform.store import Store
from maplatform.terminal import TerminalController
from maplatform.tools import MemorySandbox, ToolGateway


class ExecutionOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "outcomes.sqlite")
        self.policy = Policy(max_children=10, max_tasks=20)
        self.sessions = SessionService(self.store)
        self.session = self.sessions.create()
        self.wf = self.sessions.submit(self.session["id"], "Review independently", policy=self.policy)
        self.store.route(self.wf["root_task_id"], "planner")
        self.root = self.store.claim(self.wf["root_task_id"])
        self.controller = TerminalController(self.store, ScriptedProvider([]),
            ToolGateway(self.store, MemorySandbox(), self.policy), policy=self.policy,
            session_id=self.session["id"], demo=True)
        self.sequence = 0

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def child(self, owner="reviewer"):
        self.sequence += 1
        wait = self.store.defer(self.root["id"], self.root["active_attempt_id"],
            f"child-{self.sequence}", "CHILD_TASK",
            {"goal": "PRIVATE CHILD GOAL", "target_agent": owner,
             "required_capabilities": [], "acceptance": []}, self.policy)
        self.store.route(wait["ref_id"], owner)
        return self.store.claim(wait["ref_id"])

    def complete(self, task):
        self.store.verify(task["id"], task["active_attempt_id"], {"summary": "Done", "artifact_ids": []})
        self.store.complete(task["id"])

    def supersede(self, previous, replacement):
        # Server event contract; the creation path is covered by store tests.
        with self.store.tx() as conn:
            self.store.event(conn, self.wf["id"], replacement["id"], "TaskSuperseded",
                {"superseded_task_id": previous["id"], "replacement_task_id": replacement["id"]})

    def operation(self, task, name, result, status="SUCCEEDED"):
        self.sequence += 1
        op, _ = self.store.begin_operation(task["id"], task["active_attempt_id"],
            f"op-{self.sequence}", name, {"argv": ["PRIVATE COMMAND"]})
        self.store.finish_operation(op["id"], result, status=status)
        return op

    def summary(self):
        return self.sessions.execution_summary(self.session["id"], self.wf["id"])

    def test_test_failure_is_visible_even_when_tool_transport_succeeded(self):
        child = self.child()
        self.operation(child, "run_tests", {"exit_code": 1, "stdout": "PRIVATE STDOUT"})
        rendered = self.controller.tree_text()
        self.assertIn("測試不通過（exit 1）", rendered)
        self.assertNotIn("run_tests · SUCCEEDED", rendered)
        tests = self.summary()["tests"]
        self.assertEqual((tests["total"], tests["passed"], tests["failed"]), (1, 0, 1))
        self.assertNotIn("PRIVATE", json.dumps(self.summary()))
        self.controller.focus = child["id"]
        self.assertIn("測試不通過（exit 1）", self.controller.transcript())

    def test_explicit_replacement_keeps_history_and_marks_recovery(self):
        original = self.child()
        self.store.fail(original["id"], "MODEL_OUTPUT_TRUNCATED")
        replacement = self.child()
        self.supersede(original, replacement)
        self.complete(replacement)
        counts = self.summary()["tasks"]
        self.assertEqual(counts["failed"], 1)
        self.assertEqual(counts["recovered_failures"], 1)
        self.assertEqual(counts["unresolved_failures"], 0)
        self.assertIn("已由替代任務恢復", self.controller.tree_text())
        self.assertNotIn("含失敗子任務／請核對交付", self.controller.status_text())

    def test_active_acceptance_repair_is_not_displayed_as_generic_ready(self):
        child = self.child()
        self.store.verify(child["id"], child["active_attempt_id"], {"summary": "Incomplete", "artifact_ids": []})
        self.store.repair(child["id"], "PRIVATE FEEDBACK", self.policy)
        self.assertIn("修復中", self.controller.tree_text())
        self.assertEqual(self.summary()["tasks"]["repairing"], 1)
        self.assertNotIn("PRIVATE", json.dumps(self.summary()))

    def test_completed_same_owner_does_not_prove_recovery(self):
        original = self.child()
        self.store.fail(original["id"], "MODEL_OUTPUT_TRUNCATED")
        other = self.child()
        self.complete(other)
        counts = self.summary()["tasks"]
        self.assertEqual((counts["recovered_failures"], counts["unresolved_failures"]), (0, 1))
        self.assertIn("未解決／未確認恢復", self.controller.tree_text())
        self.assertIn("含失敗子任務／請核對交付", self.controller.status_text())

    def test_replacement_chain_tracks_active_failed_and_completed_terminal(self):
        first = self.child()
        self.store.fail(first["id"], "MODEL_OUTPUT_TRUNCATED")
        second = self.child()
        self.supersede(first, second)
        self.assertEqual(self.summary()["tasks"]["recovering_failures"], 1)
        self.assertIn("替代任務執行中", self.controller.tree_text())
        self.store.fail(second["id"], "REPAIRS_EXHAUSTED")
        counts = self.summary()["tasks"]
        self.assertEqual((counts["recovered_failures"], counts["unresolved_failures"]), (0, 2))
        third = self.child()
        self.supersede(second, third)
        self.assertEqual(self.summary()["tasks"]["recovering_failures"], 2)
        self.complete(third)
        counts = self.summary()["tasks"]
        self.assertEqual((counts["failed"], counts["recovered_failures"], counts["unresolved_failures"]), (2, 2, 0))

    def test_cancelled_replacement_does_not_erase_original_failure(self):
        first = self.child()
        self.store.fail(first["id"], "PROVIDER_ERROR")
        second = self.child()
        self.supersede(first, second)
        self.store.fail(second["id"], "CANCELLED_BY_OPERATOR", status="CANCELLED")
        self.assertEqual(self.summary()["tasks"]["unresolved_failures"], 1)
        self.assertEqual(self.summary()["tasks"]["recovered_failures"], 0)

    def test_retry_remains_visible_when_attempt_is_claimed_then_completed(self):
        child = self.child()
        self.store.retry(child["id"], child["active_attempt_id"], "PROVIDER_TRUNCATED", self.policy)
        self.assertEqual(self.summary()["tasks"]["retrying"], 1)
        self.assertIn("重試中", self.controller.tree_text())
        resumed = self.store.claim(child["id"])
        self.assertEqual(self.summary()["tasks"]["retrying"], 1)
        self.complete(resumed)
        counts = self.summary()["tasks"]
        self.assertEqual((counts["retrying"], counts["retry_attempts"], counts["completed_after_recovery"]), (0, 1, 1))
        self.assertIn("已經修復／重試", self.controller.tree_text())

    def test_testing_history_preserves_failures_and_unknown_results(self):
        child = self.child()
        self.operation(child, "run_tests", {"exit_code": 1})
        self.operation(child, "run_tests", {"exit_code": 0, "stderr": "Ran 3 tests in 0.001s\n\nOK\n"})
        self.operation(child, "run_tests", {"exit_code": False})
        self.operation(child, "run_tests", {"exit_code": "0"})
        self.operation(child, "run_tests", {"exit_code": 0}, status="UNKNOWN")
        self.operation(child, "run_tests", {"exit_code": 0}, status="FAILED")
        self.operation(child, "run_code", {"exit_code": 0})
        counts = self.summary()["tests"]
        self.assertEqual(counts, {"total": 6, "passed": 1, "failed": 1, "unknown": 3, "tool_failed": 1, "running": 0, "blackbox_cases": {"total": 0, "passed": 0, "failed": 0}})
        self.controller.focus = child["id"]
        transcript = self.controller.transcript()
        self.assertIn("測試不通過（exit 1）", transcript)
        self.assertIn("測試通過（exit 0）", transcript)
        self.assertIn("測試結果未知（UNKNOWN）", transcript)
        self.assertIn("工具執行失敗（FAILED）", transcript)

    def test_unrelated_or_cyclic_replacement_events_cannot_claim_recovery(self):
        first, second = self.child(), self.child()
        self.store.fail(first["id"], "PROVIDER_ERROR")
        self.store.fail(second["id"], "PROVIDER_ERROR")
        self.supersede(first, second)
        self.supersede(second, first)
        self.supersede(first, self.root)  # Different parent.
        counts = self.summary()["tasks"]
        self.assertEqual((counts["recovered_failures"], counts["unresolved_failures"]), (0, 2))

    def test_execution_summary_survives_restart_without_private_contents(self):
        child = self.child()
        self.operation(child, "run_tests", {"exit_code": 1, "stderr": "PRIVATE STDERR"})
        self.store.fail(child["id"], "PROVIDER_ERROR")
        second = self.child()
        self.supersede(child, second)
        self.complete(second)
        before = self.summary()
        self.store.close()
        self.store = Store(Path(self.temp.name) / "outcomes.sqlite")
        self.sessions = SessionService(self.store)
        self.assertEqual(self.summary(), before)
        self.assertNotIn("PRIVATE", json.dumps(before))

    def test_blackbox_case_counts_are_separate_from_test_execution_counts(self):
        child = self.child()
        self.operation(child, "run_artifact_cases", {"tests_run": 3, "passed": 2, "failed": 1, "exit_code": 1,
            "artifact_id": "PRIVATE_ARTIFACT", "case_results": [{"index": 1, "passed": False}]})
        counts = self.summary()["tests"]
        self.assertEqual((counts["total"], counts["passed"], counts["failed"]), (1, 0, 1))
        self.assertEqual(counts["blackbox_cases"], {"total": 3, "passed": 2, "failed": 1})
        self.assertIn("測試不通過（exit 1） · 案例 2/3 通過", self.controller.tree_text())
        self.assertNotIn("PRIVATE", json.dumps(self.summary()))
        self.operation(child, "run_artifact_cases", {"tests_run": 3, "passed": 3, "failed": 0, "exit_code": 0})
        counts = self.summary()["tests"]
        self.assertEqual((counts["total"], counts["passed"], counts["failed"]), (2, 1, 1))
        self.assertEqual(counts["blackbox_cases"], {"total": 6, "passed": 5, "failed": 1})

    def test_inconsistent_blackbox_counts_cannot_look_like_success(self):
        child = self.child()
        for result in ({"tests_run": 3, "passed": 2, "failed": 1, "exit_code": 0},
                       {"tests_run": 0, "passed": 0, "failed": 0, "exit_code": 0},
                       {"tests_run": 3, "passed": 3, "failed": 1, "exit_code": 1}):
            self.operation(child, "run_artifact_cases", result)
        self.assertEqual(self.summary()["tests"]["unknown"], 3)
        self.assertIn("測試結果未知", self.controller.tree_text())

    def test_acceptance_history_does_not_turn_unconfigured_into_passed(self):
        child = self.child()
        with self.store.tx() as conn:
            for status, configured in (("passed", 0), ("failed", 1), ("passed", 1)):
                self.store.event(conn, self.wf["id"], child["id"], "AcceptanceChecked", {
                    "status": status, "configured_criteria": configured,
                    "criteria": [{"expected": "PRIVATE EXPECTED", "observed": "PRIVATE CONTENT"}],
                    "output_errors": []})
        counts = self.summary()["acceptance"]
        self.assertEqual(counts, {"total": 3, "passed": 1, "failed": 1, "unconfigured": 1, "unknown": 0})
        self.assertIn("宣告驗收 1 項 · 通過", self.controller.tree_text())
        self.controller.focus = child["id"]
        transcript = self.controller.transcript()
        self.assertIn("宣告驗收 0 項 · 未設定", transcript)
        self.assertIn("宣告驗收 1 項 · 未通過", transcript)
        self.assertNotIn("PRIVATE EXPECTED", transcript)
        self.assertNotIn("PRIVATE", json.dumps(self.summary()))

    def test_structured_repair_feedback_is_readable_in_tree_and_focus(self):
        child = self.child()
        check = {"index": 0, "kind": "artifact_contains", "target": "artifact", "status": "failed",
                 "code": "ARTIFACT_TEXT_MISSING", "expected": "PRIVATE EXPECTED DATA"}
        with self.store.tx() as conn:
            self.store.event(conn, self.wf["id"], child["id"], "AcceptanceChecked", {
                "status": "failed", "configured_criteria": 1, "criteria": [check], "output_errors": []})
        self.store.verify(child["id"], child["active_attempt_id"], {"summary": "Incomplete", "artifact_ids": []})
        self.store.repair(child["id"], "ACCEPTANCE_FAILED: " + json.dumps({"failures": [check]}), self.policy)
        self.assertNotIn("PRIVATE EXPECTED DATA", self.controller.tree_text())
        self.assertIn("ARTIFACT_TEXT_MISSING", self.controller.tree_text())
        self.controller.focus = child["id"]
        self.assertIn("artifact_contains → artifact · ARTIFACT_TEXT_MISSING", self.controller.transcript())

    def test_zero_or_unknown_test_count_cannot_be_displayed_as_test_pass(self):
        child = self.child()
        for output in ("", "probe completed", "Ran 0 tests in 0.001s\n\nOK\n"):
            self.operation(child, "run_tests", {"exit_code": 0, "stderr": output})
        counts = self.summary()["tests"]
        self.assertEqual((counts["passed"], counts["unknown"]), (0, 3))
        self.controller.focus = child["id"]
        self.assertNotIn("測試通過", self.controller.transcript())
        self.assertIn("測試結果未知", self.controller.transcript())
