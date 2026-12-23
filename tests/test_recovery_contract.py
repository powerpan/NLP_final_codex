import json
import tempfile
import unittest
from pathlib import Path
from maplatform.store import Store
from maplatform.domain import Policy, PlatformError


class RecoveryContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'test.sqlite')
        self.policy = Policy()
        wf = self.store.create_workflow('root', policy=self.policy)
        self.store.route(wf['root_task_id'], 'planner')
        self.parent = self.store.claim(wf['root_task_id'])

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def delegate(self, key, **extra):
        wait = self.store.defer(self.parent['id'], self.parent['active_attempt_id'], key, 'CHILD_TASK',
            {'goal': 'bounded work', 'target_agent': 'researcher', 'required_capabilities': [],
             'acceptance': [{'kind': 'nonempty'}], **extra}, self.policy)
        result = json.loads(wait['result_json'] or '{}')
        if 'error' in result:
            raise PlatformError(result['error']['code'], result['error']['message'])
        return wait

    def test_explicit_replacement_preserves_failed_task_and_links_new_work(self):
        first = self.delegate('first')['ref_id']
        self.store.fail(first, 'PROVIDER_TRUNCATED')
        second = self.delegate('second', supersedes_task_id=first)['ref_id']
        row = self.store.one("SELECT payload_json FROM events WHERE task_id=? AND type='TaskSuperseded'", (second,))
        self.assertIsNotNone(row)
        self.assertEqual(json.loads(row['payload_json']), {'superseded_task_id': first, 'replacement_task_id': second})
        self.assertEqual(self.store.one('SELECT status FROM tasks WHERE id=?', (first,))['status'], 'FAILED')
        with self.assertRaises(PlatformError):
            self.delegate('duplicate', supersedes_task_id=first)

    def test_cannot_replace_active_or_foreign_task(self):
        first = self.delegate('first')['ref_id']
        with self.assertRaises(PlatformError):
            self.delegate('active', supersedes_task_id=first)
        other = self.store.create_workflow('other')
        self.store.fail(other['root_task_id'], 'ERROR')
        with self.assertRaises(PlatformError):
            self.delegate('foreign', supersedes_task_id=other['root_task_id'])

    def test_execution_grant_does_not_allow_read_delegation(self):
        with self.store.tx() as c:
            c.execute("INSERT INTO artifacts(id,workflow_id,task_id,owner,name,sha256,media_type,content,grantees_json,created,execution_grantees_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ('source',self.parent['workflow_id'],self.parent['id'],'planner','candidate.py','hash','text/plain',b'def f(): return 1','[]',0,'["reviewer"]'))
        child = self.delegate('execute', target_agent='reviewer', input_execution_artifact_ids=['source'])['ref_id']
        self.store.route(child,'reviewer')
        task = self.store.one('SELECT * FROM tasks WHERE id=?',(child,))
        self.assertEqual(json.loads(task['input_execution_artifacts_json']),['source'])
        self.assertEqual(json.loads(task['input_artifacts_json']),[])
        with self.assertRaises(PlatformError):
            self.delegate('read',target_agent='reviewer',input_artifact_ids=['source'])
