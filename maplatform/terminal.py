"""Interactive presentation over the durable scheduler; no model-owned UI state.

The controller also runs without a TTY/dependencies for accessibility and tests.
Only accepted public results become session history. Live drafts are ephemeral.
"""
from __future__ import annotations

import asyncio
from collections import deque
import contextlib
import io
import json
import os
import re
import signal
import stat
import sys
import time

from .domain import AGENTS, TERMINAL, PlatformError, Policy
from .runtime import Runtime
from .sessions import SessionService
from .execution import acceptance_outcome, blackbox_counts, command_outcome, task_execution_states
from .accounting import summarize_usage
from .terminal_markdown import safe_text, render_markdown, clip_fragments


def summary_draft(raw):
    """Decode only the public summary string, including incomplete JSON escapes.

    This is a display preview, never a completion validator or a tool parser.
    """
    match = re.search(r'"summary"\s*:\s*"', raw)
    if not match:
        return ""
    start, escaped, end = match.end(), False, len(raw)
    for i in range(start, len(raw)):
        c = raw[i]
        if escaped:
            escaped = False
        elif c == "\\":
            escaped = True
        elif c == '"':
            end = i
            break
    body = raw[start:end]
    # At most a surrogate pair escape can be incomplete at the chunk boundary.
    for trim in range(min(12, len(body)) + 1):
        try:
            value = json.loads('"' + (body[:-trim] if trim else body) + '"')
            return safe_text(value)
        except (ValueError, UnicodeError):
            continue
    return ""


def lifecycle_text(status):
    return "流程結束（COMPLETED）" if status == "COMPLETED" else status


def failure_counts_text(tasks):
    historical = tasks["failed"] + tasks["timed_out"]
    return (f"歷史任務失敗／逾時 {historical}（已替代恢復 {tasks.get('recovered_failures', 0)}／"
            f"替代中 {tasks.get('recovering_failures', 0)}／未解決 {tasks.get('unresolved_failures', historical)}）")


def task_state_text(task, recovery):
    state = recovery.get("state")
    original = lifecycle_text(task["status"])
    if state == "recovered":
        return f"歷史 {original} · 已由替代任務恢復"
    if state == "recovering":
        return f"歷史 {original} · 替代任務執行中"
    if state == "unresolved":
        return f"{original} · 未解決／未確認恢復"
    if state == "repairing":
        return f"修復中 · {original}"
    if state == "retrying":
        return f"重試中 · {original}"
    if state == "completed_after_recovery":
        return f"{original} · 已經修復／重試"
    return original


def operation_text(operation):
    name, status = operation["tool_name"], operation["status"]
    if name not in {"run_tests", "run_code", "run_artifact_cases"}:
        return f"{name} · {status}"
    outcome = command_outcome(operation)
    label = "命令" if name == "run_code" else "測試"
    suffix = {"passed": f"{label}通過", "failed": f"{label}不通過",
              "tool_failed": "工具執行失敗", "unknown": f"{label}結果未知",
              "running": "執行中"}[outcome["outcome"]]
    detail = f"exit {outcome['exit_code']}" if outcome["exit_code"] is not None else status
    counts = blackbox_counts(operation)
    cases = f" · 案例 {counts['passed']}/{counts['total']} 通過" if counts else ""
    return f"{name} · {suffix}（{detail}）" + cases


def task_error_text(task, recovery):
    error = task.get("error") or ""
    prefix = "歷史原因：" if recovery.get("state") in {"recovered", "completed_after_recovery"} else "原因："
    if error.startswith("ACCEPTANCE_FAILED: "):
        try:
            feedback = json.loads(error.removeprefix("ACCEPTANCE_FAILED: "))
            failures = feedback.get("failures", []) if isinstance(feedback, dict) else []
            codes = [str(check.get("code", "ACCEPTANCE_FAILED")) for check in failures if isinstance(check, dict)]
            error = "驗收未通過：" + ", ".join(dict.fromkeys(codes)) if codes else "ACCEPTANCE_FAILED"
        except (ValueError, TypeError):
            error = "ACCEPTANCE_FAILED"
    return prefix + safe_text(error)[:200] + ("…（/focus 查看驗收記錄）" if len(error) > 200 else "")


def acceptance_text(payload, *, details=False):
    outcome, configured = acceptance_outcome(payload)
    state = {"passed": "通過", "failed": "未通過", "unconfigured": "未設定", "unknown": "結果未知"}[outcome]
    text = f"宣告驗收 {configured} 項 · {state}"
    if details:
        try:
            data = json.loads(payload) if isinstance(payload, str) else payload
            for check in data.get("criteria", []):
                if isinstance(check, dict) and check.get("status") == "failed":
                    text += f"\n    {check.get('kind', '?')} → {check.get('target', '?')} · {check.get('code', 'ACCEPTANCE_FAILED')}"
            for error in data.get("output_errors", [])[:3]:
                text += "\n    " + safe_text(str(error))[:200]
        except (ValueError, TypeError, AttributeError):
            pass
    return text


def execution_summary_text(summary):
    """Render server counts without interpreting an agent's natural-language answer."""
    tasks, web = summary["tasks"], summary["web"]
    lines = [f"執行記錄 · {lifecycle_text(summary['lifecycle_status'])}",
             f"任務完成 {tasks['completed']}/{tasks['total']} · 失敗 {tasks['failed']} · 逾時 {tasks['timed_out']} · 取消 {tasks['cancelled']}",
             f"網頁請求成功 {web['succeeded']} · 失敗 {web['failed']} · 結果未知 {web['unknown']} · 執行中 {web['running']}"]
    lines.append(failure_counts_text(tasks))
    lines.append(f"修復中 {tasks.get('repairing', 0)} · 重試中 {tasks.get('retrying', 0)} · 修復／重試後完成 {tasks.get('completed_after_recovery', 0)}")
    if tasks.get("unresolved_failed_children", tasks["failed_children"]):
        lines.append("含失敗子任務／請核對交付（尚未解決或缺少明確恢復記錄）。")
    tests = summary.get("tests", {})
    if tests.get("total"):
        lines.append(f"測試執行 {tests['total']} 次 · 通過 {tests['passed']} · 不通過 {tests['failed']} · 結果未知 {tests['unknown']} · 工具失敗 {tests['tool_failed']} · 執行中 {tests['running']}")
        lines.append("測試按執行次數計算；不通過保留為歷史記錄，不代表最終版本仍有錯，也不能由後來通過推定已全部修好。")
    acceptance = summary.get("acceptance", {})
    if acceptance.get("total"):
        lines.append(f"宣告驗收執行 {acceptance['total']} 次 · 通過 {acceptance['passed']} · 歷史未通過 {acceptance['failed']} · 未設定 {acceptance['unconfigured']} · 未知 {acceptance['unknown']}")
    if tasks["cancelled_children"]:
        lines.append("含取消子任務／請核對交付。")
    if summary["error_codes"]:
        lines.append("記錄的錯誤碼：" + ", ".join(summary["error_codes"]))
    lines.append("流程結束不等於需求驗證通過；網頁請求成功也不代表內容符合需求，請依交付與來源核對。")
    return "\n".join(lines)


HELP = """Enter 送出 · Alt+Enter 換行 · Tab 補全
PageUp / PageDown 翻頁 · Ctrl+Home 最前 · Ctrl+End 最新 · Ctrl+C 暫停 · Ctrl+D 離開
/new [標題]       建立會話         /sessions          會話清單
/switch ID        切換會話         /agent NAME        選擇下一輪主 Agent
/tree             父子任務樹       /focus ID|all       查看 Agent 的工作
/pending          問題與審批       /answer ID 文字     回答指定問題
/approve ID       批准指定操作     /deny ID            拒絕指定操作
/resume           恢復當前會話     /cancel [TASK_ID]   取消任務及其子任務
/status           預算與狀態       /clear              清除提示 / 返回對話
/copy             複製回答區選取文字（全螢幕）；Esc 清除選取
/help             指令說明         /exit               保存會話並離開
只有一個待答問題時，可直接輸入答案。審批必須使用 /approve 或 /deny。
執行中可回答問題、審批、查看狀態；下一輪請等本輪完成。
"""


class TerminalController:
    def __init__(self, store, provider, gateway, *, policy=None, session_id=None,
                 new=False, owner="planner", demo=False, parallelism=4):
        self.store, self.provider, self.gateway = store, provider, gateway
        self.policy, self.demo = policy or Policy(), demo
        self.parallelism = parallelism
        self.sessions = SessionService(store)
        candidates = self.sessions.list()
        if session_id:
            self.session = self.sessions.get(self.resolve(session_id, candidates)["id"])
        elif candidates and not new:
            self.session = candidates[0]
        else:
            self.session = self.sessions.create(owner=owner)
        self.owner = self.session["owner"]
        self.runner = None
        self.runtime = None
        self.drafts = {}
        self.notices = deque(maxlen=12)
        self.focus = None
        self.panel = ""
        self.closed = False
        self.on_change = lambda: None
        self.on_stream = lambda event: None
        self.started = time.monotonic()
        self._check_mode([w["id"] for w in self.workflows()], require_known=False)
        self.notice("離線示範：不呼叫模型，不執行真實命令。輸入「協作」體驗父子 Agent、問題和審批。" if demo
                    else "輸入任務開始。模型與網頁工具會產生 API 費用；/help 查看指令。")
        if self.sessions.active_workflows(self.session["id"]):
            self.notice("這個會話有未完成工作。輸入 /resume 繼續，或直接回答待處理問題。")

    @staticmethod
    def resolve(token, rows):
        exact = [r for r in rows if r["id"] == token]
        hits = exact or [r for r in rows if len(token) >= 6 and r["id"].startswith(token)]
        if len(hits) != 1:
            raise PlatformError("AMBIGUOUS_ID", "請使用畫面中的唯一 ID（至少 6 個字元）。")
        return hits[0]

    @property
    def busy(self):
        return self.runner is not None and not self.runner.done()

    def notice(self, text):
        self.notices.append(safe_text(text))
        self.on_change()

    def workflows(self):
        return self.store.all("SELECT w.* FROM workflows w JOIN session_turns t ON t.workflow_id=w.id WHERE t.session_id=? ORDER BY t.ordinal", (self.session["id"],))

    def tasks(self):
        workflows = self.workflows()
        return self.store.all("SELECT * FROM tasks WHERE workflow_id=? ORDER BY created,id", (workflows[-1]["id"],)) if workflows else []

    def pending(self):
        return self.store.all("""SELECT a.*,t.owner FROM approvals a JOIN tasks t ON t.id=a.task_id
            JOIN session_turns s ON s.workflow_id=a.workflow_id WHERE s.session_id=?
            AND a.status='OPEN' ORDER BY a.created,a.id""", (self.session["id"],))

    def observe(self, event):
        tid = event["task_id"]
        if event["type"] == "ModelStarted":
            self.drafts[tid] = {"raw": "", "text": "", "reasoning": 0, "state": "串流中", "call_id": event["call_id"]}
        elif event["type"] == "ModelDelta":
            draft = self.drafts.get(tid)
            if draft and draft["call_id"] == event["call_id"]:
                delta = event["delta"]
                if delta["kind"] == "content":
                    draft["raw"] = (draft["raw"] + delta["text"])[:128000]
                    draft["text"] = summary_draft(draft["raw"])
                else:
                    draft["reasoning"] += delta["chars"]
        elif event["type"] == "ModelFinished" and tid in self.drafts:
            self.drafts[tid]["state"] = "等待驗證" if event["status"] == "SUCCEEDED" else event["status"]
        self.on_stream(event)
        self.on_change()

    def _check_mode(self, ids, *, require_known=True):
        for wid in ids:
            mode = self.store.one("SELECT payload_json FROM events WHERE workflow_id=? AND type='ExecutionMode' ORDER BY id LIMIT 1", (wid,))
            if mode:
                fixture = json.loads(mode["payload_json"])["mode"] == "fixture"
                if fixture != self.demo:
                    raise PlatformError("SESSION_MODE", "此會話的真實／示範模式不同；請以對應模式啟動，或使用 --new。")
                continue
            row = self.store.one("SELECT payload_json FROM events WHERE workflow_id=? AND type='RunConfiguration' ORDER BY id LIMIT 1", (wid,))
            if row:
                config = json.loads(row["payload_json"])
                fixture = config.get("sandbox_class") == "MemorySandbox"
                if fixture != self.demo:
                    raise PlatformError("SESSION_MODE", "此會話的真實／示範模式不同；請使用對應模式或 /new。")
            elif require_known:
                raise PlatformError("SESSION_MODE_UNKNOWN", "未完成輪次缺少執行模式記錄，不能自動恢復或審批。請 /cancel 後建立新輪次。")

    def start(self):
        if self.busy:
            return
        ids = [w["id"] for w in self.sessions.active_workflows(self.session["id"])]
        if not ids:
            self.notice("沒有待恢復工作。")
            return
        self._check_mode(ids)
        self.runtime = Runtime(self.store, self.provider, self.gateway, self.policy,
                               parallelism=self.parallelism, observer=self.observe)
        async def run():
            try:
                await self.runtime.run_until_idle(workflow_ids=ids, max_seconds=self.policy.deadline_seconds + 1)
            except asyncio.CancelledError:
                raise
            except PlatformError as exc:
                self.notice(f"{exc.code}: {exc}")
            except Exception:
                self.notice("RUNTIME_ERROR：執行中斷；/status 檢查，/resume 恢復。")
            finally:
                self.sessions.materialize(ids)
                self.on_change()
        self.runner = asyncio.create_task(run())

    async def pause(self):
        if self.busy:
            self.runner.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.runner
            self.notice("已暫停。/resume 恢復；/cancel 取消整輪。已送出的 API 請求可能仍有費用。")
        else:
            self.notice("目前沒有執行中的工作。/exit 離開。")

    async def close(self):
        if self.busy:
            await self.pause()
        self.closed = True
        self.on_change()

    async def answer(self, token, decision, text=None):
        item = self.resolve(token, self.pending())
        self._check_mode([item["workflow_id"]])
        if (item["tool_name"] == "ask_human") != (decision == "answer"):
            raise PlatformError("RESPONSE_KIND", "問題請用 /answer；操作審批請用 /approve 或 /deny。")
        result = self.store.answer(item["id"], decision, text)
        self.notice(f"{item['owner']} · {item['id'][:16]} · {result['status']}")
        self.panel = ""
        self.start()

    async def submit(self, text):
        text = text.strip()
        if not text:
            return True
        try:
            if text.startswith("/"):
                await self.command(text)
            else:
                questions = [p for p in self.pending() if p["tool_name"] == "ask_human"]
                if len(questions) == 1:
                    await self.answer(questions[0]["id"], "answer", text)
                elif self.busy or self.sessions.active_workflows(self.session["id"]):
                    raise PlatformError("TURN_ACTIVE", "本輪尚未結束。/pending 查看待答問題；/resume 恢復，/cancel 取消。輸入已保留。")
                else:
                    self.panel, self.focus = "", None
                    self.drafts.clear()
                    self._check_mode([w["id"] for w in self.workflows()], require_known=False)
                    self.sessions.submit(self.session["id"], text, owner=self.owner, policy=self.policy,
                                         execution_mode="fixture" if self.demo else "live")
                    self.start()
            self.on_change()
            return True
        except PlatformError as exc:
            self.notice(f"{exc.code}: {exc}")
            return False

    async def command(self, text):
        cmd, _, arg = text.partition(" ")
        arg = arg.strip()
        if cmd in ("/exit", "/quit"):
            await self.close()
        elif cmd == "/help":
            self.panel = HELP
        elif cmd in ("/new", "/switch"):
            if self.busy:
                raise PlatformError("BUSY", "先用 Ctrl+C 暫停當前工作，再切換會話。")
            if cmd == "/new":
                self.session = self.sessions.create(title=arg or "New session", owner=self.owner)
            else:
                candidate = self.sessions.get(self.resolve(arg, self.sessions.list())["id"])
                ids = [r["workflow_id"] for r in self.store.all("SELECT workflow_id FROM session_turns WHERE session_id=?", (candidate["id"],))]
                self._check_mode(ids, require_known=False)
                self.session = candidate
            self.owner, self.focus, self.panel = self.session["owner"], None, ""
            self.drafts.clear()
        elif cmd == "/sessions":
            self.panel = "會話 · /switch ID\n\n" + "\n".join(f"{s['id']}  {s['turn_count']} 輪  {s['title']}" for s in self.sessions.list())
        elif cmd == "/agent":
            if arg not in AGENTS:
                raise PlatformError("UNKNOWN_AGENT", "可選：" + ", ".join(AGENTS))
            self.owner = arg
            self.notice(f"下一輪主 Agent：{arg}。執行中的任務保持原身份。")
        elif cmd == "/focus":
            self.focus = None if arg == "all" else self.resolve(arg, self.tasks())["id"]
            self.panel = ""
        elif cmd == "/tree":
            self.panel = self.tree_text
        elif cmd == "/pending":
            self.panel = lambda: self.pending_text() or "沒有待處理問題或審批。"
        elif cmd in ("/answer", "/approve", "/deny"):
            token, _, answer = arg.partition(" ")
            await self.answer(token, cmd[1:], answer if cmd == "/answer" else None)
        elif cmd == "/resume":
            self.start()
        elif cmd == "/cancel":
            rows = self.tasks()
            item = self.resolve(arg, rows) if arg else next((r for r in rows if r["parent_id"] is None), None)
            if not item or item["status"] in TERMINAL:
                raise PlatformError("NO_ACTIVE_TASK", "指定任務已結束或不存在。")
            self.store.fail(item["id"], "USER_CANCELLED", status="CANCELLED")
            if item["parent_id"] is None and self.busy:
                await self.pause()
            self.sessions.materialize([item["workflow_id"]])
            self.notice(f"已取消 {item['id'][:16]} 及其未完成子任務。")
            if item["parent_id"] is not None:
                self.start()
        elif cmd == "/status":
            self.panel = lambda: self.status_text() + "\n\n" + self.tree_text()
        elif cmd == "/clear":
            self.panel, self.focus = "", None
            self.notices.clear()
        else:
            raise PlatformError("UNKNOWN_COMMAND", "未知指令。/help 查看說明。")

    def status_text(self):
        workflows = self.workflows()
        if not workflows:
            return f"{self.session['id']} · 下一輪 {self.owner} · 尚未開始"
        wf = workflows[-1]
        calls = self.store.all("SELECT usage_json,status FROM llm_calls WHERE workflow_id=?", (wf["id"],))
        usage = summarize_usage(calls)
        tokens = usage["reported_totals"]["total_tokens"]
        known = usage["calls_reporting"]["total_tokens"]
        token_detail = ""
        prompt, completion = (usage["reported_totals"][k] for k in ("prompt_tokens", "completion_tokens"))
        if prompt is not None and completion is not None:
            token_detail = f"（輸入 {prompt}／輸出 {completion}）"
        cache = usage["cache"]
        rate = cache["hit_rate_on_reported_prompt"]
        cache_detail = (f" · 輸入快取 {rate:.1%}（已回報 {cache['calls_with_consistent_breakdown']}/{len(calls)} 次）"
                        if rate is not None else " · 輸入快取未知" if calls else "")
        policy = json.loads(wf["policy_json"])
        execution = self.sessions.execution_summary(self.session["id"], wf["id"])
        web, task_counts = execution["web"], execution["tasks"]
        warning = (" · 含失敗子任務／請核對交付" if task_counts["unresolved_failed_children"] else
                   " · 替代任務執行中" if task_counts["recovering_failures"] else
                   " · 含取消子任務／請核對交付" if task_counts["cancelled_children"] else
                   " · 未判定需求達成" if wf["status"] == "COMPLETED" else "")
        return (f"{lifecycle_text(wf['status'])}{warning} · 模型 {len(calls)}/{wf['max_calls']} 次 · 任務 {task_counts['total']}/{wf['max_tasks']}（完成 {task_counts['completed']}／取消 {task_counts['cancelled']}） · {failure_counts_text(task_counts)}"
                f" · 修復中 {task_counts['repairing']}／重試中 {task_counts['retrying']}"
                f" · 網頁 {web['total']}/{policy.get('max_web_requests', 20)} 次（成功 {web['succeeded']}／失敗 {web['failed']}／未知 {web['unknown']}） · token {tokens if tokens is not None else '未知'}" + token_detail + cache_detail
                + (f" · 測試通過 {execution['tests']['passed']}／歷史不通過 {execution['tests']['failed']}／未知 {execution['tests']['unknown']}／工具失敗 {execution['tests']['tool_failed']}" if execution["tests"]["total"] else "")
                + (f"（{len(calls)-known} 次用量未知）" if known < len(calls) else "")
                + (" · 錯誤碼 " + ", ".join(execution["error_codes"]) if execution["error_codes"] else "")
                + (f" · 剩餘 {max(0, int(wf['deadline']-time.time()))} 秒" if wf["status"] == "OPEN" else ""))

    def recovery_states(self, rows):
        if not rows:
            return {}
        with self.store.tx() as conn:
            return task_execution_states(conn, rows[0]["workflow_id"])

    def tree_text(self):
        rows = self.tasks()
        recovery = self.recovery_states(rows)
        result = ["AGENTS · /focus ID 查看詳情", "狀態表示執行進度，交付仍需核對。"]
        children = {}
        for row in rows:
            children.setdefault(row["parent_id"], []).append(row)
        def visit(parent, prefix=""):
            for task in children.get(parent, []):
                mark = {"COMPLETED": "■", "FAILED": "!", "CANCELLED": "×", "TIMED_OUT": "!", "WAITING": "◌", "RUNNING": "●"}.get(task["status"], "·")
                result.append(f"{prefix}{mark} {task['owner'] or 'routing'} · {task['kind']} · {task_state_text(task, recovery.get(task['id'], {}))}\n{prefix}  {task['id'][:16]}")
                replacement_id = recovery.get(task["id"], {}).get("replacement_task_id")
                if replacement_id:
                    result.append(f"{prefix}  替代任務：{replacement_id[:16]}")
                operation = self.store.one("SELECT tool_name,status,result_json FROM operations WHERE task_id=? ORDER BY created DESC,id DESC LIMIT 1", (task["id"],))
                if operation:
                    result.append(f"{prefix}  {operation_text(operation)}")
                checked = self.store.one("SELECT payload_json FROM events WHERE task_id=? AND type='AcceptanceChecked' ORDER BY id DESC LIMIT 1", (task["id"],))
                if checked:
                    result.append(f"{prefix}  {acceptance_text(checked['payload_json'])}")
                waits = self.store.all("SELECT kind FROM waits WHERE task_id=? AND status='OPEN'", (task["id"],))
                if waits:
                    result.append(f"{prefix}  等待：" + ", ".join(dict.fromkeys(w['kind'] for w in waits)))
                if task.get("error"):
                    result.append(f"{prefix}  {task_error_text(task, recovery.get(task['id'], {}))}")
                visit(task["id"], prefix + "  └─")
        visit(None)
        return safe_text("\n".join(result))

    def pending_text(self):
        lines = []
        for item in self.pending():
            args = json.loads(item["args_json"])
            ref = item["id"][:20]
            lines.append(f"{item['owner']} · {item['task_id'][:16]} · {ref}")
            if item["tool_name"] == "ask_human":
                lines.extend([args["question"], f"/answer {ref} 你的答案"])
            else:
                lines.extend(["審批 " + item["tool_name"], json.dumps(args, ensure_ascii=False, indent=2),
                              f"/approve {ref}  或  /deny {ref}"])
            lines.append("")
        return safe_text("\n".join(lines))

    def transcript_sections(self):
        """Only assistant prose is Markdown; commands and server data stay literal."""
        if self.panel:
            return [(False, safe_text(self.panel() if callable(self.panel) else self.panel))]
        lines = []
        def literal(*texts):
            lines.extend((False, text) for text in texts)
        def markdown(text):
            lines.append((True, text))
        if not self.focus:
            for entry in self.sessions.history(self.session["id"]):
                label = "你" if entry["role"] == "user" else entry["owner"]
                literal(f"{label} ───────────────────")
                lines.append((entry["role"] == "assistant", entry["content"]))
                literal("")
                if entry["artifact_ids"]:
                    literal("產物：" + ", ".join(entry["artifact_ids"]))
                if entry.get("execution_summary"):
                    literal(execution_summary_text(entry["execution_summary"]), "")
        tasks = self.tasks()
        recovery = self.recovery_states(tasks)
        for task in tasks:
            if self.focus and self.focus != task["id"]:
                continue
            if self.focus:
                literal(f"{task['owner']} · {task['kind']} · {task_state_text(task, recovery.get(task['id'], {}))}", task["id"],
                        f"父任務：{task['parent_id'] or 'root'}", "任務：" + task["goal"], "")
                ops = self.store.all("SELECT tool_name,status,error,result_json FROM operations WHERE task_id=? ORDER BY created", (task["id"],))
                literal(*(f"  {operation_text(op)} {op['error'] or ''}" for op in ops))
                checked = self.store.all("SELECT payload_json FROM events WHERE task_id=? AND type='AcceptanceChecked' ORDER BY id", (task["id"],))
                literal(*(f"  {acceptance_text(item['payload_json'], details=True)}" for item in checked))
                if task["result_json"]:
                    result = json.loads(task["result_json"])
                    literal("")
                    markdown(result.get("summary", ""))
                    literal("產物：" + ", ".join(result.get("artifact_ids", [])))
                if task["parent_id"] is None:
                    literal("", execution_summary_text(self.sessions.execution_summary(self.session["id"], task["workflow_id"])))
            draft = self.drafts.get(task["id"])
            if draft and task["status"] not in TERMINAL and (draft["text"] or draft["state"] == "串流中"):
                literal(f"{task['owner']} · {task['id'][:16]} · {draft['state']}（草稿）")
                markdown(draft["text"] or ("正在思考…" if draft["reasoning"] else "等待模型輸出…"))
                literal("")
            if task["status"] in ("FAILED", "CANCELLED", "TIMED_OUT"):
                literal(f"{task['owner']} · {task_state_text(task, recovery.get(task['id'], {}))} · {task['error'] or ''}")
        if not lines:
            literal("MULTI AGENT", "", "在一個終端裡規劃、委派、審查和交付。", "",
                    "主對話在左側，父子任務樹在右側。", "Agent 提問和操作審批會顯示在輸入框上方。", "", "輸入 /help 查看指令。")
        return lines

    def transcript(self):
        """Literal source for text-only callers; persisted model content is unchanged."""
        return safe_text("\n".join(text for _, text in self.transcript_sections()))

    def transcript_fragments(self):
        fragments = []
        for index, (markdown, text) in enumerate(self.transcript_sections()):
            if index:
                fragments.append(("", "\n"))
            fragments.extend(render_markdown(text) if markdown else (("", safe_text(text)),))
        return clip_fragments(fragments)


async def run_plain(controller):
    """Line-oriented fallback; same commands and exact approval semantics."""
    printed = set()
    last_stream = {}
    def stream(event):
        draft = controller.drafts.get(event["task_id"], {})
        text = draft.get("text", "")
        key = event["call_id"]
        previous = last_stream.get(key, "")
        if text.startswith(previous) and len(text) > len(previous):
            print(f"[{event['owner']} {event['task_id'][:16]} 草稿] " + text[len(previous):], flush=True)
            last_stream[key] = text
    controller.on_stream = stream
    loop = asyncio.get_running_loop()
    transport = None
    reader = None
    previous_signal = None
    # Unix terminals/pipes must be cancellable. A blocking executor readline
    # prevents asyncio.run from shutting down until a human enters another line.
    if os.name != "nt" and not isinstance(sys.stdin, io.StringIO):
        fd = sys.stdin.fileno()
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            reader = asyncio.StreamReader(limit=262144)
            pipe = os.fdopen(os.dup(fd), "rb", buffering=0)
            try:
                transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), pipe)
            except BaseException:
                pipe.close()
                raise
    async def interrupt():
        await controller.pause()
        print(controller.notices[-1], flush=True)
    if os.name != "nt":
        previous_signal = signal.getsignal(signal.SIGINT)
        loop.add_signal_handler(signal.SIGINT, lambda: asyncio.create_task(interrupt()))
    print("MULTI AGENT · " + ("OFFLINE DEMO" if controller.demo else "DEEPSEEK"), flush=True)
    print(HELP, flush=True)
    async def readline():
        if reader:
            return (await reader.readline()).decode(sys.stdin.encoding or "utf-8", errors="replace")
        if os.name != "nt" or isinstance(sys.stdin, io.StringIO):
            return sys.stdin.readline()  # regular local file / in-memory input
        # Windows console fallback uses a daemon rather than an executor worker:
        # a cancelled input cannot hold asyncio's executor shutdown open.
        import threading
        future = loop.create_future()
        def read():
            line = sys.stdin.readline()
            def deliver():
                if not future.done():
                    future.set_result(line)
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(deliver)
        threading.Thread(target=read, daemon=True).start()
        return await future
    async def monitor():
        last_state = None
        while not controller.closed:
            for entry in controller.sessions.history(controller.session["id"]):
                if entry["id"] not in printed and (entry["role"] == "assistant" or entry.get("execution_summary")):
                    if entry["role"] == "assistant":
                        rendered = "".join(text for _, text in render_markdown(entry["content"]))
                        print(f"\n[{entry['owner']} 流程結束] {rendered}", flush=True)
                    if entry.get("execution_summary"):
                        print(safe_text(execution_summary_text(entry["execution_summary"])), flush=True)
                    printed.add(entry["id"])
            state = controller.tree_text() + "\n" + controller.pending_text()
            if state != last_state:
                print(state, flush=True)
                last_state = state
            await asyncio.sleep(.1)
    watcher = asyncio.create_task(monitor())
    try:
        while not controller.closed:
            line = await readline()
            if not line:
                await controller.close()
                break
            accepted = await controller.submit(line)
            if controller.panel:
                print(controller.transcript(), flush=True)
            if controller.notices:
                print(controller.notices[-1], flush=True)
            if not accepted:
                print("輸入未送出：" + safe_text(line), flush=True)
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher
        await controller.close()
        if transport:
            transport.close()
        if previous_signal is not None:
            loop.remove_signal_handler(signal.SIGINT)
            signal.signal(signal.SIGINT, previous_signal)


async def run_tui(controller, *, input=None, output=None):
    try:
        import markdown_it  # Required only for the optional rich terminal.
        from prompt_toolkit import Application
        from prompt_toolkit.completion import WordCompleter
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.history import InMemoryHistory
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import ConditionalContainer, HSplit, VSplit, Layout, Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.layout.dimension import Dimension
        from prompt_toolkit.styles import Style
        from prompt_toolkit.widgets import Frame, TextArea
        from prompt_toolkit.mouse_events import MouseButton, MouseEventType
        from .terminal_viewport import ScrollableText, scrollable_pane
        from . import terminal_clipboard
    except ImportError as exc:
        raise PlatformError("TERMINAL_DEPENDENCY", "請先執行 python -m pip install -e '.[terminal]'，或使用 shell --plain。") from exc

    transcript = ScrollableText(selectable=True)
    tree = ScrollableText(follow=False)
    pending = ScrollableText(follow=False)
    commands = [word for line in HELP.splitlines() for word in line.split() if word.startswith("/")]
    composer = TextArea(height=3, prompt=" › ", multiline=True, wrap_lines=True,
                        history=InMemoryHistory(), completer=WordCompleter(sorted(set(commands))))
    kb = KeyBindings()
    sending = False
    copying = False
    display = {"header": [], "status": "", "notice": "", "has_pending": False}

    def clear_selection():
        transcript.clear_selection()
        app.invalidate()

    async def copy_selection():
        nonlocal copying
        if copying:
            return
        text = transcript.selection_text()
        if not text:
            controller.notice("先在回答區拖曳選字；可捲動後 Shift 點選終點，再按「複製選取」。")
            return
        copying = True
        try:
            await terminal_clipboard.copy_text(text)
            controller.notice(f"已複製 {len(text):,} 字到剪貼簿。Esc 或「清除選取」繼續更新回答。")
        except PlatformError as exc:
            controller.notice(f"{exc.code}: {exc}")
        finally:
            copying = False
            app.invalidate()

    @kb.add("enter", filter=Condition(lambda: app.layout.has_focus(composer)))
    async def submit(event):
        nonlocal sending
        if sending:
            return
        sending = True
        value = composer.text
        try:
            if value.strip() == "/copy":
                await copy_selection()
                composer.buffer.append_to_history()
                composer.buffer.reset()
                return
            clear_selection()
            if await controller.submit(value):
                composer.buffer.append_to_history()
                composer.buffer.reset()
            if controller.closed:
                app.exit()
        finally:
            sending = False
    @kb.add("escape", "enter", filter=Condition(lambda: app.layout.has_focus(composer)))
    def newline(event):
        composer.buffer.insert_text("\n")
    @kb.add("c-c")
    async def pause(event):
        clear_selection()
        await controller.pause()
    @kb.add("c-d")
    async def leave(event):
        await controller.close()
        app.exit()
    @kb.add("escape", filter=Condition(lambda: transcript.selection_active))
    def leave_selection(event):
        clear_selection()
    @kb.add("pageup")
    def page_up(event):
        transcript.page(-1)
    @kb.add("pagedown")
    def page_down(event):
        transcript.page(1)
    @kb.add("c-home")
    def first_message(event):
        transcript.to_start()
    @kb.add("c-end")
    def latest_message(event):
        transcript.to_end()
    @kb.add("c-l")
    def clear(event):
        clear_selection()
        controller.panel = ""
        controller.focus = None
        app.invalidate()

    def header():
        mode = "OFFLINE DEMO" if controller.demo else getattr(controller.provider, "model", "DEEPSEEK")
        return [("class:brand", "  ◈ MULTI AGENT  "), ("class:muted", safe_text(f"{mode}  /  {controller.owner}  /  {controller.session['id'][:18]}"))]
    def footer():
        if transcript.selection_active:
            return [("class:notice", " 回答區選字 · 滾輪翻閱 · Shift 點選延伸 · /copy 複製 · Esc 清除 · 背景任務繼續 ")]
        mode = "歷史瀏覽" if not transcript.follow else "跟隨最新"
        return [("class:muted", f" Enter 送出 · 拖曳回答選字 · /copy 複製 · /focus Agent · {mode} · /help ")]

    def notice():
        return [("class:notice", " " + display["notice"])]

    def click(action):
        def handle(event):
            if event.event_type == MouseEventType.MOUSE_UP and event.button == MouseButton.LEFT:
                action()
            return None
        return handle

    def toolbar():
        count = len(transcript.selection_text())
        suffix = f" 已選 {count:,} 字 · 回答更新暫存" if transcript.selection_active else ""
        return [("class:muted", " 回答 "),
                ("class:action", "[複製選取]", click(lambda: app.create_background_task(copy_selection()))),
                ("", " "), ("class:action", "[清除選取]", click(clear_selection)),
                ("", " "), ("class:action", "[最前]", click(transcript.to_start)),
                ("", " "), ("class:action", "[最新]", click(transcript.to_end)),
                ("class:muted", suffix)]
    wide = Condition(lambda: app.output.get_size().columns >= 92)
    answer_pane = HSplit([Window(FormattedTextControl(toolbar), height=1), scrollable_pane(transcript)])
    body = VSplit([answer_pane,
                   ConditionalContainer(Frame(scrollable_pane(tree, width=34), title="任務樹", style="class:tree"), wide)])
    root = HSplit([Window(FormattedTextControl(lambda: display["header"]), height=1),
                   Window(FormattedTextControl(lambda: [("class:muted", " " + display["status"])]), height=1),
                   body,
                   ConditionalContainer(Frame(scrollable_pane(pending, height=Dimension(min=3, max=10)), title="等待你的回覆", style="class:pending"), Condition(lambda: display["has_pending"])),
                   Window(FormattedTextControl(notice), height=2, wrap_lines=True),
                   Frame(composer, title="對話 / 指令"), Window(FormattedTextControl(footer), height=1)])
    app = Application(layout=Layout(root, focused_element=composer), key_bindings=kb,
                      style=Style.from_dict({"brand": "bold #75dfca", "muted": "#9099a6", "tree": "#a6bacb",
                                             "pending": "#f5c878", "notice": "#b4c5d8", "frame.border": "#414b58",
                                             "md.bold": "bold", "md.italic": "italic", "md.strike": "strike",
                                             "md.heading": "bold #75dfca", "md.code": "#e5c07b",
                                             "md.code-label": "italic #9099a6", "md.link": "underline #80bfff",
                                             "md.marker": "#a6bacb", "md.quote": "#9099a6",
                                             "selection": "bg:#36566f #ffffff", "action": "underline #80bfff"}),
                      full_screen=True, mouse_support=True, input=input, output=output,
                      min_redraw_interval=.05)
    controller.on_change = app.invalidate
    async def refresh():
        previous = None
        previous_view = None
        while not controller.closed:
            state = (controller.transcript_fragments(), controller.tree_text(), controller.pending_text(), controller.status_text())
            view = (controller.session["id"], controller.focus, controller.panel)
            next_display = {"header": header(), "status": state[3],
                            "notice": controller.notices[-1] if controller.notices else "",
                            "has_pending": bool(controller.pending())}
            if state != previous or view != previous_view or next_display != display:
                display.update(next_display)
                transcript.set_fragments(state[0], reset=view != previous_view)
                # Bound only the display; SQLite history/model context stay intact.
                tree.set_fragments((("", state[1][-100000:]),))
                pending.set_fragments((("", state[2][-100000:]),))
                app.invalidate()
                previous = state
                previous_view = view
            await asyncio.sleep(.1)
    watcher = asyncio.create_task(refresh())
    try:
        await app.run_async()
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher
        await controller.close()
        controller.on_change = lambda: None
