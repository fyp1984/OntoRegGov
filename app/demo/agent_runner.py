"""自查任务 · 智能体逐项自动执行（demo 旁路模块）。

大白话：把「智能预检」那套 OpenClaw 智能体取证流水线，按"自查任务"的粒度
逐项跑起来——每个检查项一次智能体会话（取证 + 三档判定），结果实时回写
selfcheck_item_state，并同步刷新条线进度、任务完成度与风险分级，让执行
工作台与智能体共用同一份数据。

设计约束：
- 与主平台解耦：services 层在函数内惰性 import，导入失败即降级（永不 5xx）。
- 运行态持久化在 demo_state（重启不丢历史）；执行线程随进程消亡，
  重启后仍为 running 的运行由 recover_stale() 标记为中断。
- 同一任务同时只允许一个进行中的运行（防并发写同一批检查项）。
- 判定映射：pass→符合 / partial→部分符合 / fail→不符合 /
  missing·manual→需补充（转人工，与三步主链「低置信或高风险转人工」一致）。
"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime
from pathlib import Path

from . import store

RUNS_INDEX = "agent_runs_index"        # demo_state: {runId: brief}
RUN_PREFIX = "agent_run:"              # demo_state: 完整运行态
_ACTIVE_BY_TASK = "agent_run_active"   # demo_state: {taskId: runId}

# 证据目录默认值：项目 samples/selfcheck-evidence（与智能预检页共用素材）
DEFAULT_EVIDENCE_DIR = str(
    Path(__file__).resolve().parent.parent.parent / "samples" / "selfcheck-evidence"
).replace("\\", "/")

RESULT_MAP = {"pass": "pass", "partial": "partial", "fail": "fail",
              "missing": "supplement", "manual": "supplement"}

_LOCK = threading.Lock()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _save_run(run: dict) -> None:
    store.set_state(RUN_PREFIX + run["runId"], run)
    idx = store.get_state(RUNS_INDEX, {}) or {}
    idx[run["runId"]] = {"runId": run["runId"], "taskId": run["taskId"],
                         "status": run["status"], "done": run["done"],
                         "total": run["total"], "startedAt": run["startedAt"],
                         "finishedAt": run.get("finishedAt")}
    store.set_state(RUNS_INDEX, idx)


def get_run(run_id: str) -> dict | None:
    return store.get_state(RUN_PREFIX + run_id, None)


def list_runs(task_id: str) -> list[dict]:
    idx = store.get_state(RUNS_INDEX, {}) or {}
    out = [v for k, v in idx.items() if v.get("taskId") == task_id]
    return sorted(out, key=lambda x: x.get("startedAt") or "", reverse=True)


def recover_stale() -> None:
    """进程启动时可调用：把遗留 running 运行标记为中断（线程已随旧进程消亡）。"""
    idx = store.get_state(RUNS_INDEX, {}) or {}
    active = store.get_state(_ACTIVE_BY_TASK, {}) or {}
    changed = False
    for rid, brief in list(idx.items()):
        if brief.get("status") != "running":
            continue
        run = store.get_state(RUN_PREFIX + rid, None)
        if not run:
            continue
        run.update(status="error", error="服务重启导致执行中断，请重新发起",
                   finishedAt=_now())
        _save_run(run)
        changed = True
    if changed:
        # 清掉仍指向中断运行的 active 标记
        for tid, rid in list(active.items()):
            b = idx.get(rid) or {}
            if b.get("status") != "running":
                active.pop(tid, None)
        store.set_state(_ACTIVE_BY_TASK, active)


def start(task_id: str, codes: list[str], directory: str = "",
          doc: str = "", user_key: str = "default") -> dict:
    """创建并后台执行一次逐项智能体自查。返回运行记录（含 runId）。"""
    with _LOCK:
        active = store.get_state(_ACTIVE_BY_TASK, {}) or {}
        cur = active.get(task_id)
        if cur:
            b = (store.get_state(RUNS_INDEX, {}) or {}).get(cur) or {}
            if b.get("status") == "running":
                return {"error": "该任务已有进行中的智能体执行，请等待完成或刷新查看进度",
                        "runId": cur}
        run_id = "tar-" + uuid.uuid4().hex[:8]
        run = {
            "runId": run_id, "taskId": task_id, "codes": list(codes),
            "dir": (directory or "").strip() or DEFAULT_EVIDENCE_DIR,
            "doc": doc, "userKey": user_key,
            "status": "running", "startedAt": _now(), "finishedAt": None,
            "total": len(codes), "done": 0, "items": [], "error": None,
            "fileCount": 0, "agentId": None,
        }
        active[task_id] = run_id
        store.set_state(_ACTIVE_BY_TASK, active)
        _save_run(run)
    t = threading.Thread(target=_execute, args=(run_id,),
                         daemon=True, name=f"task-agent-{run_id}")
    t.start()
    return run


def _finish(run: dict, status: str, error: str = "") -> None:
    run.update(status=status, finishedAt=_now(), error=error or run.get("error"))
    _save_run(run)
    active = store.get_state(_ACTIVE_BY_TASK, {}) or {}
    if active.get(run["taskId"]) == run["runId"]:
        active.pop(run["taskId"], None)
        store.set_state(_ACTIVE_BY_TASK, active)


def _writeback(task_id: str, code: str, item: dict) -> None:
    """单项结果回写检查项状态表 + 刷新条线/任务进度。"""
    sid = f"it-{task_id}-{code}"
    exists = store.q1("SELECT * FROM selfcheck_item_state WHERE state_id=?", (sid,))
    status = RESULT_MAP.get(item.get("result", "manual"), "supplement")
    evs = [{"name": f, "status": "provided"} for f in (item.get("evidenceFiles") or [])[:8]]
    note_bits = [f"智能体自动执行（{item.get('result', 'manual')}）"]
    if item.get("summary"):
        note_bits.append(item["summary"])
    gaps = item.get("gaps") or []
    if gaps:
        note_bits.append("差距：" + "；".join(gaps[:2]))
    rem = item.get("remediation") or []
    if rem:
        note_bits.append("建议：" + "；".join(rem[:2]))
    store.insert("selfcheck_item_state", {
        "state_id": sid, "task_id": task_id, "check_code": code,
        "line_code": (exists or {}).get("line_code") or "",
        "applicability": (exists or {}).get("applicability") or "applicable",
        "status": status,
        "owner": (exists or {}).get("owner") or "agent",
        "has_policy": 1 if status in ("pass", "partial") else 0,
        "evidence_json": json.dumps(evs, ensure_ascii=False),
        "actual_value": (item.get("summary") or "")[:120] or None,
        "note": " ｜ ".join(note_bits)[:400],
        "updated_at": _now()})
    _refresh_progress(task_id)


def _refresh_progress(task_id: str) -> None:
    """按检查项执行完成度刷新任务 progress / risk / 条线 section 进度。"""
    items = store.q("SELECT line_code,status FROM selfcheck_item_state WHERE task_id=?", (task_id,))
    if not items:
        return
    done = sum(1 for i in items if i["status"] in ("pass", "partial", "fail"))
    progress = round(100 * done / len(items))
    by = {}
    for i in items:
        by[i["status"]] = by.get(i["status"], 0) + 1
    fail = by.get("fail", 0)
    partial = by.get("partial", 0)
    risk = "high" if fail >= 3 else ("medium" if fail or partial else "low")
    store.x("UPDATE selfcheck_task SET progress=?,risk_level=?,updated_at=? WHERE task_id=?",
            (progress, risk, _now(), task_id))
    for line in {i["line_code"] for i in items if i["line_code"]}:
        sub = [i for i in items if i["line_code"] == line]
        lp = round(100 * sum(1 for i in sub if i["status"] in ("pass", "partial", "fail")) / len(sub))
        st = "done" if lp >= 100 else ("in_progress" if lp > 0 else "pending")
        store.x("UPDATE selfcheck_section SET progress=?,status=? WHERE task_id=? AND line_code=?",
                (lp, st, task_id, line))


def _execute(run_id: str) -> None:
    run = get_run(run_id) or {}
    if not run:
        return
    try:
        from ..services import selfcheck_ai, openclaw_svc  # 惰性：demo 与主平台解耦
    except Exception as e:  # noqa: BLE001
        _finish(run, "error", f"智能体服务模块不可用：{str(e)[:120]}")
        return

    try:
        h = openclaw_svc.ensure_running()
        if not h.get("ok"):
            _finish(run, "error", f"智能体服务不可达：{h.get('error', '')}（可稍后重试或改用手工录入）")
            return
        agent = openclaw_svc.agent_id_for(run.get("userKey", "default"))
        openclaw_svc.ensure_agent(run.get("userKey", "default"))
        run["agentId"] = agent

        listing = selfcheck_ai.list_files(run["dir"])
        if not listing["ok"]:
            _finish(run, "error", listing["error"])
            return
        files = listing["files"]
        if not files:
            _finish(run, "error", f"证据目录中没有可检查的文件：{run['dir']}")
            return
        run["fileCount"] = len(files)
        _save_run(run)

        doc = run.get("doc") or "jg24"
        doc_no = selfcheck_ai.DOC_LABELS.get(doc, doc)
        for code in run["codes"]:
            item = {"checkCode": code}
            try:
                full = selfcheck_ai.fetch_check_full(code)
                full.setdefault("checkCode", code)
                item["title"] = full.get("title", "")
                prompt = selfcheck_ai.build_prompt(full, run["dir"], doc_no, files)
                reply = openclaw_svc.chat(agent, prompt,
                                          session_user=f"taskagent:{run['taskId']}:{run['runId']}",
                                          timeout=900.0, temperature=0.0, max_retries=1)
                if not reply.get("ok"):
                    item.update(result="manual", summary="智能体调用失败，转人工",
                                error=reply.get("error", ""), elements=[], gaps=[], remediation=[])
                else:
                    parsed = openclaw_svc.parse_json_reply(reply["content"])
                    if isinstance(parsed, dict):
                        item.update(
                            result=parsed.get("result", "manual"),
                            confidence=parsed.get("confidence"),
                            summary=parsed.get("summary", ""),
                            elements=parsed.get("elements", []),
                            missingEvidence=parsed.get("missingEvidence", []),
                            gaps=parsed.get("gaps", []),
                            remediation=parsed.get("remediation", []),
                            readFiles=parsed.get("readFiles", []),
                            evidenceFiles=sorted({ef for e in parsed.get("elements", [])
                                                  for ef in (e.get("evidenceFiles") or [])}))
                    else:
                        item.update(result="manual", summary="智能体回复无法解析，转人工复核",
                                    raw=(reply.get("content") or "")[:500], elements=[])
            except Exception as e:  # noqa: BLE001 — 单项失败不中断整批
                item.update(result="manual", summary=f"执行异常：{str(e)[:120]}",
                            elements=[], gaps=[], remediation=[])
            run["items"].append(item)
            run["done"] += 1
            _save_run(run)
            try:
                _writeback(run["taskId"], code, item)
            except Exception:  # noqa: BLE001
                pass

        _finish(run, "done")
    except Exception as e:  # noqa: BLE001
        _finish(run, "error", str(e)[:300])
