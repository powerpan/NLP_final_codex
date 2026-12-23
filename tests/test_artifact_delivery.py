"""Delivery inspection must not require a publishing proxy or reveal ungranted data."""
import hashlib
import json
import unittest

from maplatform.domain import AGENTS, PlatformError, Policy, new_id
from maplatform.store import Store
from maplatform.tools import MAX_FILE_BYTES, MemorySandbox, ToolGateway


class ArtifactDeliveryFixture:
    def setUp(self):
        self.store = Store(':memory:')
        self.gateway = ToolGateway(self.store, MemorySandbox(), Policy())
        wf = self.store.create_workflow('review deliveries', owner='planner')
        self.store.route(wf['root_task_id'], 'planner')
        self.parent = self.store.claim(wf['root_task_id'])

    def tearDown(self):
        self.store.close()

    def child(self, owner='coder', kind='WORK'):
        task_id = new_id('task')
        with self.store.tx() as conn:
            self.store._insert_task(conn, task_id, self.parent['workflow_id'], 'delivery', owner, [], [],
                                    parent=self.parent, kind=kind)
        self.store.route(task_id, owner)
        return self.store.claim(task_id)

    async def publish(self, task, content='Actual result', **extra):
        await self.gateway.execute(task, 'write_file', {'path': 'result.md', 'content': content})
        return await self.gateway.execute(task, 'publish_artifact', {'path': 'result.md', 'name': 'result.md', **extra})


class ArtifactDeliveryTests(ArtifactDeliveryFixture, unittest.IsolatedAsyncioTestCase):
    async def test_planner_reads_actual_child_delivery_in_bounded_unicode_pages(self):
        text = '證據\n' * 3000
        artifact = await self.publish(self.child(), text)
        page = await self.gateway.execute(self.parent, 'read_artifact', {
            'artifact_id': artifact['artifact_id'], 'max_chars': 5000})
        self.assertEqual(page['content'], text[:5000])
        self.assertEqual(page['next_offset'], 5000)
        self.assertEqual(page['sha256'], hashlib.sha256(text.encode()).hexdigest())
        tail = await self.gateway.execute(self.parent, 'read_artifact', {
            'artifact_id': artifact['artifact_id'], 'offset': 5000})
        self.assertEqual(page['content'] + tail['content'], text)
        self.assertIsNone(tail['next_offset'])
        event = self.store.one("SELECT * FROM events WHERE type='ARTIFACT_READ' ORDER BY id DESC LIMIT 1")
        self.assertEqual(json.loads(event['payload_json'])['end_offset'], len(text))

    async def test_planner_direct_publication_preserves_verified_lineage(self):
        source = await self.publish(self.child())
        result = await self.gateway.execute(self.parent, 'publish_text_artifact', {
            'name': 'report.md', 'content': '# Review\nActual result.',
            'source_artifact_ids': [source['artifact_id']], 'grantees': ['reviewer']})
        stored = self.store.one('SELECT * FROM artifacts WHERE id=?', (result['artifact_id'],))
        self.assertEqual(bytes(stored['content']).decode(), '# Review\nActual result.')
        event = self.store.one("SELECT * FROM events WHERE type='ARTIFACT_PUBLISHED' ORDER BY id DESC LIMIT 1")
        lineage = json.loads(event['payload_json'])['sources']
        self.assertEqual(lineage[0]['artifact_id'], source['artifact_id'])
        self.assertEqual(lineage[0]['sha256'], source['sha256'])
        evidence = await self.gateway.execute(self.parent, 'read_delivery_evidence', {'artifact_id': result['artifact_id']})
        self.assertEqual(evidence['source_artifacts'], lineage)
        self.assertEqual(self.gateway.sandbox.files.get(self.parent['id'], {}), {})

    async def test_read_and_lineage_cannot_cross_workflow_or_missing_grant(self):
        source = await self.publish(self.child(), 'private', grantees=[])
        for name, args in [('read_artifact', {'artifact_id': source['artifact_id']}),
                           ('publish_text_artifact', {'name':'x', 'content':'x', 'source_artifact_ids':[source['artifact_id']]})]:
            with self.subTest(name=name), self.assertRaises(PlatformError) as exc:
                await self.gateway.execute(self.parent, name, args)
            self.assertEqual(exc.exception.code, 'FORBIDDEN')
        other = self.store.create_workflow('other', owner='planner')
        self.store.route(other['root_task_id'], 'planner')
        foreign = self.store.claim(other['root_task_id'])
        shared = await self.publish(self.child())
        with self.assertRaises(PlatformError) as exc:
            await self.gateway.execute(foreign, 'read_artifact', {'artifact_id':shared['artifact_id']})
        self.assertEqual(exc.exception.code, 'FORBIDDEN')

    async def test_delivery_evidence_does_not_grant_producer_stdout_or_other_artifacts(self):
        child = self.child()
        source = await self.publish(child)
        with self.store.tx() as conn:
            conn.execute('UPDATE tasks SET error=? WHERE id=?', ('SECRET_SOURCE_TRACE',child['id']))
            self.store.event(conn, child['workflow_id'],child['id'],'AcceptanceCommand', {
                'argv':['python','-m','unittest'], 'result':{'exit_code':1,'stderr':'SECRET_SOURCE_TRACE','stdout':'PRIVATE_CODE'}})
            self.store.event(conn, child['workflow_id'],child['id'],'AcceptanceChecked', {
                'status':'failed','configured_criteria':1, 'criteria':[{'index':0,'kind':'command','status':'failed','diagnostic':'SECRET_SOURCE_TRACE',
                                         'expected':'PRIVATE_CODE', 'observed':{'stderr':'PRIVATE_CODE'}}]})
        evidence = await self.gateway.execute(self.parent,'read_delivery_evidence',{'artifact_id':source['artifact_id']})
        encoded = json.dumps(evidence)
        self.assertNotIn('SECRET_SOURCE_TRACE',encoded)
        self.assertNotIn('PRIVATE_CODE',encoded)
        self.assertIn('failed',encoded)

    async def test_delivery_evidence_reports_real_parent_child_and_grandchild_metadata(self):
        child = self.child('researcher')
        task_id = new_id('task')
        with self.store.tx() as conn:
            self.store._insert_task(conn, task_id, self.parent['workflow_id'],
                                    'PRIVATE_GRANDCHILD_GOAL', 'reviewer', [], [], parent=child)
        self.store.route(task_id, 'reviewer')
        grandchild = self.store.claim(task_id)
        for producer, depth, parent_id in ((self.parent, 0, None),
                                          (child, 1, self.parent['id']),
                                          (grandchild, 2, child['id'])):
            artifact = await self.gateway.execute(producer, 'publish_text_artifact', {
                'name':'report.md', 'content':'REPORT_BODY_NOT_PART_OF_METADATA', 'grantees':['planner']})
            evidence = await self.gateway.execute(self.parent, 'read_delivery_evidence', {'artifact_id':artifact['artifact_id']})
            self.assertEqual(evidence['producer'], {
                'status':'RUNNING', 'has_error':False, 'parent_id':parent_id, 'depth':depth, 'kind':'WORK'})
            encoded = json.dumps(evidence)
            self.assertNotIn('PRIVATE_GRANDCHILD_GOAL', encoded)
            self.assertNotIn('REPORT_BODY_NOT_PART_OF_METADATA', encoded)

    async def test_real_acceptance_is_visible_to_planner_without_test_logs(self):
        from maplatform.provider import ScriptedProvider
        from maplatform.runtime import Runtime
        child = self.child()
        artifact = await self.publish(child)
        criteria = [{'kind':'artifact','name':'result.md'},
                    {'kind':'command','argv':['python','-m','unittest'],'min_tests':3}]
        with self.store.tx() as conn:
            conn.execute('UPDATE tasks SET acceptance_json=? WHERE id=?', (json.dumps(criteria),child['id']))
        async def test_run(*args, **kwargs):
            return {'exit_code':0,'stdout':'PRIVATE_IMPLEMENTATION_OUTPUT',
                    'stderr':'Ran 3 tests in 0.001s\n\nOK\n'}
        self.gateway.sandbox.run = test_run
        self.store.verify(child['id'],child['active_attempt_id'],{'summary':'done','artifact_ids':[artifact['artifact_id']]})
        verifying = self.store.one('SELECT * FROM tasks WHERE id=?',(child['id'],))
        await Runtime(self.store, ScriptedProvider([]), self.gateway).verify_task(verifying)
        evidence = await self.gateway.execute(self.parent,'read_delivery_evidence',{'artifact_id':artifact['artifact_id']})
        acceptance = next(c['evidence'] for c in evidence['checks'] if c['type']=='AcceptanceChecked')
        self.assertEqual(evidence['producer']['parent_id'],self.parent['id'])
        self.assertEqual(evidence['producer']['depth'],1)
        self.assertEqual(evidence['producer']['kind'],'WORK')
        self.assertEqual(acceptance['status'],'passed')
        self.assertEqual(acceptance['configured_criteria'],2)
        self.assertEqual(len(acceptance['criteria']),2)
        self.assertEqual(acceptance['criteria'][1]['observed']['tests_run'],3)
        self.assertNotIn('PRIVATE_IMPLEMENTATION_OUTPUT',json.dumps(evidence))

    async def test_read_rejects_corruption_and_invalid_offsets(self):
        source = await self.publish(self.child())
        with self.assertRaises(PlatformError) as exc:
            await self.gateway.execute(self.parent, 'read_artifact', {'artifact_id':source['artifact_id'], 'offset':100})
        self.assertEqual(exc.exception.code, 'INVALID_ARGUMENT')
        with self.store.tx() as conn:
            conn.execute('UPDATE artifacts SET content=? WHERE id=?', (b'changed',source['artifact_id']))
        with self.assertRaises(PlatformError) as exc:
            await self.gateway.execute(self.parent, 'read_artifact', {'artifact_id':source['artifact_id']})
        self.assertEqual(exc.exception.code, 'ARTIFACT_CORRUPT')

    async def test_publish_limit_is_utf8_bytes_and_reply_cannot_publish(self):
        with self.assertRaises(PlatformError) as exc:
            await self.gateway.execute(self.parent, 'publish_text_artifact', {'name':'big','content':'界'*(MAX_FILE_BYTES//3+1)})
        self.assertEqual(exc.exception.code, 'FILE_LIMIT')
        reply = self.child('reviewer', kind='REPLY')
        with self.assertRaises(PlatformError) as exc:
            await self.gateway.execute(reply, 'publish_text_artifact', {'name':'x','content':'x'})
        self.assertEqual(exc.exception.code, 'FORBIDDEN')
        names = {s['function']['name'] for s in self.gateway.schemas(AGENTS['planner'])}
        self.assertTrue({'read_artifact','publish_text_artifact'} <= names)


if __name__ == '__main__':
    unittest.main()
