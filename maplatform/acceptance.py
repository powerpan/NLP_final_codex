"""Explicit evidence targets and machine-readable acceptance outcomes.

Checks establish only the declared predicates. A text match or successful test
command does not establish completeness, independence, or semantic correctness.
"""
from __future__ import annotations

import hashlib
import re

from .domain import PlatformError


_TEXT = {"type": "string", "minLength": 1, "maxLength": 8192}
_NAME = {"type": "string", "minLength": 1, "maxLength": 256}


def _shape(kind, properties=None, required=(), description=None):
    result = {"type": "object", "properties": {"kind": {"type": "string", "enum": [kind]}, **(properties or {})},
              "required": ["kind", *required], "additionalProperties": False}
    if description:
        result["description"] = description
    return result


ACCEPTANCE = {
    "type": "array", "maxItems": 16,
    "items": {"type": "object", "oneOf": [
        _shape("nonempty", description="Checks final summary only."),
        _shape("summary_contains", {"text": _TEXT}, ("text",), "Exact text in final summary; does not inspect artifacts."),
        _shape("contains", {"text": _TEXT}, ("text",), "Legacy alias of summary_contains. Prefer an explicit target."),
        _shape("artifact", {"name": _NAME}, description="Checks an authorized artifact exists in final artifact_ids; does not inspect content."),
        _shape("artifact_contains", {"name": _NAME, "text": _TEXT}, ("name", "text"),
               "Exact text in the named UTF-8 artifact body, not the summary. Use for report sections."),
        {**_shape("artifact_reviewed", {"name": _NAME, "artifact_id": _NAME}, description="Requires this task to read the full named returned artifact or explicit authorized ID with matching hash. Reading alone does not prove review quality."),
         "anyOf": [{"required": ["name"]}, {"required": ["artifact_id"]}]},
        {**_shape("artifact_cases", {"artifact_id": _NAME, "artifact_name": _NAME,
                                     "cases_artifact_id": _NAME, "cases_name": _NAME, "function": _NAME},
                  ("function",), "Run black-box cases; all must pass, with at least one. Each source/cases selector uses exactly one ID or name. Names resolve uniquely among authorized final artifact_ids, so future artifacts need no guessed IDs."),
         "allOf": [{"oneOf": [{"required": ["artifact_id"]}, {"required": ["artifact_name"]}]},
                   {"oneOf": [{"required": ["cases_artifact_id"]}, {"required": ["cases_name"]}]}]},
        _shape("command", {"argv": {"type": "array", "items": {"type": "string"}, "minItems": 3,
                                     "description": "Starts ['python','-m','unittest']; select every required suite explicitly."},
                           "expect_exit_code": {"type": "integer", "default": 0},
                           "min_tests": {"type": "integer", "minimum": 1, "default": 1}}, ("argv",),
               "Runs in this task's workspace. Requires expected exit code and a reported unittest count >= min_tests; unknown/zero count fails."),
    ]},
    "description": "Choose the evidence target explicitly. Coding/testing tasks require command or artifact_cases. Report content belongs in artifact_contains; keep summary requirements compatible with the requested response format. Passing checks proves only these declared predicates.",
}


def validate_acceptance(criteria):
    if not isinstance(criteria, (list, tuple)) or len(criteria) > 16:
        raise PlatformError("INVALID_ACCEPTANCE", "Acceptance must contain at most 16 criteria")
    fields = {"nonempty": {"kind"}, "contains": {"kind", "text"}, "summary_contains": {"kind", "text"},
              "artifact": {"kind", "name"}, "artifact_contains": {"kind", "name", "text"},
              "artifact_reviewed": {"kind", "name", "artifact_id"},
              "artifact_cases": {"kind", "artifact_id", "artifact_name", "cases_artifact_id", "cases_name", "function"},
              "command": {"kind", "argv", "expect_exit_code", "min_tests"}}
    for c in criteria:
        if not isinstance(c, dict) or c.get("kind") not in fields:
            raise PlatformError("INVALID_ACCEPTANCE", "Supported criteria: " + ", ".join(fields))
        kind = c["kind"]
        if set(c) - fields[kind]:
            raise PlatformError("INVALID_ACCEPTANCE", "Unknown criterion fields")
        if kind in {"contains", "summary_contains", "artifact_contains"} and (
                not isinstance(c.get("text"), str) or not c["text"] or len(c["text"]) > 8192):
            raise PlatformError("INVALID_ACCEPTANCE", kind + " needs nonempty text of at most 8192 characters")
        if kind == "artifact_contains" or "name" in c:
            if not isinstance(c.get("name"), str) or not c["name"].strip() or len(c["name"]) > 256:
                raise PlatformError("INVALID_ACCEPTANCE", "Artifact criteria need a nonempty name of at most 256 characters")
        if kind == "artifact_reviewed" and not (c.get("name") or c.get("artifact_id")):
            raise PlatformError("INVALID_ACCEPTANCE", "artifact_reviewed requires name or artifact_id")
        if kind == "artifact_cases":
            for id_field, name_field in (("artifact_id", "artifact_name"), ("cases_artifact_id", "cases_name")):
                if (id_field in c) == (name_field in c):
                    raise PlatformError("INVALID_ACCEPTANCE", f"artifact_cases requires exactly one of {id_field} or {name_field}")
            reference_fields = ("function", *(key for key in ("artifact_id", "artifact_name", "cases_artifact_id", "cases_name") if key in c))
        else:
            reference_fields = ("artifact_id",) if "artifact_id" in c else ()
        for field in reference_fields:
            if not isinstance(c.get(field), str) or not c[field].strip() or len(c[field]) > 256:
                raise PlatformError("INVALID_ACCEPTANCE", f"{kind} requires nonempty {field} of at most 256 characters")
        if kind == "command":
            argv = c.get("argv")
            if not isinstance(argv, list) or any(not isinstance(x, str) for x in argv):
                raise PlatformError("INVALID_ACCEPTANCE", "Command requires argv")
            if argv[:3] != ["python", "-m", "unittest"]:
                raise PlatformError("INVALID_ACCEPTANCE", "Acceptance uses python -m unittest only")
            if type(c.get("expect_exit_code", 0)) is not int:
                raise PlatformError("INVALID_ACCEPTANCE", "Invalid expected exit code")
            if type(c.get("min_tests", 1)) is not int or c.get("min_tests", 1) < 1:
                raise PlatformError("INVALID_ACCEPTANCE", "min_tests must be a positive integer")


def artifact_evidence(artifact):
    return {"artifact_id": artifact["id"], "name": artifact["name"], "sha256": artifact["sha256"]}


def check_text_criterion(index, criterion, result, artifacts):
    """Inspect server-stored artifact bytes; model summaries are never a proxy."""
    kind = criterion["kind"]
    target = "artifact_content" if kind == "artifact_contains" else "artifact_ids" if kind == "artifact" else "summary"
    check = {"index": index, "kind": kind, "target": target, "status": "passed"}
    summary = result.get("summary", "")
    summary = summary if isinstance(summary, str) else ""
    if kind in {"nonempty", "contains", "summary_contains"}:
        expected = criterion.get("text")
        passed = bool(summary.strip()) if kind == "nonempty" else expected in summary
        check["expected"] = expected if expected is not None else "nonempty summary"
        check["observed"] = {"summary_chars": len(summary), "matched": passed}
        if not passed:
            check.update(status="failed", code="SUMMARY_TEXT_MISSING", remediation=(
                "Change only final summary to satisfy this summary criterion. Do not rewrite files, republish existing artifacts, or repeat successful tools. "
                "If the summary requirement conflicts with your delegated goal, report that conflict explicitly instead of claiming the artifact is missing."))
        return check
    matches = [a for a in artifacts if "name" not in criterion or a["name"] == criterion["name"]]
    check["name"] = criterion.get("name")
    check["evidence"] = [artifact_evidence(a) for a in matches]
    if not matches:
        check.update(status="failed", code="ARTIFACT_MISSING", remediation=(
            "Include the authorized existing artifact ID for this name in final artifact_ids. Publish only if no matching deliverable exists."))
        return check
    if kind == "artifact":
        return check
    check["expected"] = criterion["text"]
    found = []
    for artifact in matches:
        try:
            content = bytes(artifact["content"])
            if hashlib.sha256(content).hexdigest() != artifact["sha256"]:
                raise ValueError("artifact hash mismatch")
            if criterion["text"] in content.decode("utf-8"):
                found.append(artifact_evidence(artifact))
        except (ValueError, TypeError, UnicodeError):
            continue
    check["observed"] = {"matching_artifact_ids": [a["artifact_id"] for a in found]}
    if not found:
        check.update(status="failed", code="ARTIFACT_TEXT_MISSING", remediation=(
            f"Read the body of {criterion['name']}, resolve this missing content there, then return the corrected artifact ID. "
            "Changing summary alone cannot satisfy this criterion. Reuse other successful artifacts and tests."))
    return check


_TEST_COUNT = re.compile(r"^Ran (\d+) tests? in [^\r\n]+$", re.MULTILINE)


def check_command(index, criterion, outcome):
    """Recognize unittest's runner evidence; an exit code alone is insufficient."""
    stderr = str(outcome.get("stderr", "")).replace("\r\n", "\n")
    stdout = str(outcome.get("stdout", "")).replace("\r\n", "\n")
    counts = _TEST_COUNT.findall(stderr) or _TEST_COUNT.findall(stdout)
    count = int(counts[-1]) if counts else None
    expected = {"exit_code": criterion.get("expect_exit_code", 0), "min_tests": criterion.get("min_tests", 1)}
    check = {"index": index, "kind": "command", "target": "task_workspace", "status": "passed",
             "argv": criterion["argv"], "expected": expected,
             "observed": {"exit_code": outcome.get("exit_code"), "tests_run": count}}
    if outcome.get("exit_code") != expected["exit_code"]:
        code = "COMMAND_EXIT_MISMATCH"
    elif count is None:
        code = "TEST_COUNT_UNKNOWN"
    elif count < expected["min_tests"]:
        code = "TEST_COUNT_TOO_LOW"
    else:
        return check
    check.update(status="failed", code=code, remediation=(
        "Inspect the AcceptanceCommand result. Run the intended unittest suites in this task's workspace; fix discovery/import failures and ensure all required suites are selected. "
        "An exit code of 0 without the required test count is not test validation. Do not merely rewrite the summary."))
    # Keep diagnostics bounded; never copy potentially large test logs into every
    # model repair request. Full command evidence remains in AcceptanceCommand.
    check["diagnostic_tail"] = (stderr or stdout)[-1200:]
    return check


def check_artifact_reviewed(index, criterion, artifacts, read_events):
    """Full range coverage proves delivery inspection, never semantic agreement."""
    matches = [a for a in artifacts if ("name" not in criterion or a["name"] == criterion["name"])
               and ("artifact_id" not in criterion or a["id"] == criterion["artifact_id"])]
    check = {"index": index, "kind": "artifact_reviewed", "target": "artifact_read_coverage", "status": "passed",
             "expected": {key: value for key, value in criterion.items() if key != "kind"}, "evidence": []}
    for artifact in matches:
        evidence = artifact_evidence(artifact)
        try:
            content = bytes(artifact["content"])
            text = content.decode("utf-8") if hashlib.sha256(content).hexdigest() == artifact["sha256"] else None
        except (ValueError, TypeError, UnicodeError):
            text = None
        ranges = []
        for event in read_events:
            if event.get("artifact_id") != artifact["id"] or event.get("sha256") != artifact["sha256"]:
                continue
            start, end = event.get("offset"), event.get("end_offset")
            if (type(start) is int and type(end) is int and text is not None
                    and 0 <= start <= end <= len(text) and event.get("total_chars") == len(text)):
                ranges.append((start, end))
        covered = 0
        for start, end in sorted(ranges):
            if start > covered:
                break
            covered = max(covered, end)
        complete = bool(ranges) and text is not None and covered == len(text)
        evidence.update(covered_prefix_chars=covered, total_chars=len(text) if text is not None else None, fully_read=complete)
        check["evidence"].append(evidence)
    if not matches or not all(e["fully_read"] for e in check["evidence"]):
        check.update(status="failed", code="ARTIFACT_NOT_FULLY_READ", remediation=(
            "Use read_artifact to inspect the missing pages of this authorized artifact. Check its claims against the specification and execution evidence before finalizing; reading alone is not quality approval."))
    return check


def resolve_case_arguments(criterion, submitted_artifacts):
    """Resolve future names only in the authorized final delivery set.

    Explicit IDs retain gateway ACL checks (including execution-only input
    grants). Names never scan workflow history or silently choose a revision.
    """
    arguments = {"function": criterion["function"]}
    for id_field, name_field in (("artifact_id", "artifact_name"), ("cases_artifact_id", "cases_name")):
        if id_field in criterion:
            arguments[id_field] = criterion[id_field]
            continue
        name = criterion[name_field]
        matches = {a["id"]: a for a in submitted_artifacts if a["name"] == name}
        if not matches:
            raise PlatformError("ACCEPTANCE_ARTIFACT_NOT_SUBMITTED",
                                f"{name_field} '{name}' has no authorized artifact in final artifact_ids. Publish the intended artifact and include its ID.")
        if len(matches) != 1:
            raise PlatformError("ACCEPTANCE_ARTIFACT_AMBIGUOUS",
                                f"{name_field} '{name}' matches multiple submitted artifacts. Include only the intended immutable revision in final artifact_ids.")
        arguments[id_field] = next(iter(matches))
    return arguments
