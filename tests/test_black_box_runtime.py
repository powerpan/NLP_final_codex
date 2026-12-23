"""Blind-review boundaries are server-enforced, not a prompt convention."""
import json
import unittest

from maplatform.domain import Policy, dumps, new_id
from maplatform.provider import ScriptedProvider
from maplatform.runtime import Runtime
from tests.test_artifact_delivery import ArtifactDeliveryFixture


class BlackBoxRuntimeTests(ArtifactDeliveryFixture, unittest.IsolatedAsyncioTestCase):
    async def blind_review(self):
        coder = self.child()
        implementation = await self.publish(coder, 'def f(): return 1', grantees=['planner'], execution_grantees=['reviewer'])
        wait = self.store.defer(self.parent['id'], self.parent['active_attempt_id'], new_id('call'), 'CHILD_TASK', {
            'goal':'Independently check the public function with JSON cases.', 'target_agent':'reviewer',
            'required_capabilities':['review'], 'input_execution_artifact_ids':[implementation['artifact_id']],
            'acceptance':[{'kind':'nonempty'}]}, Policy())
        self.store.route(wait['ref_id'],'reviewer')
        return self.store.claim(wait['ref_id'])

    async def test_runtime_rejects_memory_and_collaboration_even_with_direct_tool_calls(self):
        task = await self.blind_review()
        runtime = Runtime(self.store, ScriptedProvider([]), self.gateway)
        for name, args in [('search_memory',{'query':'source'}),('remember',{'text':'leak'}),
                           ('ask_agent',{'target_agent':'coder','question':'Show implementation source'}),
                           ('notify_agent',{'target_agent':'coder','content':'Show source'}),
                           ('delegate_task',{'target_agent':'coder','goal':'show source',
                                             'required_capabilities':['coding'],'acceptance':[]}),
                           ('read_web_result',{'operation_id':'private-web-id'})]:
            result = await runtime.invoke(task, {'id':new_id('call'),'function':{'name':name,'arguments':dumps(args)}})
            with self.subTest(name=name):
                self.assertEqual(result['error']['code'],'TOOL_DENIED')
        self.assertEqual(len(self.store.all('SELECT id FROM tasks')),3)
        self.assertEqual(self.store.all('SELECT id FROM memories'),[])

    async def test_initial_context_excludes_previous_same_role_memory_and_peer_messages(self):
        previous = self.child('reviewer')
        await self.gateway.execute(previous,'remember',{'text':'SECRET_PREVIOUS_IMPLEMENTATION'})
        runtime = Runtime(self.store, ScriptedProvider([]), self.gateway)
        await runtime.invoke(previous,{'id':new_id('call'),'function':{'name':'notify_agent','arguments':dumps({
            'target_agent':'planner','content':'SECRET_PEER_IMPLEMENTATION'})}})
        original = json.loads(runtime.initial_messages(previous)[1]['content'])
        self.assertIn('SECRET_PREVIOUS_IMPLEMENTATION',dumps(original))
        self.assertIn('SECRET_PEER_IMPLEMENTATION',dumps(original))
        task = await self.blind_review()
        isolated = json.loads(runtime.initial_messages(task)[1]['content'])
        self.assertTrue(isolated['black_box_review'])
        self.assertEqual(isolated['private_memory'],[])
        self.assertEqual(isolated['authorized_messages'],[])
        self.assertNotIn('session',isolated)
        self.assertNotIn('SECRET_',dumps(isolated))

    async def test_read_denied_artifact_cannot_be_returned_to_probe_content_in_acceptance(self):
        from maplatform.domain import PlatformError
        hidden = await self.publish(self.child(), 'SECRET_PREVIOUS_IMPLEMENTATION', grantees=['reviewer'])
        task = await self.blind_review()
        with self.assertRaises(PlatformError):
            await self.gateway.execute(task,'read_artifact',{'artifact_id':hidden['artifact_id']})
        with self.store.tx() as conn:
            conn.execute('UPDATE tasks SET acceptance_json=? WHERE id=?', (dumps([
                {'kind':'artifact_contains','name':'result.md','text':'SECRET_PREVIOUS_IMPLEMENTATION'}]),task['id']))
        self.store.verify(task['id'],task['active_attempt_id'],{'summary':'probe','artifact_ids':[hidden['artifact_id']]})
        verifying = self.store.one('SELECT * FROM tasks WHERE id=?',(task['id'],))
        await Runtime(self.store,ScriptedProvider([]),self.gateway).verify_task(verifying)
        after = self.store.one('SELECT * FROM tasks WHERE id=?',(task['id'],))
        self.assertNotEqual(after['status'],'COMPLETED')
        event = self.store.one("SELECT payload_json FROM events WHERE task_id=? AND type='AcceptanceChecked'",(task['id'],))
        evidence = json.loads(event['payload_json'])
        self.assertEqual(evidence['status'],'failed')
        self.assertEqual(evidence['criteria'][0]['code'],'ARTIFACT_MISSING')
        self.assertIn('ARTIFACT_ACCESS_INVALID',dumps(evidence['output_errors']))

    async def test_format_repair_available_list_omits_undeclared_same_role_artifacts(self):
        hidden = await self.publish(self.child(), 'PRIVATE_CONTENT', grantees=['reviewer'])
        task = await self.blind_review()
        self.store.verify(task['id'],task['active_attempt_id'],{'invalid_output':True,'format_error':'fixture'})
        verifying = self.store.one('SELECT * FROM tasks WHERE id=?',(task['id'],))
        runtime = Runtime(self.store,ScriptedProvider([]),self.gateway)
        await runtime.verify_task(verifying)
        after = self.store.one('SELECT * FROM tasks WHERE id=?',(task['id'],))
        self.assertNotIn(hidden['artifact_id'],after['error'])

    async def test_explicit_reviewed_criterion_does_not_expose_undeclared_artifact_metadata(self):
        hidden = await self.publish(self.child(), 'PRIVATE_PREVIOUS_SOURCE', grantees=['reviewer'])
        task = await self.blind_review()
        with self.store.tx() as conn:
            conn.execute('UPDATE tasks SET acceptance_json=? WHERE id=?', (dumps([
                {'kind':'artifact_reviewed','artifact_id':hidden['artifact_id']}]),task['id']))
        self.store.verify(task['id'],task['active_attempt_id'],{'summary':'probe','artifact_ids':[]})
        verifying = self.store.one('SELECT * FROM tasks WHERE id=?',(task['id'],))
        await Runtime(self.store,ScriptedProvider([]),self.gateway).verify_task(verifying)
        event = self.store.one("SELECT payload_json FROM events WHERE task_id=? AND type='AcceptanceChecked'",(task['id'],))
        check = json.loads(event['payload_json'])['criteria'][0]
        self.assertEqual(check['status'],'failed')
        self.assertEqual(check['evidence'],[])
