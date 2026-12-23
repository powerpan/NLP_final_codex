"""Read-only outcome views: historical lifecycle, explicit recovery, and exit codes.

No natural-language summaries, owner-name guesses, or later successful commands
can erase a failure. Only server-created replacement links explain recovery.
"""
from __future__ import annotations

import json

from .domain import TERMINAL
from .acceptance import check_command


FAILED_TASK_STATES = frozenset({"FAILED", "TIMED_OUT"})


def _object(raw):
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def command_outcome(operation):
    """Classify a saved execution, never treat transport success as test success."""
    state = operation["status"]
    if state in {"RUNNING", "PENDING"}:
        return {"outcome": "running", "exit_code": None}
    if state == "FAILED":
        return {"outcome": "tool_failed", "exit_code": None}
    if state != "SUCCEEDED":
        return {"outcome": "unknown", "exit_code": None}
    if operation["tool_name"] == "run_artifact_cases" and blackbox_counts(operation) is None:
        return {"outcome": "unknown", "exit_code": None}
    exit_code = _object(operation.get("result_json")).get("exit_code")
    if type(exit_code) is not int:
        return {"outcome": "unknown", "exit_code": None}
    if operation["tool_name"] == "run_tests" and exit_code == 0:
        check = check_command(0, {"argv": [], "min_tests": 1}, _object(operation.get("result_json")))
        if check["status"] != "passed":
            return {"outcome": "unknown", "exit_code": exit_code}
    return {"outcome": "passed" if exit_code == 0 else "failed", "exit_code": exit_code}


def task_execution_states(conn, workflow_id):
    """Map tasks to explanation metadata without rewriting their stored status.

    Links are validated again when read, so malformed/migrated history cannot
    make an unrelated success appear to recover a failed task. Old workflows
    without explicit links remain unresolved rather than being guessed.
    """
    tasks = {row["id"]: dict(row) for row in conn.execute(
        """SELECT t.*,a.kind AS attempt_kind FROM tasks t
        LEFT JOIN attempts a ON a.id=t.active_attempt_id WHERE t.workflow_id=?""", (workflow_id,))}
    candidates = {}
    for row in conn.execute("SELECT task_id,payload_json FROM events WHERE workflow_id=? AND type='TaskSuperseded' ORDER BY id", (workflow_id,)):
        data = _object(row["payload_json"])
        old_id, new_id = data.get("superseded_task_id"), data.get("replacement_task_id")
        if not isinstance(old_id, str) or not isinstance(new_id, str):
            continue
        old, new = tasks.get(old_id), tasks.get(new_id)
        if (old is None or new is None or old_id == new_id or row["task_id"] != new_id
                or old["status"] not in FAILED_TASK_STATES or old["parent_id"] is None
                or old["parent_id"] != new["parent_id"]):
            continue
        candidates.setdefault(old_id, set()).add(new_id)
    links = {old: next(iter(replacements)) for old, replacements in candidates.items() if len(replacements) == 1}
    result = {}
    for task_id, task in tasks.items():
        state, replacement = "normal", None
        if task["status"] in FAILED_TASK_STATES:
            state = "unresolved"
            current, seen = task_id, {task_id}
            while current in links:
                current = links[current]
                if current in seen:
                    break
                seen.add(current)
                successor = tasks[current]
                replacement = current
                if successor["status"] == "COMPLETED":
                    state = "recovered"
                    break
                if successor["status"] not in TERMINAL:
                    state = "recovering"
                    break
            # A cycle, cancellation or failed last replacement is unresolved.
        elif task["status"] == "COMPLETED" and (task["repairs"] or task["retries"]):
            state = "completed_after_recovery"
        elif task["status"] not in TERMINAL:
            attempt_kind = task["next_kind"] or task["attempt_kind"]
            if attempt_kind == "REPAIR":
                state = "repairing"
            elif attempt_kind == "RETRY":
                state = "retrying"
        result[task_id] = {"state": state, "replacement_task_id": replacement}
    return result


def summarize_tests(operations):
    result = {key: 0 for key in ("total", "passed", "failed", "unknown", "running", "tool_failed")}
    result["blackbox_cases"] = {"total": 0, "passed": 0, "failed": 0}
    for operation in operations:
        if operation["tool_name"] in {"run_tests", "run_artifact_cases"}:
            result["total"] += 1
            result[command_outcome(operation)["outcome"]] += 1
            counts = blackbox_counts(operation)
            if counts:
                for key, count in counts.items():
                    result["blackbox_cases"][key] += count
    return result


def blackbox_counts(operation):
    if operation["tool_name"] != "run_artifact_cases" or operation["status"] != "SUCCEEDED":
        return None
    result = _object(operation.get("result_json"))
    total, passed, failed, code = (result.get(key) for key in ("tests_run", "passed", "failed", "exit_code"))
    if (any(type(count) is not int or count < 0 for count in (total, passed, failed))
            or total == 0 or total != passed + failed or type(code) is not int
            or (code == 0) != (failed == 0)):
        return None
    return {"total": total, "passed": passed, "failed": failed}


def acceptance_outcome(payload):
    data = _object(payload) if isinstance(payload, str) else payload
    if not isinstance(data, dict):
        return "unknown", 0
    configured = data.get("configured_criteria")
    if type(configured) is not int or configured < 0:
        return "unknown", 0
    if data.get("status") == "failed":
        return "failed", configured
    if data.get("status") == "passed":
        return ("passed" if configured else "unconfigured"), configured
    return "unknown", configured


def summarize_acceptance(conn, workflow_id):
    result = {key: 0 for key in ("total", "passed", "failed", "unconfigured", "unknown")}
    for row in conn.execute("SELECT payload_json FROM events WHERE workflow_id=? AND type='AcceptanceChecked'", (workflow_id,)):
        outcome, _ = acceptance_outcome(row["payload_json"])
        result["total"] += 1
        result[outcome] += 1
    return result
