"""Execution-only delivery contracts; Docker adapter tests never run task code on host."""
import json
import unittest

from maplatform.artifact_cases import parse_cases, verdicts
from maplatform.domain import PlatformError
from maplatform.tools import DockerSandbox
from tests import test_artifact_delivery as delivery_tests


class CaseValidationTests(unittest.TestCase):
    def test_empty_ambiguous_nonfinite_and_duplicate_cases_fail(self):
        for value in ('[]', '[{"expected":1,"expected":2}]', '[{"expected":NaN}]',
                      '[{"expected":1,"expected_error":"ValueError"}]', '[{"args":{},"expected":1}]'):
            with self.subTest(value=value), self.assertRaises(PlatformError):
                parse_cases(value)

    def test_values_errors_and_types_are_compared_without_disclosing_actual_values(self):
        cases = parse_cases('[{"expected":1},{"expected_error":"ValueError"},{"expected":false}]')
        result = verdicts(cases, [{'value':'SECRET_IMPLEMENTATION'}, {'raised':'ValueError'}, {'value':0}])
        self.assertEqual([x['passed'] for x in result], [False, True, False])
        self.assertNotIn('SECRET_IMPLEMENTATION', json.dumps(result))


class BlackBoxToolTests(delivery_tests.ArtifactDeliveryFixture, unittest.IsolatedAsyncioTestCase):
    async def test_execution_only_can_test_but_cannot_read_import_or_republish_source(self):
        coder, reviewer = self.child(), self.child('reviewer')
        implementation = await self.publish(coder, 'def normalize(value): return value.strip()',
                                            grantees=['planner'], execution_grantees=['reviewer'])
        cases = await self.gateway.execute(reviewer, 'publish_text_artifact', {
            'name':'cases.json', 'content':'[{"args":[" x "],"expected":"x"},{"args":[null],"expected_error":"AttributeError"}]'})
        observed = {}
        async def fake_runner(task, source, function, inputs, timeout=20):
            observed.update(task=task, source=source, function=function, inputs=inputs)
            return [{'value':'x'}, {'raised':'AttributeError'}]
        self.gateway.sandbox.artifact_cases = fake_runner
        result = await self.gateway.execute(reviewer, 'run_artifact_cases', {
            'artifact_id':implementation['artifact_id'], 'cases_artifact_id':cases['artifact_id'], 'function':'normalize'})
        self.assertEqual((result['tests_run'],result['passed'],result['failed'],result['exit_code']), (2,2,0,0))
        self.assertEqual(observed['inputs'], [{'args':[' x '], 'kwargs':{}}, {'args':[None], 'kwargs':{}}])
        self.assertNotIn('expected', json.dumps(observed['inputs']))
        self.assertEqual(await self.gateway.sandbox.list(reviewer), [])
        self.assertNotIn('source', result)
        metadata = await self.gateway.execute(reviewer,'read_delivery_evidence',{'artifact_id':implementation['artifact_id']})
        self.assertEqual(metadata['sha256'],implementation['sha256'])
        self.assertNotIn('def normalize', json.dumps(metadata))
        event = self.store.one("SELECT payload_json FROM events WHERE type='ARTIFACT_CASES_CHECKED'")
        self.assertEqual(json.loads(event['payload_json'])['sha256'],implementation['sha256'])
        for name, args in [('read_artifact', {'artifact_id':implementation['artifact_id']}),
                           ('import_artifact', {'artifact_id':implementation['artifact_id'],'path':'source.py'}),
                           ('publish_text_artifact', {'name':'copy','content':'x','source_artifact_ids':[implementation['artifact_id']]})]:
            with self.subTest(name=name), self.assertRaises(PlatformError) as exc:
                await self.gateway.execute(reviewer, name, args)
            self.assertEqual(exc.exception.code,'FORBIDDEN')

    async def test_execution_requires_explicit_grant_and_cases_read_access(self):
        coder, reviewer = self.child(), self.child('reviewer')
        implementation = await self.publish(coder, 'def f(): return 1', grantees=[])
        cases = await self.gateway.execute(reviewer, 'publish_text_artifact', {'name':'cases.json','content':'[{"expected":1}]'})
        with self.assertRaises(PlatformError) as exc:
            await self.gateway.execute(reviewer, 'run_artifact_cases', {
                'artifact_id':implementation['artifact_id'], 'cases_artifact_id':cases['artifact_id'], 'function':'f'})
        self.assertEqual(exc.exception.code,'FORBIDDEN')
        granted = await self.publish(coder,'def f(): return 1',grantees=[],execution_grantees=['reviewer'])
        private_cases = await self.gateway.execute(coder, 'publish_text_artifact', {'name':'cases.json','content':'[{"expected":1}]','grantees':[]})
        with self.assertRaises(PlatformError) as exc:
            await self.gateway.execute(reviewer, 'run_artifact_cases', {
                'artifact_id':granted['artifact_id'], 'cases_artifact_id':private_cases['artifact_id'], 'function':'f'})
        self.assertEqual(exc.exception.code,'FORBIDDEN')

    async def test_server_verification_path_is_separate_and_cancellation_cannot_record_pass(self):
        reviewer = self.child('reviewer')
        implementation = await self.publish(self.child(), 'def f(): return 1', grantees=[], execution_grantees=['reviewer'])
        cases = await self.gateway.execute(reviewer, 'publish_text_artifact', {'name':'cases.json','content':'[{"expected":1}]'})
        arguments = {'artifact_id':implementation['artifact_id'], 'cases_artifact_id':cases['artifact_id'], 'function':'f'}
        self.store.verify(reviewer['id'], reviewer['active_attempt_id'], {'summary':'ready','artifact_ids':[cases['artifact_id']]})
        with self.assertRaises(PlatformError):
            await self.gateway.execute(reviewer,'run_artifact_cases',arguments)
        async def success(*args, **kwargs):
            return [{'value':1}]
        self.gateway.sandbox.artifact_cases = success
        result = await self.gateway.verify_artifact_cases(reviewer, arguments)
        self.assertEqual(result['passed'],1)
        async def cancel(*args, **kwargs):
            self.store.fail(reviewer['id'],'cancelled during verification', status='CANCELLED')
            return [{'value':1}]
        self.gateway.sandbox.artifact_cases = cancel
        with self.assertRaises(PlatformError) as exc:
            await self.gateway.verify_artifact_cases(reviewer,arguments)
        self.assertEqual(exc.exception.code,'STALE_VERIFICATION')
        self.assertEqual(len(self.store.all("SELECT id FROM events WHERE type='ARTIFACT_CASES_CHECKED'")),1)

    async def test_black_box_task_manifest_intersects_role_grants(self):
        coder, reviewer = self.child(), self.child('reviewer')
        implementation = await self.publish(coder,'def f(): return 1',grantees=['planner'],execution_grantees=['reviewer'])
        unrelated = await self.publish(coder,'private previous review source',grantees=['reviewer'])
        extra_implementation = await self.publish(coder,'def f(): return 2',grantees=[],execution_grantees=['reviewer'])
        specification = await self.publish(coder,'public specification',grantees=['reviewer'])
        with self.store.tx() as conn:
            conn.execute('UPDATE tasks SET input_execution_artifacts_json=?,input_artifacts_json=? WHERE id=?',
                         (json.dumps([implementation['artifact_id']]),json.dumps([specification['artifact_id']]),reviewer['id']))
        cases = await self.gateway.execute(reviewer,'publish_text_artifact',{'name':'cases.json','content':'[{"expected":1}]'})
        for name, args in [('read_artifact',{'artifact_id':unrelated['artifact_id']}),
                           ('read_delivery_evidence',{'artifact_id':unrelated['artifact_id']}),
                           ('import_artifact',{'artifact_id':unrelated['artifact_id'],'path':'source.py'}),
                           ('run_artifact_cases',{'artifact_id':extra_implementation['artifact_id'],
                                                 'cases_artifact_id':cases['artifact_id'],'function':'f'})]:
            with self.subTest(name=name), self.assertRaises(PlatformError) as exc:
                await self.gateway.execute(reviewer,name,args)
            self.assertEqual(exc.exception.code,'FORBIDDEN')
        result = await self.gateway.execute(reviewer,'read_artifact',{'artifact_id':specification['artifact_id']})
        self.assertEqual(result['content'],'public specification')
        result = await self.gateway.execute(reviewer,'read_artifact',{'artifact_id':cases['artifact_id']})
        self.assertEqual(result['content'],'[{"expected":1}]')
        result = await self.gateway.execute(reviewer,'read_delivery_evidence',{'artifact_id':implementation['artifact_id']})
        self.assertEqual(result['sha256'],implementation['sha256'])

    async def test_memory_sandbox_never_claims_execution_success(self):
        reviewer = self.child('reviewer')
        implementation = await self.publish(self.child(), 'def f(): return 1', grantees=[], execution_grantees=['reviewer'])
        cases = await self.gateway.execute(reviewer, 'publish_text_artifact', {'name':'cases.json','content':'[{"expected":1}]'})
        with self.assertRaises(PlatformError) as exc:
            await self.gateway.execute(reviewer,'run_artifact_cases', {
                'artifact_id':implementation['artifact_id'], 'cases_artifact_id':cases['artifact_id'], 'function':'f'})
        self.assertEqual(exc.exception.code,'EXECUTION_UNAVAILABLE')
        self.assertIsNone(self.store.one("SELECT id FROM events WHERE type='ARTIFACT_CASES_CHECKED'"))


class EphemeralDockerTests(unittest.IsolatedAsyncioTestCase):
    async def test_black_box_uses_fresh_no_volume_container_and_always_cleans_up(self):
        class RecordingDocker(DockerSandbox):
            def __init__(self):
                super().__init__()
                self.calls = []
            async def _docker(self, args, **kwargs):
                self.calls.append((args, kwargs))
                return {'exit_code':0, 'stdout':'[{"value":1}]' if args[0]=='run' else '', 'stderr':''}
        docker = RecordingDocker()
        result = await docker.artifact_cases({'id':'reviewer'}, 'def f(): return 1', 'f', [{'args':[], 'kwargs':{}}])
        self.assertEqual(result,[{'value':1}])
        run, options = docker.calls[0]
        self.assertIn('--network',run)
        self.assertIn('none',run)
        self.assertIn('--read-only',run)
        self.assertNotIn('--mount',run)
        self.assertNotIn('def f(): return 1',run)
        self.assertEqual(json.loads(options['stdin'])['source'],'def f(): return 1')
        self.assertEqual(docker.calls[-1][0][:2],['rm','--force'])
        self.assertEqual(docker._active,set())
        self.assertEqual(docker._volumes,set())


if __name__ == '__main__':
    unittest.main()
