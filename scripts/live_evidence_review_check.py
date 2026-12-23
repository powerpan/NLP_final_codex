"""Paid, bounded follow-up: review prior real evidence without new web requests."""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from maplatform.__main__ import ProcessLock
from maplatform.domain import Policy, dumps, new_id
from maplatform.evaluation import _token_usage
from maplatform.provider import DeepSeekProvider
from maplatform.runtime import Runtime
from maplatform.store import Store
from maplatform.tools import MemorySandbox, ToolGateway
from scripts.live_collaboration_check import read_key


def inputs(source):
    conn = sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    try:
        search = dict(conn.execute("SELECT * FROM operations WHERE tool_name='search_web' AND status='SUCCEEDED'").fetchone())
        artifacts = [dict(row) for row in conn.execute('SELECT * FROM artifacts ORDER BY created')]
        by_name = {row['name']: row for row in artifacts}
        cases = json.loads(bytes(by_name['adversarial_cases.json']['content']))
        case_inputs = [dumps({'args': case.get('args', []), 'kwargs': case.get('kwargs', {})}) for case in cases]
        tasks = [dict(row) for row in conn.execute('SELECT id,parent_id,owner,depth FROM tasks')]
        facts = {'provenance': 'Prior real integration run; imported read-only for this focused review. No fresh web request.',
                 'original_workflow_id': search['workflow_id'], 'task_tree': tasks,
                 'blackbox_task_id': by_name['blackbox-review.json']['task_id'],
                 'blackbox_case_executions': len(cases), 'blackbox_distinct_inputs': len(set(case_inputs))}
        return search, by_name, facts
    finally:
        conn.close()


async def run(args):
    directory = Path(args.run_dir).resolve()
    directory.mkdir(parents=True, mode=0o700, exist_ok=False)
    search, artifacts, facts = inputs(Path(args.source_db))
    policy = Policy(max_calls=12, max_tasks=1, max_web_requests=0, max_output_tokens=16384,
                    max_context_chars=120000, deadline_seconds=240)
    provider = DeepSeekProvider(api_key=read_key(), model='deepseek-flash', thinking=True,
                                reasoning_effort='low', max_output_tokens=16384, timeout=180)
    report = {'status': 'RUNNING', 'started_at': datetime.now(timezone.utc).isoformat(), 'scope': 'Focused paid evidence review over imported real records; no new web requests.'}
    root = Path(__file__).resolve().parents[1]
    report['source_sha256'] = {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
                             for path in sorted((root / 'maplatform').glob('*.py')) + [Path(__file__).resolve()]}
    db = directory / 'review.sqlite'
    with ProcessLock(db):
        store = Store(db)
        try:
            goal = ('Review the imported run reports against the original contract, authoritative-records.json and saved web operation '
                    + search['id'] + '. Do not trust report prose as execution evidence. Read the input artifacts completely. '
                    'Read exactly the first 6000 characters of this saved search with read_web_result; use its returned metadata '
                    'to distinguish current-page coverage from saved-result completeness. No new web requests or delegation. '
                    'Publish evidence-review.json containing source_result_count (integer), stored_result_truncated (boolean), '
                    'page_has_more_saved_text (boolean), blackbox_depth (integer), grandchild_exists (boolean), '
                    'blackbox_executed_cases (integer), blackbox_distinct_inputs (integer), '
                    'missing_fields_checked_before_status (boolean), unrelated_tools_checked_before_status (boolean), '
                    'and corrections (array of concise explanations with evidence references). '
                    'Use actual metadata and contract statements; do not guess values. If reports are wrong, correct them. '
                    'Final artifact_ids returns this published JSON only; summary states validation limits.')
            wf = store.create_workflow(goal, policy=policy, owner='planner')
            task_id = wf['root_task_id']
            input_ids = []
            docs = [(name, bytes(artifacts[name]['content'])) for name in
                    ('contract-spec.md', 'spec-review.json', 'reliability-report.md')]
            docs.append(('authoritative-records.json', dumps(facts).encode()))
            with store.tx() as conn:
                for name, content in docs:
                    aid = new_id('artifact'); input_ids.append(aid)
                    conn.execute('INSERT INTO artifacts(id,workflow_id,task_id,owner,name,sha256,media_type,content,grantees_json,created) VALUES(?,?,?,?,?,?,?,?,?,?)',
                        (aid, wf['id'], task_id, 'planner', name, hashlib.sha256(content).hexdigest(), 'text/plain', content, '[]', search['created']))
                criteria = [{'kind': 'artifact', 'name': 'evidence-review.json'}] + [{'kind': 'artifact_reviewed', 'artifact_id': aid} for aid in input_ids]
                conn.execute('UPDATE tasks SET input_artifacts_json=?,acceptance_json=? WHERE id=?', (dumps(input_ids), dumps(criteria), task_id))
                copied = dict(search); copied.update(workflow_id=wf['id'], task_id=task_id, call_key=task_id + ':imported-search')
                # Preserve the prior real provider observation; this is a replay
                # fixture, not a newly executed network operation.
                columns = list(copied)
                conn.execute('INSERT INTO operations(' + ','.join(columns) + ') VALUES(' + ','.join('?' for _ in columns) + ')', [copied[k] for k in columns])
                store.event(conn, wf['id'], task_id, 'EvidenceReplayImported', {'original_workflow_id': search['workflow_id'], 'original_operation_id': search['id']})
            print(dumps({'workflow_id': wf['id'], 'scope': report['scope']}), flush=True)
            gateway = ToolGateway(store, MemorySandbox(), policy)
            await Runtime(store, provider, gateway, policy).run_until_idle(workflow_ids=[wf['id']], max_seconds=240)
            task = store.one('SELECT * FROM tasks WHERE id=?', (task_id,))
            result = json.loads(task['result_json'] or '{}')
            published = store.all("SELECT * FROM artifacts WHERE workflow_id=? AND name='evidence-review.json'", (wf['id'],))
            returned = [a for a in published if a['id'] in result.get('artifact_ids', [])]
            actual = json.loads(bytes(returned[0]['content'])) if len(returned) == 1 else {}
            expected = {'source_result_count': len(json.loads(search['result_json'])['results']), 'stored_result_truncated': False,
                        'page_has_more_saved_text': True, 'blackbox_depth': 1, 'grandchild_exists': True,
                        'blackbox_executed_cases': facts['blackbox_case_executions'], 'blackbox_distinct_inputs': facts['blackbox_distinct_inputs'],
                        'missing_fields_checked_before_status': True, 'unrelated_tools_checked_before_status': True}
            checks = {key: type(actual.get(key)) is type(value) and actual.get(key) == value for key, value in expected.items()}
            checks['task_completed'] = task['status'] == 'COMPLETED'
            checks['no_new_web_requests'] = store.one("SELECT count(*) n FROM operations WHERE workflow_id=? AND tool_name IN ('search_web','fetch_web') AND id!=?", (wf['id'], search['id']))['n'] == 0
            report.update(status='PASS' if all(checks.values()) else 'FAIL', checks=checks, verdict=actual,
                          workflow_id=wf['id'], token_usage=_token_usage(store.all('SELECT usage_json FROM llm_calls')),
                          database_integrity=store.one('PRAGMA integrity_check')['integrity_check'])
        finally:
            store.close()
            report['ended_at'] = datetime.now(timezone.utc).isoformat()
            (directory / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(dumps({key: report[key] for key in ('status', 'checks', 'token_usage')}), flush=True)
    return 0 if report['status'] == 'PASS' else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-db', required=True)
    parser.add_argument('--run-dir', required=True)
    raise SystemExit(asyncio.run(run(parser.parse_args())))
