"""执行详情工具:复刻平台「Agent 对话调试器」能力。

数据源:GET /ab/agent/debug/thread/{thread_id}
  从 LangGraph checkpoint 读完整消息链(含工具调用 args、工具结果、思考过程、
  每步 duration_ms、token usage、status)。运行中和完成后都能读
  (按 thread_id,不像 resume 流完成后会失效)。

返回三个层次:
  1. 执行统计(stats):消息数/各类型计数/工具调用次数/成功失败/总耗时/各工具耗时/token
  2. 思考过程 + 最终报告正文(thinking / final_report)
  3. 诊断明细(diagnose=True 时):每个工具的 args(SQL 全文)、结果摘要、报错
"""

from __future__ import annotations

import json
import re

import agent_http


def _extract_exp_id(d: dict, messages: list[dict]):
    """从 debug/thread 返回里抓实验ID:优先 metadata.entity_id,
    其次从 ext_info 的 expId,再次从 thread_id(ai_<expid>_xxx 格式)。
    """
    meta = d.get("metadata") or {}
    for k in ("entity_id", "expId", "exp_id"):
        v = meta.get(k)
        if v:
            return v
    # 从 ext_info / 消息内容里找 "expId": 73312 这种
    blob = json.dumps(d, ensure_ascii=False)
    m = re.search(r'"expId"\s*[:=]\s*"?(\d+)', blob)
    if m:
        return m.group(1)
    # thread_id 形如 ai_73312_178...
    tid = d.get("thread_id", "")
    m = re.match(r"ai_(\d+)_", tid)
    if m:
        return m.group(1)
    return None

_LOCAL_TOOLS = {  # 本地分析类工具(report 之外的辅助),不计入"最终报告"
    "read_file", "write_todos", "bash",
}


async def _fetch_thread(thread_id: str) -> dict:
    resp = await agent_http.get_json(
        f"/ab/agent/debug/thread/{thread_id}", timeout=60.0
    )
    return resp


def _summarize(messages: list[dict]) -> dict:
    """从消息链汇总执行统计。"""
    by_type: dict[str, int] = {}
    tool_calls = 0
    tool_ok = 0
    tool_fail = 0
    tool_durations: list[dict] = []  # 每个工具: name/duration_ms/status
    llm_durations: list[int] = []
    total_in_tokens = 0
    total_out_tokens = 0
    running_step = None

    for m in messages:
        t = m.get("type", "?")
        by_type[t] = by_type.get(t, 0) + 1
        if m.get("tool_calls"):
            tool_calls += len(m["tool_calls"])
        if t == "tool":
            st = m.get("status", "")
            if st == "success":
                tool_ok += 1
            elif st:
                tool_fail += 1
            tool_durations.append({
                "tool": m.get("tool_name", ""),
                "duration_ms": m.get("duration_ms"),
                "status": st,
            })
        if t == "ai" and m.get("duration_ms"):
            llm_durations.append(m["duration_ms"])
        usage = m.get("usage_metadata") or {}
        total_in_tokens += usage.get("input_tokens", 0) or 0
        total_out_tokens += usage.get("output_tokens", 0) or 0
        if m.get("is_running") or m.get("status") == "running":
            running_step = m.get("tool_name") or m.get("type")

    total_ms = sum(d["duration_ms"] or 0 for d in tool_durations) + sum(llm_durations)
    return {
        "message_count": len(messages),
        "by_type": by_type,
        "tool_calls": tool_calls,
        "tool_success": tool_ok,
        "tool_failed": tool_fail,
        "tool_durations": tool_durations,
        "llm_call_count": len(llm_durations),
        "total_tokens": {"input": total_in_tokens, "output": total_out_tokens},
        "total_duration_ms": total_ms,
        "total_duration_human": f"{total_ms/1000:.1f}s" if total_ms else None,
        "is_running": running_step is not None,
        "running_step": running_step,
    }


def _extract_thinking_and_report(messages: list[dict]) -> tuple[str, str]:
    """思考过程 = 所有 ai 消息的 thinking + 非最终的 text;
    最终报告 = 最后一条 ai 消息的 content(通常是完整报告)。
    """
    thinking_parts: list[str] = []
    ai_contents: list[str] = []
    for m in messages:
        if m.get("type") != "ai":
            continue
        th = m.get("thinking") or m.get("thinking_from_content")
        if th:
            thinking_parts.append(th)
        c = (m.get("content") or "").strip()
        if c:
            ai_contents.append(c)
    # 最后一段 ai content 视为最终报告;其余 ai content 归入思考/执行过程
    final_report = ai_contents[-1] if ai_contents else ""
    if len(ai_contents) > 1:
        thinking_parts = ai_contents[:-1] + thinking_parts
    thinking = "\n\n".join(t for t in thinking_parts if t)
    return thinking, final_report


def _diagnose(messages: list[dict]) -> list[dict]:
    """诊断明细:每个工具调用的入参(SQL全文)、结果摘要、报错。"""
    out: list[dict] = []
    # 先建 tool_call_id → args 映射
    call_args: dict[str, dict] = {}
    for m in messages:
        for tc in (m.get("tool_calls") or []):
            call_args[tc.get("id", "")] = {"name": tc.get("name"), "args": tc.get("args", {})}
    for m in messages:
        if m.get("type") != "tool":
            continue
        cid = m.get("tool_call_id", "")
        info = call_args.get(cid, {})
        content = str(m.get("content", ""))
        out.append({
            "tool": m.get("tool_name", "") or info.get("name", ""),
            "status": m.get("status", ""),
            "duration_ms": m.get("duration_ms"),
            "args": info.get("args", {}),  # 含 SQL 全文
            "result_preview": content[:500],
            "is_error": m.get("status") not in ("success", "", None),
        })
    return out


async def get_run_details(thread_id: str, diagnose: bool = False, experiment_id=None) -> dict:
    """取某次对话的完整执行详情(复刻 Agent 对话调试器)。

    thread_id 来自 start_agent_analysis 的返回,或 list_exp_conversations。
    运行中调 → 看进度(is_running + 已完成步骤);完成后调 → 看全部。
    diagnose=True → 额外返回每个工具的 SQL 入参/结果/报错,用于诊断 skill 跑挂。
    experiment_id → 传了用于拼 chat_url(debug/thread 不一定带实验ID,mcp-local 类 thread 需显式传)。
    """
    d = await _fetch_thread(thread_id)
    messages = d.get("messages", [])
    if not messages:
        return {"status": "not_found", "hint": f"未找到 thread {thread_id} 的执行记录"}

    stats = _summarize(messages)
    thinking, final_report = _extract_thinking_and_report(messages)
    exp_id = experiment_id or _extract_exp_id(d, messages)

    out: dict = {
        "thread_id": thread_id,
        "experiment_id": exp_id,
        "chat_url": agent_http.chat_url(exp_id, thread_id) if exp_id else None,
        "status": "running" if stats["is_running"] else "completed",
        "stats": stats,
        "thinking_process": thinking or None,
        "final_report": final_report or None,
        "_instructions_for_cc": (
            "这是 Agent 执行详情(等价平台「对话调试器」)。给用户呈现时:"
            "①先给【执行统计】(总耗时、工具调用次数/成功失败、各 SQL 耗时、token);"
            "②【思考与执行过程】(thinking_process,英文请翻译成中文,完整呈现不要省略);"
            "③【最终报告】(final_report,若含 ```ab-table JSON 块请转成 markdown 表格)。"
            "若 status=running 说明还在跑,告诉用户当前进度(running_step)和已完成步骤。"
        ),
    }
    if diagnose:
        out["diagnostics"] = _diagnose(messages)
        out["_instructions_for_cc"] += (
            " diagnostics 含每个工具的 SQL 入参/结果/报错——"
            "若用户问'为什么挂了/哪出错',据此定位(没读skill?SQL写错?权限?数据空?哪步报错?)。"
        )
    return out
