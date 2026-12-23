"""One read-authorization predicate for tools, context and final verification."""
from __future__ import annotations

import json


def _ids(raw):
    values = json.loads(raw)
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError('Artifact grants and manifests must be string arrays')
    return values


def artifact_read_allowed(task, artifact):
    """Role ACL intersected with exact workflow/task identity and review manifest.

    Execution-only grants never grant content, publication, acceptance probes or
    inclusion in final artifact_ids. Missing/corrupt identity data fails closed.
    """
    try:
        if (artifact is None or not task['workflow_id'] or not task['owner']
                or artifact['workflow_id'] != task['workflow_id']):
            return False
        own = artifact['task_id'] == task['id'] and artifact['owner'] == task['owner']
        if not own and task['owner'] not in _ids(artifact['grantees_json']):
            return False
        execution = _ids(task.get('input_execution_artifacts_json', '[]'))
        if execution and not own and artifact['id'] not in _ids(task['input_artifacts_json']):
            return False
        return True
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def artifact_execution_allowed(task, artifact):
    """Execution authorization is separately scoped; it never implies read access."""
    try:
        if (artifact is None or not task['workflow_id'] or not task['owner']
                or artifact['workflow_id'] != task['workflow_id']):
            return False
        execution = _ids(task.get('input_execution_artifacts_json', '[]'))
        if execution and artifact['id'] not in execution:
            return False
        return (artifact_read_allowed(task, artifact)
                or task['owner'] in _ids(artifact.get('execution_grantees_json', '[]')))
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
