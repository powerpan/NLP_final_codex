"""An explicit reread must recover page content after history pressure relief."""
import json
from pathlib import Path
import tempfile
import unittest

from maplatform.demo import tool
from maplatform.domain import Policy, dumps
from maplatform.provider import ScriptedProvider
from maplatform.runtime import Runtime
from maplatform.store import Store
from maplatform.tools import MemorySandbox, ToolGateway


class SavedPageProvider:
    cache_identity = "web-reread-fixture-v1"
    max_results = 50

    def __init__(self):
        self.fetch_calls = 0
        self.content = "".join(f"page-{index}-" + str(index) * (6000 - len(f"page-{index}-")) for index in range(7))

    async def fetch(self, url):
        self.fetch_calls += 1
        return {"url": url, "title": "Saved evidence", "content": self.content, "truncated": False,
                "content_bytes": len(self.content), "returned_content_bytes": len(self.content)}


class WebRereadProjectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_reread_retains_body_after_original_view_is_compacted(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "reread.sqlite")
            try:
                policy = Policy(max_context_chars=38000)
                web = SavedPageProvider()
                gateway = ToolGateway(store, MemorySandbox(), policy, search=web)
                workflow = store.create_workflow("Inspect saved evidence", owner="researcher", policy=policy)
                step = 0

                def script(messages, tools, **kwargs):
                    nonlocal step
                    step += 1
                    if step == 1:
                        call = tool("fetch", "fetch_web", {"url": "https://example.com/evidence"})
                    elif step <= 8:
                        operation = store.one("SELECT id FROM operations WHERE tool_name='fetch_web'")["id"]
                        index = step - 2
                        call = tool("reread-first" if step == 8 else f"page-{index}", "read_web_result",
                                    {"operation_id": operation, "offset": 0 if step == 8 else index * 6000, "max_chars": 6000})
                    else:
                        return {"role": "assistant", "content": dumps({"summary": "Evidence inspected", "artifact_ids": []})}
                    return {"role": "assistant", "content": "", "reasoning_content": "fixture reasoning",
                            "tool_calls": [call]}

                provider = ScriptedProvider(script)
                await Runtime(store, provider, gateway, policy).run_until_idle(workflow_ids=[workflow["id"]], max_seconds=4)
                task = store.one("SELECT * FROM tasks WHERE id=?", (workflow["root_task_id"],))
                self.assertEqual(task["status"], "COMPLETED")
                self.assertEqual(web.fetch_calls, 1, "Rereading must use saved evidence, not refetch the web")
                last_request = provider.calls[-1]
                views = {message["tool_call_id"]: json.loads(message["content"])
                         for message in last_request["messages"] if message["role"] == "tool"}
                self.assertNotIn("content", views["page-0"], "Pressure relief should still compact old page bodies")
                self.assertEqual(views["reread-first"].get("content"), web.content[:6000],
                                 "The explicit reread became a pointer to an older view whose body was also removed")
                self.assertLessEqual(len(dumps({"messages": last_request["messages"], "tools": last_request["tools"]})), policy.max_context_chars)
                proposal_ids = [call["id"] for message in last_request["messages"] for call in message.get("tool_calls", [])]
                self.assertEqual(proposal_ids, list(views), "Projection must preserve tool proposal/result pairing")
                persisted = store.snapshot(task["id"])
                saved_views = {message["tool_call_id"]: json.loads(message["content"])
                               for message in persisted if message["role"] == "tool"}
                self.assertEqual(saved_views["page-0"]["content"], web.content[:6000])
                self.assertEqual(saved_views["reread-first"]["content"], web.content[:6000])
            finally:
                store.close()
