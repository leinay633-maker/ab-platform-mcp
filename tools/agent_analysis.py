"""对话转发的两个 MCP 工具:start_agent_analysis / get_agent_analysis。

call-now / fetch-later 模式:工具1 点火拿 stream_id,工具2 取货 + 看火候 + 处理意外。
"""

from __future__ import annotations

import json
import time
import uuid

import agent_chat
import agent_http


async def start_agent_analysis(
    message: str,
    experiment_id: int,
    start_date: str | None = None,
    end_date: str | None = None,
    base_group_id: str | None = None,
    exp_group_id_list: list[str] | None = None,
    space: str = "",
) -> dict:
    """向网页 Agent 发起一次实验分析对话(异步),返回 stream_id。

    实验上下文 + 时间范围都塞进 ext_info(不是顶层字段)。
    """
    # R11: expId 必须 >0,否则 agent 端 `not 0` 静默吞、不注入上下文
    if not experiment_id or experiment_id <= 0:
        raise ValueError("experiment_id 必须为正整数")

    ext: dict = {"expId": experiment_id}
    if start_date:
        ext["startTime"] = start_date
    if end_date:
        ext["endTime"] = end_date
    if base_group_id is not None:
        ext["baseGroupId"] = base_group_id
    if exp_group_id_list:
        ext["expGroupIdList"] = exp_group_id_list

    thread_id = f"mcp-local-{uuid.uuid4().hex[:8]}"
    stream_id = await agent_chat.start_conversation(
        message=message,
        thread_id=thread_id,
        ext_info=json.dumps(ext, ensure_ascii=False),
        space=space,
        entity_id=experiment_id,  # 落到 agent_session,使会话能在该实验页面下被筛到
    )
    return {
        "stream_id": stream_id,
        "thread_id": thread_id,
        "started_at_ms": int(time.time() * 1000),
        "chat_url": agent_http.chat_url(experiment_id, thread_id),
        "hint": (
            "分析已发起。请用 get_run_details(thread_id) 看进度与结果(运行中/完成后都能用)。"
            "听视频等非预计算分析可能需 15-25 分钟。"
            "chat_url 是这次对话的网页聊天页链接,可在浏览器打开查看该会话。"
        ),
    }


async def get_agent_analysis(
    stream_id: str,
    started_at_ms: int | None = None,
    wait: bool = False,
) -> dict:
    """凭 stream_id 查进度与结果。

    wait=False(默认):快速返回当前状态(running/completed/...),靠多次轮询。
    wait=True:内部续读直到任务完成(或读超时),一次性拿全【完整 thinking + 完整正文】。
              适合简单/中等任务、或你愿意等结果一次到位的场景。

    返回 status: running / completed / failed / stalled / lost。
    completed 时返回 answer(正式内容)+ thinking(思考过程,简单任务可能为空)。
    """
    r = await agent_chat.poll_conversation(stream_id)

    # wait 模式:只要还活着就继续续读,直到完成/失败/读超时
    if wait:
        import asyncio

        deadline = None
        if started_at_ms is not None:
            deadline = started_at_ms / 1000 + agent_chat.poll_max_total_min() * 60
        while r.state in ("running", "not_active"):
            if deadline and time.time() > deadline:
                break
            # not_active 但后端还在 processing → 等一下再续读(recovery 会重建 buffer)
            if r.state == "not_active":
                st = await agent_chat.recovery_status(stream_id)
                if st == "completed":
                    again = await agent_chat.poll_conversation(stream_id)
                    if again.state == "completed":
                        r = again
                        break
                    return {
                        "status": "completed",
                        "hint": "分析已完成,但结果缓存可能已过期,请到网页查看该会话或重新发起。",
                    }
                if st in ("failed",):
                    return {"status": "failed", "error": "后端标记为失败"}
                if st == "not_found":
                    return {
                        "status": "lost",
                        "hint": "未找到该任务(可能已过期/未成功发起),请重新发起。",
                    }
                await asyncio.sleep(3)
            r = await agent_chat.poll_conversation(stream_id)

    if r.state == "completed":
        return _completed(r)

    if r.state == "failed":
        return {"status": "failed", "error": r.error_msg}

    if r.state == "running":
        # R10: 真卡死时永远 running,用 started_at_ms 累计时长兜底判死
        if started_at_ms is not None:
            elapsed_min = (time.time() * 1000 - started_at_ms) / 60000
            if elapsed_min > agent_chat.poll_max_total_min():
                return {
                    "status": "stalled",
                    "latest_thinking": r.latest_thinking,
                    "hint": (
                        f"分析超过 {agent_chat.poll_max_total_min():.0f} 分钟仍未完成,"
                        "疑似卡死,建议用 start_agent_analysis 重新发起。"
                    ),
                }
        return {
            "status": "running",
            "latest_thinking": r.latest_thinking,
            "hint": "分析仍在进行,请稍后再次调用 get_agent_analysis(带上 started_at_ms)。",
        }

    # not_active → 查 recovery/status 消歧(R2/R4)
    st = await agent_chat.recovery_status(stream_id)
    if st == "completed":
        again = await agent_chat.poll_conversation(stream_id)
        if again.state == "completed":
            return _completed(again)
        return {
            "status": "completed",
            "hint": "分析已完成,但结果缓存可能已过期,请到网页查看该会话或重新发起。",
        }
    if st == "processing":
        return {
            "status": "running",
            "hint": "任务仍在后台(或正在自动恢复),请稍后再查;或用 wait=True 等结果一次到位。",
        }
    if st == "failed":
        return {"status": "failed", "error": "后端标记为失败"}
    return {
        "status": "lost",
        "hint": "未找到该任务(可能已过期/未成功发起),请用 start_agent_analysis 重新发起。",
    }


def _completed(r) -> dict:
    """组装 completed 返回:思考过程 + 最终报告正文分开,并附给 CC 的处理指令。

    思考过程混在 token 流里(full_stream),用 split_idx(最后一次工具调用后)粗切:
    切分点之前 = 思考/执行过程,之后 = 最终报告正文。
    切分仅供参考,不强求精确(用户自己看)。
    """
    full = r.full_stream
    answer = r.answer  # 最后一轮 token,通常≈最终报告

    out: dict = {"status": "completed"}

    if full and r.split_idx and 0 < r.split_idx < len(full):
        out["thinking_process"] = full[: r.split_idx].strip()
        out["final_report"] = full[r.split_idx:].strip()
    else:
        # 没切分点(无工具调用/数据异常):全给 final_report,思考用 thinking_full 兜底
        out["thinking_process"] = (r.thinking_full or "").strip() or None
        out["final_report"] = (answer or full or "").strip()

    out["_instructions_for_cc"] = (
        "把以下两部分【完整】呈现给用户,不要省略:"
        "①【思考与执行过程】= thinking_process,通常是英文,请完整翻译成中文再展示;"
        "②【最终分析报告】= final_report,若其中含 ```ab-table 的 JSON 代码块,"
        "请转换成好看的 markdown 表格展示(指标/各组取值/diff/pValue 等),不要原样贴 JSON。"
        "两部分都要给,先思考过程后报告。"
    )

    report = out.get("final_report")
    if agent_chat.is_suspicious_answer(report):
        out["note"] = (
            "报告正文疑似无效(占位符或空/极短输出,可能生成中报错)。"
            "建议到网页查看该会话或重新发起。"
        )
    return out
