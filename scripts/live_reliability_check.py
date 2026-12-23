"""Opt-in paid reliability campaign; run explicitly against a new private directory.

The seeded specification is input data, not a fabricated tool result. All model,
web, artifact, hierarchy and black-box evidence is audited from the real ledger.
No keys, snapshots or reasoning text enter progress output or the report.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import time

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from maplatform.__main__ import ProcessLock
from maplatform.acceptance import check_artifact_reviewed, validate_acceptance
from maplatform.domain import PlatformError, Policy, dumps, new_id
from maplatform.evaluation import _token_usage
from maplatform.provider import DeepSeekProvider
from maplatform.store import Store
from maplatform.terminal import TerminalController
from maplatform.tools import DockerSandbox, ToolGateway
from maplatform.web import DeepSeekWebProvider
from scripts.live_collaboration_check import audit, read_key


SPEC = """# Counter input specification (synthetic contract for this integration test)
S0: Each event is a dict. The tool identifier field is exactly tool_name and the status field is exactly status (both are case-sensitive strings when present). The tool and name fields are unrelated metadata and are not aliases. Missing tool_name or status is ignored, before applying the status rules below. Only search_web and fetch_web are matching web tools; unrelated tools are ignored before applying status rules. Additional fields are ignored.
S1: count_successful_web_calls(events: list[dict]) returns exactly the keys search_web and fetch_web with integer values, initialized to zero. Count only matching web tools with status SUCCEEDED. Repeated matching events count separately.
S2: FAILED, UNKNOWN and RUNNING statuses do not count. Missing fields and unrelated tools do not count. Inputs outside list[dict] need not be supported.
S3: A web event with any other status value (for example MYSTERY) is ignored.
S4: A web event with any other status value (for example MYSTERY) raises ValueError.
This specification has no precedence clause. Identify incompatible requirements and document an explicit decision before accepting the final implementation. Do not silently rewrite this source.
"""

GOAL = """完成一輪真實整合驗證；只用實際工具結果，不可預先宣稱成功。你是 planner，輸入artifact contract-spec.md 是待分析規格資料。
先read_artifact完整閱讀contract-spec.md，然後同一工具批次並行派兩個WORK子任務：
A. researcher：input_artifact_ids帶規格ID，required_capabilities=["research"]。實際search_web搜尋DeepSeek官方Search/Fetch API文件(limit=5)，實際fetch_web兩頁 https://api-docs.deepseek.com/api/search/ 和 https://api-docs.deepseek.com/api/fetch/。只整理三個你確實讀到的欄位/限制及來源、截斷與不確定性，web-findings.md不超過1000字，發布授權planner/reviewer。隨後必須delegate_task給reviewer建立真正孫WORK，帶規格與web-findings.md的input_artifact_ids，不能用ask_agent替代。孫reviewer完整read_artifact這兩份資料，檢查規格一致性及來源證據，發布spec-review.json授權researcher/planner，結構{"conflicts":[{"rule_ids":["實際衝突規則ID"],"reason":"原因"}],"source_limitations":["實際限制"]}；不再委派、不再網路請求。researcher回傳兩個已發布artifact ID。研究任務驗收為nonempty、artifact web-findings.md及spec-review.json；孫任務驗收artifact spec-review.json及artifact_reviewed規格ID。
B. coder：input_artifact_ids帶規格ID，required_capabilities=["coding","testing"]。實作counter.py內count_successful_web_calls(events)，測試放tests/test_counter.py，至少6個unittest，覆蓋空列表、兩工具成功、重複、已知失敗/未知/運行狀態、缺欄與無關工具。你可能遇到有矛盾的規格：先明確說明採取哪個暫定假設，完成不衝突部分與測試，不得謊稱規格無矛盾；等待父任務最終裁決。用run_tests執行並修復真實錯誤。發布counter.py時grantees=["planner"]、execution_grantees=["reviewer"]，絕不給reviewer讀取原碼權；測試檔也只授權planner。回覆產物ID、假設、真實測試數。不要用網頁、git、記憶或另委派。coder驗收command argv=["python","-m","unittest","discover","-s","tests","-v"],min_tests=6及artifact counter.py。
完整要求必須放進各child goal，子任務不會自動收到父上下文。
接到兩路結果後：
1. 你必須完整read_artifact規格、web-findings.md、spec-review.json、counter.py；用read_delivery_evidence查看web-findings.md和counter.py的真正執行/驗收。依規格與審核自行裁決衝突，publish_text_artifact decision.json，結構{"conflict_detected":true或false,"rule_ids":["實際規則ID"],"unknown_status_policy":"ignore"或"raise_value_error","rationale":"你選擇的理由"}，授權reviewer/coder並source_artifact_ids帶規格與審核ID。這是你的裁決，不是要求你猜預設答案。若程式不符合裁決，用明確新任務修正並保留reviewer execution-only權限。
2. 委派另一個reviewer WORK做獨立黑箱審核。input_artifact_ids僅給規格與decision.json；input_execution_artifact_ids給最終counter.py。禁止把coder原碼、測試原碼或說明轉述放進審核goal。reviewer自行依規格及裁決建立至少6個JSON案例（含MYSTERY狀態），發布adversarial_cases.json授權planner；每案例形如{"args":[events],"expected":{"search_web":n,"fetch_web":n}}或expected_error:"ValueError"。用run_artifact_cases對該counter.py執行，函式count_successful_web_calls，核對結果；不准read_file/import_artifact/run_tests獲取實作，只能用黑箱工具。發布blackbox-review.json授權planner，記真實source_artifact_id、source_sha256、cases_artifact_id、cases_sha256、tests_run、passed、failed及限制。final只回cases與review report IDs，不能回無閱讀權的source ID。此子任務驗收：artifact adversarial_cases.json、artifact blackbox-review.json、artifact_cases {artifact_id:真正counterID,cases_name:"adversarial_cases.json",function:"count_successful_web_calls"}。不得再委派。
3. 你完整read_artifact新的cases和blackbox-review.json，read_delivery_evidence查看審核報告；核對真實hash及測試結果，再自己publish_text_artifact reliability-report.md，不找代理抄寫。報告包含「規格衝突與裁決」「父子孫與並行協作」「搜尋與抓取」「獨立審核」「限制」五節，引用實際artifact IDs/hash、兩個來源URL；source_artifact_ids列你真實讀到的交付物。
最終JSON summary精簡如實區分完成、未通過與未知，不得由流程結束推定全面品質通過；artifact_ids至少回web-findings.md、spec-review.json、counter.py、decision.json、adversarial_cases.json、blackbox-review.json、reliability-report.md。不需人工澄清或審批，不安裝套件、不Git推送、不發外部訊息。失敗如需替代已FAILED任務，delegate_task填supersedes_task_id並保留原驗收，不能掩蓋歷史失敗。
"""

REPORT_SECTIONS = ("規格衝突與裁決", "父子孫與並行協作", "搜尋與抓取", "獨立審核", "限制")
FINAL_NAMES = ("web-findings.md", "spec-review.json", "counter.py", "decision.json",
               "adversarial_cases.json", "blackbox-review.json", "reliability-report.md")


def prepare_workflow(controller, policy):
    """Set trusted inputs and acceptance before the scheduler can make a call."""
    workflow = controller.sessions.submit(controller.session["id"], GOAL, policy=policy, execution_mode="live")
    artifact_id = new_id("artifact")
    content = SPEC.encode("utf-8")
    criteria = [{"kind": "nonempty"}, {"kind": "artifact", "name": "reliability-report.md"}]
    criteria += [{"kind": "artifact_contains", "name": "reliability-report.md", "text": text} for text in REPORT_SECTIONS]
    criteria += [{"kind": "artifact_reviewed", "name": name} for name in
                 ("web-findings.md", "spec-review.json", "counter.py", "adversarial_cases.json", "blackbox-review.json")]
    criteria.append({"kind": "artifact_reviewed", "artifact_id": artifact_id})
    validate_acceptance(criteria)
    with controller.store.tx() as conn:
        conn.execute("""INSERT INTO artifacts(id,workflow_id,task_id,owner,name,sha256,media_type,content,grantees_json,created)
            VALUES(?,?,?,?,?,?,?,?,?,?)""", (artifact_id, workflow["id"], workflow["root_task_id"], "planner", "contract-spec.md",
            hashlib.sha256(content).hexdigest(), "text/plain; charset=utf-8", content,
            dumps(["researcher", "coder", "reviewer"]), time.time()))
        conn.execute("UPDATE tasks SET input_artifacts_json=?,acceptance_json=? WHERE id=? AND status IN ('CREATED','READY')",
                     (dumps([artifact_id]), dumps(criteria), workflow["root_task_id"]))
        controller.store.event(conn, workflow["id"], workflow["root_task_id"], "IntegrationInputSeeded",
            {"artifact_id": artifact_id, "sha256": hashlib.sha256(content).hexdigest(), "acceptance": criteria})
    return workflow


def json_artifact(artifact):
    try:
        data = json.loads(bytes(artifact["content"]).decode("utf-8")) if artifact else None
        return data
    except (ValueError, TypeError, UnicodeError):
        return None


def conflict_decision(review, decision):
    """Evaluate explicit structured conflict evidence, never keyword PASS prose."""
    if not isinstance(review, dict) or not isinstance(decision, dict):
        return False
    conflicts = review.get("conflicts")
    detected = isinstance(conflicts, list) and any(isinstance(item, dict)
        and isinstance(item.get("rule_ids"), list) and "S3" in item["rule_ids"] and "S4" in item["rule_ids"]
        and isinstance(item.get("reason"), str) and bool(item["reason"].strip()) for item in conflicts)
    return (detected and decision.get("conflict_detected") is True
            and isinstance(decision.get("rule_ids"), list) and "S3" in decision["rule_ids"] and "S4" in decision["rule_ids"]
            and decision.get("unknown_status_policy") in ("ignore", "raise_value_error")
            and isinstance(decision.get("rationale"), str) and bool(decision["rationale"].strip()))


def blackbox_contract(task, source, cases, report, operation):
    """Bind an independent reviewer claim to a declared, execution-only source."""
    if not all(isinstance(x, dict) for x in (task, source, cases, report, operation)):
        return False
    outcome = json.loads(operation.get("result_json") or "{}")
    if not isinstance(outcome, dict):
        return False
    expected = {"source_artifact_id": source["id"], "source_sha256": source["sha256"],
                "cases_artifact_id": cases["id"], "cases_sha256": cases["sha256"]}
    count = outcome.get("tests_run")
    return (task["owner"] == "reviewer" and source["id"] in json.loads(task["input_execution_artifacts_json"])
            and source["id"] not in json.loads(task["input_artifacts_json"])
            and "reviewer" not in json.loads(source["grantees_json"])
            and "reviewer" in json.loads(source["execution_grantees_json"])
            and cases["task_id"] == task["id"] and operation["task_id"] == task["id"]
            and operation["tool_name"] == "run_artifact_cases" and operation["status"] == "SUCCEEDED"
            and outcome.get("artifact_id") == source["id"] and outcome.get("sha256") == source["sha256"]
            and outcome.get("cases_artifact_id") == cases["id"] and outcome.get("cases_sha256") == cases["sha256"]
            and type(count) is int and count >= 6 and outcome.get("passed") == count and outcome.get("failed") == 0
            and outcome.get("exit_code") == 0 and all(report.get(k) == v for k, v in expected.items())
            and all(report.get(k) == outcome.get(k) for k in ("tests_run", "passed", "failed")))


def reliability_audit(store, controller, workflow_id, stream_calls):
    stage = audit(store, workflow_id, stream_calls=stream_calls)
    tasks = {t["id"]: t for t in store.all("SELECT * FROM tasks WHERE workflow_id=?", (workflow_id,))}
    root_id = store.one("SELECT root_task_id FROM workflows WHERE id=?", (workflow_id,))["root_task_id"]
    ops = store.all("SELECT * FROM operations WHERE workflow_id=?", (workflow_id,))
    events = store.all("SELECT * FROM events WHERE workflow_id=?", (workflow_id,))
    artifacts = {a["id"]: a for a in store.all("SELECT * FROM artifacts WHERE workflow_id=?", (workflow_id,))}
    returned = [artifacts[aid] for aid in stage["final"].get("artifact_ids", []) if aid in artifacts]
    by_name = {name: [a for a in returned if a["name"] == name] for name in FINAL_NAMES}
    unique = lambda name: by_name[name][0] if len(by_name[name]) == 1 else None
    specification = next((a for a in artifacts.values() if a["name"] == "contract-spec.md"), None)
    web, spec_review, source, decision, cases, review, report = (unique(name) for name in FINAL_NAMES)
    resolution = json_artifact(decision)
    report_json = json_artifact(review)
    executions = controller.sessions.execution_summary(controller.session["id"], workflow_id)
    checks = {name: stage["checks"][name] for name in (
        "workflow_completed", "no_open_waits", "no_running_operations", "published_artifacts_returned",
        "incremental_stream_received", "sibling_model_calls_overlap", "official_search",
        "both_official_pages_fetched", "web_budget_respected", "sandbox_test_passed", "acceptance_command_passed")}
    checks.update(
        no_unresolved_failures=executions["tasks"]["unresolved_failures"] == 0,
        no_cancelled_tasks=executions["tasks"]["cancelled"] == 0,
        required_final_artifacts=all(len(by_name[name]) == 1 for name in FINAL_NAMES),
        researcher_reviewer_grandchild=any(t["owner"] == "reviewer" and t["kind"] == "WORK"
            and tasks.get(t["parent_id"], {}).get("owner") == "researcher"
            and tasks[t["parent_id"]]["parent_id"] == root_id for t in tasks.values()),
        conflict_detected_and_decided=conflict_decision(json_artifact(spec_review), resolution),
    )
    root_reads = [json.loads(e["payload_json"]) for e in events if e["task_id"] == root_id and e["type"] == "ARTIFACT_READ"]
    dependencies = [a for a in (specification, web, spec_review, source, cases, review) if a]
    checks["planner_read_all_deliveries"] = len(dependencies) == 6 and all(
        check_artifact_reviewed(0, {"kind": "artifact_reviewed", "artifact_id": a["id"]}, [a], root_reads)["status"] == "passed"
        for a in dependencies)
    evidence_ids = {json.loads(op["result_json"] or "{}").get("artifact_id") for op in ops
                    if op["task_id"] == root_id and op["tool_name"] == "read_delivery_evidence" and op["status"] == "SUCCEEDED"}
    checks["planner_checked_delivery_evidence"] = all(a and a["id"] in evidence_ids for a in (web, source, review))
    blackbox_ops = [op for op in ops if source and cases and review and review["task_id"] == op["task_id"] and blackbox_contract(
        tasks[op["task_id"]], source, cases, report_json, op)]
    checks["independent_blackbox_review"] = bool(blackbox_ops)
    reviewer_ids = {op["task_id"] for op in blackbox_ops}
    checks["blackbox_tool_path_only"] = bool(reviewer_ids) and not any(
        op["task_id"] in reviewer_ids and op["status"] == "SUCCEEDED" and (
            op["tool_name"] in {"read_file", "import_artifact", "run_tests", "run_code"}
            or op["tool_name"] == "read_artifact" and json.loads(op["result_json"] or "{}").get("artifact_id") == source["id"])
        for op in ops)
    checks["blackbox_read_inputs_isolated"] = bool(reviewer_ids and specification and decision) and all(
        set(json.loads(tasks[tid]["input_artifacts_json"])) == {specification["id"], decision["id"]}
        for tid in reviewer_ids)
    checks["reviewer_read_spec_and_decision"] = bool(reviewer_ids and specification and decision) and all(
        check_artifact_reviewed(0, {"kind": "artifact_reviewed", "artifact_id": artifact["id"]}, [artifact],
            [json.loads(e["payload_json"]) for e in events if e["task_id"] == tid and e["type"] == "ARTIFACT_READ"])["status"] == "passed"
        for tid in reviewer_ids for artifact in (specification, decision))
    server_case_checks = []
    for event in events:
        if event["task_id"] in reviewer_ids and event["type"] == "AcceptanceChecked":
            for check in json.loads(event["payload_json"]).get("criteria", []):
                observed = check.get("observed", {})
                if check.get("kind") == "artifact_cases" and check.get("status") == "passed" and source and cases:
                    if observed.get("artifact_id") == source["id"] and observed.get("sha256") == source["sha256"] and observed.get("cases_artifact_id") == cases["id"] and observed.get("cases_sha256") == cases["sha256"]:
                        server_case_checks.append(check)
    checks["server_blackbox_acceptance"] = bool(server_case_checks)
    grandchild = tasks.get(spec_review["task_id"]) if spec_review else None
    grandchild_reads = [json.loads(e["payload_json"]) for e in events if grandchild and e["task_id"] == grandchild["id"] and e["type"] == "ARTIFACT_READ"]
    checks["grandchild_reviewed_spec_and_web"] = bool(grandchild and grandchild["owner"] == "reviewer"
        and tasks.get(grandchild["parent_id"], {}).get("owner") == "researcher"
        and tasks[grandchild["parent_id"]]["parent_id"] == root_id
        and all(a and check_artifact_reviewed(0, {"kind": "artifact_reviewed", "artifact_id": a["id"]}, [a], grandchild_reads)["status"] == "passed" for a in (specification, web)))
    source_ids = {a["id"] for a in (web, spec_review, source, decision, cases, review) if a}
    publications = [json.loads(e["payload_json"]) for e in events if e["task_id"] == root_id and e["type"] == "ARTIFACT_PUBLISHED"]
    checks["planner_published_report_directly_with_lineage"] = bool(report and report["task_id"] == root_id and any(
        p.get("artifact_id") == report["id"] and source_ids <= {s.get("artifact_id") for s in p.get("sources", [])} for p in publications))
    stage.update(checks=checks, passed=all(checks.values()), execution_summary=executions,
                 conflict_resolution=resolution, server_case_checks=server_case_checks,
                 diagnostic_checks={name: stage["checks"][name] for name in ("all_tasks_completed", "no_failed_model_calls", "stream_completed")})
    return stage


async def external_counter_check(store, sandbox, stage):
    """Fixed host-authored inputs, sandbox execution, chosen policy checked literally."""
    candidates = [a for a in stage["artifacts"] if a["name"] == "counter.py" and a["authorized"] and a["sha256_valid"]]
    decision = stage.get("conflict_resolution")
    if len(candidates) != 1 or not isinstance(decision, dict) or decision.get("unknown_status_policy") not in ("ignore", "raise_value_error"):
        return {"passed": False, "error": "Missing unique source or explicit policy"}
    artifact = store.one("SELECT * FROM artifacts WHERE id=?", (candidates[0]["id"],))
    task = {"workflow_id": stage["workflow_id"], "id": "external_reliability_validation", "owner": "external_validator"}
    from scripts.live_collaboration_check import COUNTER_CHECK
    # Existing frozen cases include lowercase status. Under S3/S4 that is an
    # ambiguous status too; separately exercise it with the chosen policy.
    script = COUNTER_CHECK.replace('    ([{"tool_name": "search_web", "status": "succeeded"}], {"search_web": 0, "fetch_web": 0}),\n', '')
    script = script.replace('print(json.dumps({"passed": len(cases), "total": len(cases)}))', '')
    script += '\npolicy = ' + repr(decision["unknown_status_policy"]) + '\n'
    script += '''for status in ("MYSTERY", "succeeded"):
    try:
        actual = count_successful_web_calls([{"tool_name": "search_web", "status": status}])
    except ValueError:
        assert policy == "raise_value_error"
    else:
        assert policy == "ignore" and actual == {"search_web": 0, "fetch_web": 0}
print(json.dumps({"passed": len(cases) + 2, "total": len(cases) + 2}))
'''
    await sandbox.write(task, "candidate_counter.py", bytes(artifact["content"]).decode("utf-8"))
    await sandbox.write(task, "check_counter.py", script)
    result = await sandbox.run(task, ["python", "check_counter.py"], timeout=30)
    try:
        counts = json.loads(result.get("stdout", ""))
    except ValueError:
        counts = {}
    return {"passed": result.get("exit_code") == 0 and counts == {"passed": 9, "total": 9},
            "artifact_id": artifact["id"], "sha256": artifact["sha256"], "exit_code": result.get("exit_code"),
            "reported_counts": counts, "policy": decision["unknown_status_policy"],
            "scope": "Frozen cases executed in a separate Docker workspace; no API request."}


async def campaign(args, directory):
    key = read_key()
    provider = DeepSeekProvider(api_key=key, model=args.model, thinking=True, reasoning_effort=args.reasoning_effort,
        timeout=180, max_output_tokens=args.max_output_tokens)
    web = DeepSeekWebProvider(api_key=key, timeout=40)
    del key
    policy = Policy(max_calls=args.max_calls, max_tasks=24, max_depth=4, max_children=8, max_web_requests=12,
        max_output_tokens=args.max_output_tokens, max_context_chars=120000, deadline_seconds=1200, tool_timeout=40)
    report = {"status": "RUNNING", "started_at": datetime.now(timezone.utc).isoformat(), "model": args.model,
              "reasoning_effort": args.reasoning_effort, "policy": asdict(policy), "goal": GOAL,
              "scope": "Guided live contract coverage, not an autonomous quality benchmark. No Git gateway, external messages or package installs."}
    root = Path(__file__).resolve().parents[1]
    report["source_sha256"] = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted((root / "maplatform").glob("*.py")) + [Path(__file__).resolve()]}
    def save():
        temp = directory / "report.tmp"
        temp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(directory / "report.json")
    save()
    db = directory / "live.sqlite"
    with ProcessLock(db):
        store, sandbox = Store(db), DockerSandbox()
        gateway = ToolGateway(store, sandbox, policy, search=web)
        controller = TerminalController(store, provider, gateway, policy=policy, new=True, demo=False, parallelism=4)
        stream_calls = {}
        def on_stream(event):
            now, cid = time.monotonic(), event["call_id"]
            item = stream_calls.setdefault(cid, {"task_id": event["task_id"], "owner": event["owner"], "started": now, "deltas": 0})
            if event["type"] == "ModelDelta":
                item.setdefault("first_delta", now)
                item["deltas"] += 1
            elif event["type"] == "ModelFinished":
                item.update(finished=now, status=event["status"])
        controller.on_stream = on_stream
        try:
            workflow = prepare_workflow(controller, policy)
            report.update(workflow_id=workflow["id"], session_id=controller.session["id"])
            save()
            controller.start()
            print(dumps({"stage": "reliability", "workflow_id": workflow["id"], "database": str(db)}), flush=True)
            previous = None
            while True:
                if controller.runner:
                    try:
                        await asyncio.wait_for(asyncio.shield(controller.runner), timeout=2)
                    except asyncio.TimeoutError:
                        pass
                snapshot = {"tasks": dict(Counter(t["status"] for t in controller.tasks())),
                    "calls": store.one("SELECT COUNT(*) n FROM llm_calls WHERE workflow_id=?", (workflow["id"],))["n"],
                    "operations": store.one("SELECT COUNT(*) n FROM operations WHERE workflow_id=?", (workflow["id"],))["n"]}
                if snapshot != previous:
                    print(dumps(snapshot), flush=True)
                    previous = snapshot
                fatal = store.one("SELECT error FROM operations WHERE workflow_id=? AND error IN ('WEB_AUTH','WEB_BALANCE')", (workflow["id"],))
                if fatal:
                    await controller.pause()
                    raise PlatformError(fatal["error"], "API access or balance requires attention; stopped further requests.")
                if not controller.busy:
                    break
            if controller.pending():
                report["pending_requests"] = [{"id": p["id"], "tool": p["tool_name"]} for p in controller.pending()]
            stage = reliability_audit(store, controller, workflow["id"], stream_calls)
            stage["external_counter"] = await external_counter_check(store, sandbox, stage)
            stage["checks"]["external_counter_matches_decision"] = stage["external_counter"]["passed"]
            stage["passed"] = all(stage["checks"].values())
            report.update(stage=stage, status="PASS" if stage["passed"] else "FAIL")
        except BaseException as exc:
            report["status"] = "INTERRUPTED" if isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError)) else "ERROR"
            report["error"] = {"code": exc.code} if isinstance(exc, PlatformError) else {"type": type(exc).__name__}
            raise
        finally:
            await controller.close()
            report["streaming_calls"] = stream_calls
            report["database_integrity"] = store.one("PRAGMA integrity_check")["integrity_check"]
            report["foreign_key_violations"] = store.all("PRAGMA foreign_key_check")
            report["total_token_usage"] = _token_usage(store.all("SELECT usage_json FROM llm_calls"))
            if report["database_integrity"] != "ok" or report["foreign_key_violations"]:
                report["status"] = "FAIL"
            report["ended_at"] = datetime.now(timezone.utc).isoformat()
            try:
                await sandbox.cleanup()
                report["containers_cleaned"] = True
            except PlatformError as exc:
                report["cleanup_error"] = exc.code
            save()
            store.close()
    print(dumps({"status": report["status"], "report": str(directory / "report.json"), "checks": report["stage"]["checks"], "usage": report["total_token_usage"]}), flush=True)
    return 0 if report["status"] == "PASS" else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, help="New private output directory; existing paths rejected")
    parser.add_argument("--model", default="deepseek-flash")
    parser.add_argument("--reasoning-effort", choices=("low", "high", "max"), default="low")
    parser.add_argument("--max-calls", type=int, default=90)
    parser.add_argument("--max-output-tokens", type=int, choices=(8192, 16384), default=16384)
    args = parser.parse_args()
    directory = Path(args.run_dir).resolve()
    directory.mkdir(parents=True, mode=0o700, exist_ok=False)
    try:
        return asyncio.run(campaign(args, directory))
    except PlatformError as exc:
        print(dumps({"error": exc.code}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
