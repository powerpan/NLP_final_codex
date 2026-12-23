"""Acceptance contracts inspect the intended evidence, not a worker's claims."""
import json
from pathlib import Path
import tempfile
import unittest

from maplatform.domain import Policy, PlatformError
from maplatform.runtime import Runtime, validate_acceptance
from maplatform.store import Store
from maplatform.tools import MemorySandbox, ToolGateway


class AcceptanceContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "acceptance.sqlite")
        self.policy = Policy()
        self.sandbox = MemorySandbox()
        self.gateway = ToolGateway(self.store, self.sandbox, self.policy)
        self.runtime = Runtime(self.store, None, self.gateway, self.policy)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    async def verify(self, criteria, summary="Published report", body=None, outcome=None):
        wf = self.store.create_workflow("Deliver bounded evidence", owner="researcher", acceptance=criteria, policy=self.policy)
        self.store.route(wf["root_task_id"], "researcher")
        task = self.store.claim(wf["root_task_id"])
        ids = []
        if body is not None:
            await self.sandbox.write(task, "report.md", body)
            artifact = await self.gateway.execute(task, "publish_artifact", {"path": "report.md", "name": "report.md"})
            ids.append(artifact["artifact_id"])
        if outcome is not None:
            async def run(*args):
                return outcome
            self.sandbox.run = run
        self.store.verify(task["id"], task["active_attempt_id"], {"summary": summary, "artifact_ids": ids})
        await self.runtime.verify_task(self.store.one("SELECT * FROM tasks WHERE id=?", (task["id"],)))
        return self.store.one("SELECT * FROM tasks WHERE id=?", (task["id"],))

    async def test_report_clause_must_be_in_artifact_not_just_summary(self):
        task = await self.verify([{"kind": "artifact_contains", "name": "report.md", "text": "Limitations"}],
                                 summary="Limitations are covered", body="No such section")
        self.assertEqual(task["status"], "READY")
        feedback = json.loads(task["error"].split(": ", 1)[1])
        self.assertEqual(feedback["failures"][0]["target"], "artifact_content")
        self.assertEqual(feedback["failures"][0]["name"], "report.md")
        self.assertIn("report.md", feedback["failures"][0]["remediation"])

    async def test_artifact_clause_passes_with_short_summary(self):
        task = await self.verify([{"kind": "artifact_contains", "name": "report.md", "text": "Limitations"}],
                                 summary="artifact published, 12 lines", body="# Limitations\nUnknown inputs")
        self.assertEqual(task["status"], "COMPLETED")
        event = self.store.one("SELECT payload_json FROM events WHERE task_id=? AND type='AcceptanceChecked'", (task["id"],))
        self.assertIsNotNone(event)
        check = json.loads(event["payload_json"])["criteria"][0]
        self.assertEqual(check["status"], "passed")
        self.assertEqual(len(check["evidence"][0]["sha256"]), 64)

    async def test_legacy_contains_feedback_names_summary_and_preserves_artifacts(self):
        task = await self.verify([{"kind": "contains", "text": "Limitations"}], body="# Limitations\nDone")
        self.assertEqual(task["status"], "READY")
        feedback = json.loads(task["error"].split(": ", 1)[1])
        failure = feedback["failures"][0]
        self.assertEqual(failure["target"], "summary")
        self.assertIn("Do not rewrite", failure["remediation"])
        self.assertEqual(len(feedback["existing_artifacts"]), 1)

    async def test_zero_tests_is_not_a_pass_even_with_exit_zero(self):
        task = await self.verify([{"kind": "command", "argv": ["python", "-m", "unittest"]}],
                                 outcome={"exit_code": 0, "stdout": "", "stderr": "Ran 0 tests in 0.000s\n\nOK\n"})
        self.assertEqual(task["status"], "READY")
        self.assertIn("TEST_COUNT_TOO_LOW", task["error"])

    async def test_min_tests_detects_partial_discovery(self):
        task = await self.verify([{"kind": "command", "argv": ["python", "-m", "unittest"], "min_tests": 2}],
                                 outcome={"exit_code": 0, "stdout": "", "stderr": "Ran 1 test in 0.001s\n\nOK\n"})
        self.assertEqual(task["status"], "READY")
        self.assertIn("TEST_COUNT_TOO_LOW", task["error"])

    async def test_unknown_test_count_is_not_a_pass(self):
        task = await self.verify([{"kind": "command", "argv": ["python", "-m", "unittest"]}],
                                 outcome={"exit_code": 0, "stdout": "all good", "stderr": ""})
        self.assertEqual(task["status"], "READY")
        self.assertIn("TEST_COUNT_UNKNOWN", task["error"])

    async def test_artifact_review_needs_full_same_task_same_hash_read_coverage(self):
        criteria = [{"kind": "artifact_reviewed", "name": "report.md"}]
        task = await self.verify(criteria, body="abcdefghij")
        self.assertEqual(task["status"], "READY")
        artifact = self.store.one("SELECT * FROM artifacts WHERE task_id=?", (task["id"],))
        for start, end, sha in [(0, 4, artifact["sha256"]), (4, 10, "wrong-hash")]:
            with self.store.tx() as conn:
                self.store.event(conn, task["workflow_id"], task["id"], "ARTIFACT_READ", {
                    "artifact_id": artifact["id"], "sha256": sha, "offset": start, "end_offset": end, "total_chars": 10})
        from maplatform.acceptance import check_artifact_reviewed
        reads = [json.loads(e["payload_json"]) for e in self.store.all("SELECT payload_json FROM events WHERE type='ARTIFACT_READ'")]
        check = check_artifact_reviewed(0, criteria[0], [artifact], reads)
        self.assertEqual(check["status"], "failed")
        self.assertEqual(check["evidence"][0]["covered_prefix_chars"], 4)
        reads.append({"artifact_id": artifact["id"], "sha256": artifact["sha256"], "offset": 4, "end_offset": 10, "total_chars": 10})
        self.assertEqual(check_artifact_reviewed(0, criteria[0], [artifact], reads)["status"], "passed")

    async def test_black_box_acceptance_requires_actual_nonzero_passed_cases(self):
        for counts in [(0, 0, 0), (3, 2, 1), (3, 3, 0)]:
            async def verify_cases(task, args):
                return dict(zip(("tests_run", "passed", "failed"), counts)) | {"exit_code": 0}
            self.gateway.verify_artifact_cases = verify_cases
            task = await self.verify([{"kind": "artifact_cases", "artifact_id": "source", "cases_artifact_id": "cases", "function": "transform"}])
            self.assertEqual(task["status"], "COMPLETED" if counts == (3, 3, 0) else "READY")

    async def test_cancelled_verification_cannot_record_a_pass_or_request_repair(self):
        wf = self.store.create_workflow("tests", acceptance=[{"kind": "command", "argv": ["python", "-m", "unittest"]}])
        self.store.route(wf["root_task_id"], "planner")
        task = self.store.claim(wf["root_task_id"])
        self.store.verify(task["id"], task["active_attempt_id"], {"summary": "ready", "artifact_ids": []})
        async def cancel(*args):
            self.store.fail(task["id"], "cancelled", status="CANCELLED")
            return {"exit_code": 0, "stderr": "Ran 1 test in 0.1s", "stdout": ""}
        self.sandbox.run = cancel
        await self.runtime.verify_task(self.store.one("SELECT * FROM tasks WHERE id=?", (task["id"],)))
        self.assertEqual(self.store.one("SELECT status FROM tasks WHERE id=?", (task["id"],))["status"], "CANCELLED")
        self.assertIsNone(self.store.one("SELECT id FROM events WHERE task_id=? AND type='AcceptanceChecked'", (task["id"],)))

    async def verify_named_cases(self, *, duplicate_cases=False, include_cases=True, repeated_id=False):
        criteria = [{"kind": "artifact_cases", "artifact_name": "implementation.py", "cases_name": "cases.json", "function": "transform"}]
        wf = self.store.create_workflow("Deliver source and future cases", owner="researcher", acceptance=criteria)
        self.store.route(wf["root_task_id"], "researcher")
        task = self.store.claim(wf["root_task_id"])
        source = await self.gateway.execute(task, "publish_text_artifact", {
            "name": "implementation.py", "content": "def transform(): return 7"})
        cases = await self.gateway.execute(task, "publish_text_artifact", {"name": "cases.json", "content": '[{"expected":7}]'})
        ids = [source["artifact_id"]] + ([cases["artifact_id"]] if include_cases else [])
        if duplicate_cases:
            duplicate = await self.gateway.execute(task, "publish_text_artifact", {"name": "cases.json", "content": '[{"expected":8}]'})
            ids.append(duplicate["artifact_id"])
        if repeated_id:
            ids.append(cases["artifact_id"])
        runs = []
        async def runner(task, source, function, inputs, timeout=20):
            runs.append((source, function, inputs))
            return [{"value": 7}]
        self.sandbox.artifact_cases = runner
        self.store.verify(task["id"], task["active_attempt_id"], {"summary": "Delivered", "artifact_ids": ids})
        await self.runtime.verify_task(self.store.one("SELECT * FROM tasks WHERE id=?", (task["id"],)))
        return self.store.one("SELECT * FROM tasks WHERE id=?", (task["id"],)), source, cases, runs

    async def test_future_source_and_cases_names_resolve_to_submitted_immutable_artifacts(self):
        task, source, cases, runs = await self.verify_named_cases(repeated_id=True)
        self.assertEqual(task["status"], "COMPLETED")
        self.assertEqual(len(runs), 1)
        payload = json.loads(self.store.one("SELECT payload_json FROM events WHERE task_id=? AND type='AcceptanceChecked'", (task["id"],))["payload_json"])
        observed = payload["criteria"][0]["observed"]
        self.assertEqual((observed["artifact_id"], observed["sha256"]), (source["artifact_id"], source["sha256"]))
        self.assertEqual((observed["cases_artifact_id"], observed["cases_sha256"]), (cases["artifact_id"], cases["sha256"]))

    async def test_future_name_is_not_resolved_from_unsubmitted_workflow_artifacts(self):
        task, _, _, runs = await self.verify_named_cases(include_cases=False)
        self.assertEqual(task["status"], "READY")
        self.assertIn("ACCEPTANCE_ARTIFACT_NOT_SUBMITTED", task["error"])
        self.assertEqual(runs, [])

    async def test_ambiguous_future_name_fails_without_running_any_code(self):
        task, _, _, runs = await self.verify_named_cases(duplicate_cases=True)
        self.assertEqual(task["status"], "READY")
        self.assertIn("ACCEPTANCE_ARTIFACT_AMBIGUOUS", task["error"])
        self.assertEqual(runs, [])

    def test_black_box_selectors_require_exactly_one_nonempty_reference_each(self):
        valid = {"kind": "artifact_cases", "artifact_id": "source", "cases_name": "cases.json", "function": "transform"}
        validate_acceptance([valid])
        for change in ({"artifact_name": "source.py"}, {"cases_artifact_id": "id"}, {"cases_name": ""}):
            with self.subTest(change=change), self.assertRaises(PlatformError):
                validate_acceptance([{**valid, **change}])
        for missing in ("artifact_id", "cases_name"):
            with self.subTest(missing=missing), self.assertRaises(PlatformError):
                validate_acceptance([{key: value for key, value in valid.items() if key != missing}])

    def test_contract_schema_validates_new_shapes_and_rejects_ambiguous_targets(self):
        validate_acceptance([{"kind": "summary_contains", "text": "done"},
                             {"kind": "artifact_contains", "name": "report.md", "text": "Limitations"},
                             {"kind": "command", "argv": ["python", "-m", "unittest"], "min_tests": 2}])
        for bad in ({"kind": "artifact_contains", "text": "Limitations"},
                    {"kind": "artifact_contains", "name": "report.md", "text": ""},
                    {"kind": "command", "argv": ["python", "-m", "unittest"], "min_tests": 0}):
            with self.subTest(bad=bad), self.assertRaises(PlatformError):
                validate_acceptance([bad])
