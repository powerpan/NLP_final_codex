import json
import tempfile
import unittest
from pathlib import Path
from maplatform.domain import Policy, PlatformError, dumps
from maplatform.provider import ScriptedProvider
from maplatform.runtime import Runtime
from maplatform.store import Store
from maplatform.tools import ToolGateway, MemorySandbox
from maplatform.demo import tool


def final():
    return {'role':'assistant','content':dumps({'summary':'verified delivery','artifact_ids':[]})}

class RepairEfficiencyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(Path(self.tmp.name)/'t.sqlite')
        self.policy=Policy();self.gateway=ToolGateway(self.store,MemorySandbox(),self.policy)
        self.wf=self.store.create_workflow('bounded work',policy=self.policy)

    def tearDown(self):
        self.store.close();self.tmp.cleanup()

    async def test_truncation_resumes_same_task_without_replaying_successful_tools(self):
        count=0
        def script(messages,tools,**kw):
            nonlocal count
            count+=1
            if count==1:
                return {'role':'assistant','content':'','tool_calls':[tool('saved','remember',{'text':'evidence'})]}
            if count==2:raise PlatformError('PROVIDER_TRUNCATED','limit')
            self.assertTrue(any('PROVIDER_TRUNCATED' in m.get('content','') for m in messages))
            return final()
        await Runtime(self.store,ScriptedProvider(script),self.gateway).run_until_idle(max_seconds=3)
        task=self.store.one('SELECT * FROM tasks WHERE id=?',(self.wf['root_task_id'],))
        self.assertEqual(task['status'],'COMPLETED')
        self.assertEqual(task['retries'],1)
        self.assertEqual(self.store.one('SELECT count(*) n FROM operations')['n'],1)
        self.assertEqual(self.store.one('SELECT count(*) n FROM tasks')['n'],1)

    async def test_format_repair_is_standalone_and_does_not_resend_prior_tool_payloads(self):
        self.store.route(self.wf['root_task_id'],'planner');task=self.store.claim(self.wf['root_task_id'])
        provider=ScriptedProvider([final()]);runtime=Runtime(self.store,provider,self.gateway)
        messages=[{'role':'system','content':'old rules'}, {'role':'user','content':'old context '+('x'*30000)},
                  {'role':'assistant','content':'Here is the result: '+final()['content'],'reasoning_content':'private previous reasoning'},
                  {'role':'user','content':'Verification feedback: FINAL_FORMAT_INVALID: JSON only'}]
        await runtime.call_model(task,messages,[],'FINAL_REPAIR')
        sent=provider.calls[0]['messages']
        self.assertLess(len(dumps(sent)),6000)
        self.assertIn('verified delivery',dumps(sent))
        self.assertNotIn('old context',dumps(sent))
        self.assertNotIn('private previous reasoning',dumps(sent))
        self.assertEqual(messages[2]['reasoning_content'],'private previous reasoning')

class FormatProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_format_repair_disables_reasoning_in_both_transports(self):
        from maplatform.provider import DeepSeekProvider
        payloads=[]
        body=json.dumps({'choices':[{'message':final(),'finish_reason':'stop'}]}).encode()
        def transport(url,payload,headers,timeout,limit):
            payloads.append(json.loads(payload));return 200,body
        async def stream(url,payload,headers,timeout,limit):
            payloads.append(json.loads(payload))
            yield 200,('data: '+json.dumps({'choices':[{'index':0,'delta':{'content':final()['content']},'finish_reason':'stop'}]})+'\n\ndata: [DONE]\n\n').encode()
        p=DeepSeekProvider('fixture','fixture',thinking=True,transport=transport,stream_transport=stream)
        for method in (p.complete,p.stream_complete):
            await method([{'role':'user','content':'Return JSON.'}],[],task={},purpose='FINAL_REPAIR')
            self.assertEqual(payloads[-1]['thinking'],{'type':'disabled'})
            self.assertNotIn('reasoning_effort',payloads[-1])
            await method([{'role':'user','content':'Return JSON.'}],[],task={},purpose='AGENT')
            self.assertEqual(payloads[-1]['thinking'],{'type':'enabled'})
