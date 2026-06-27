"""网页 Agent 对话客户端(call-now / fetch-later)。

目标端点(组里 Python agents,/ab/agent/chat/*,X-Username 认证,已实测):
  POST /ab/agent/chat/stream                    发起对话,SSE 流,首帧 event: stream_id
  GET  /ab/agent/chat/stream/resume/{stream_id} 续流回放 + 实时
  GET  /ab/agent/chat/recovery/status/{id}      状态消歧 processing/completed/failed/not_found

SSE 两行式协议(与组里 chat.py 核实):每个事件两行
  event: <类型>\n
  data: <JSON>\n\n
事件类型:stream_id / token / thinking / tool_* / heartbeat / round_reset / done / error / not_active

完整回答 = 顺序拼接所有 token.content;遇 round_reset 清空;thinking/tool_*/heartbeat 不计入正文。

异常处理对应组里文档《网页Agent对话转发-实现方案.md》第五节 R1-R11:
  R1  stream_id 可能不发(DB故障)+ 服务端每10s心跳 → 不能靠 read timeout,用挂钟总时限兜底
  R2/R4 not_active 三义 → 查 recovery/status 消歧
  R3  resume 空闲读超时 = 还在跑,返回 running
  R5  completed ≠ 有效:识别占位符 / 空串
  R10 真卡死时永远 running → 用 started_at_ms 累计时长判 stalled
  R11 experiment_id 必须 >0(agent 端 `not 0` 会静默吞)
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Optional

import httpx

import agent_http

# 生成中报错会伪装成 completed + 这些占位符 / 空串(R5)
_PLACEHOLDERS = ("⚠️ 用户已终止生成", "⚠️ 模型输出为空", "⚠️ 生成过程中出现错误")


def _start_wall_clock_s() -> float:
    return float(os.environ.get("AGENT_START_WALL_CLOCK_S", "20"))


def _poll_read_timeout_s() -> float:
    return float(os.environ.get("AGENT_POLL_READ_TIMEOUT_S", "30"))


def poll_max_total_min() -> float:
    return float(os.environ.get("AGENT_POLL_MAX_TOTAL_MIN", "30"))


@dataclass
class PollResult:
    state: str  # running / completed / failed / not_active
    answer: Optional[str] = None
    latest_thinking: Optional[str] = None
    thinking_full: Optional[str] = None  # 完成时:本轮所有 thinking 段拼接(简单任务可能为空)
    full_stream: Optional[str] = None  # 完成时:全程所有 token 拼接(含思考性文字 + 最终报告)
    split_idx: Optional[int] = None  # full_stream 里"最后一次工具调用之后"的字符位置,用于粗切思考/正文
    error_msg: Optional[str] = None


def _iter_sse_events(lines):
    """把两行式 SSE 行流配对成 (event, data_str)。

    先记住 event 行的类型,下一条 data 行才知道归属。
    """
    cur_event = None
    for raw in lines:
        line = raw.rstrip("\n")
        if line.startswith("event:"):
            cur_event = line[len("event:"):].strip()
        elif line.startswith("data:"):
            data = line[len("data:"):].strip()
            yield cur_event, data


async def start_conversation(
    message: str,
    thread_id: str,
    ext_info: str,
    space: str = "",
    entity_id: int = 0,
) -> str:
    """发起对话,读到首帧 stream_id 即返回(不等结果)。

    entity_id: 实验ID,落到 agent_session.entity_id,让该会话能在实验页面下被筛到。
    R1: 用挂钟总时限兜底——stream_id 可能因 DB 故障不发,但服务端心跳不停,
        readline 永不空闲超时,必须主动在超时后断开。
    R11: HTTP 500(inject 阶段故障)在这里被 raise_for_status 干净捕获。
    """
    url = agent_http.base_url() + "/ab/agent/chat/stream"
    body = {
        "message": message,
        "thread_id": thread_id,
        "ext_info": ext_info,  # 已是 JSON 字符串
        "space": space or "",
        "entity_id": entity_id,
    }
    headers = agent_http.headers(
        {"Content-Type": "application/json", "Accept": "text/event-stream"}
    )

    deadline_s = _start_wall_clock_s()
    timeout = httpx.Timeout(connect=5.0, read=deadline_s + 5, write=5.0, pool=5.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream("POST", url, json=body, headers=headers) as resp:
            if resp.status_code == 409:
                raise RuntimeError("AGENT_BUSY: 上一条消息还在处理中,请稍后或换新会话")
            resp.raise_for_status()

            import time

            start = time.monotonic()
            # 边读边解析:读到 stream_id 立刻返回并断开连接,不能等整个流读完
            # (SSE 心跳不断,流不会自然结束),挂钟超时兜底 R1。
            cur_event = None
            async for raw in resp.aiter_lines():
                if time.monotonic() - start > deadline_s:
                    raise RuntimeError(
                        "NO_STREAM_ID: 超时未获得 stream_id(可能后端落库异常),请重试"
                    )
                line = raw.rstrip("\n")
                if line.startswith("event:"):
                    cur_event = line[len("event:"):].strip()
                elif line.startswith("data:"):
                    data = line[len("data:"):].strip()
                    if cur_event == "stream_id":
                        return json.loads(data)["stream_id"]
                    if cur_event == "error":
                        raise RuntimeError(f"Agent 报错: {data}")
    raise RuntimeError("NO_STREAM_ID: 任务发起异常,未获得 stream_id,请重试")


async def poll_conversation(stream_id: str) -> PollResult:
    """轮询 resume:累积全程所有 token(思考性文字 + 最终报告都在 token 通道)。

    重要:这个 Agent 不发独立 thinking 事件,思考过程混在 token 流里。
    所以不按 round_reset 清空,而是全程累积所有 token = full_stream;
    用"最后一次工具调用(tool_end)之后"作为切分点(split_idx),粗分思考/正文。

    answer 字段仍给"最后一轮 token"(round_reset 后的),兼容旧逻辑;
    full_stream/split_idx 给完整流和切分点,供工具层分思考/正文。
    R3: 空闲读超时 = 任务还在跑,返回 running。
    """
    url = agent_http.base_url() + f"/ab/agent/chat/stream/resume/{stream_id}"
    headers = agent_http.headers({"Accept": "text/event-stream"})
    timeout = httpx.Timeout(
        connect=5.0, read=_poll_read_timeout_s(), write=5.0, pool=5.0
    )
    answer: list[str] = []  # 最后一轮(round_reset 后)token,兼容旧 answer 语义
    all_tokens: list[str] = []  # 全程所有 token,不清空
    thinkings: list[str] = []
    split_pos = 0  # 最后一次 tool_end 时,all_tokens 已累积的字符数
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream("GET", url, headers=headers) as resp:
                if resp.status_code != 200:
                    return PollResult(state="running")
                # 两行式 SSE:event 行和 data 行跨多次 aiter_lines 到达,
                # cur_event 必须在循环外保持(不能每行 new 一个解析器)。
                cur_event = None
                async for raw in resp.aiter_lines():
                    line = raw.rstrip("\n")
                    if line.startswith("event:"):
                        cur_event = line[len("event:"):].strip()
                        # 工具调用结束 → 记切分点(正文在最后一次工具之后)
                        if cur_event == "tool_end":
                            split_pos = sum(len(t) for t in all_tokens)
                        continue
                    if not line.startswith("data:"):
                        continue
                    data = line[len("data:"):].strip()
                    event = cur_event
                    if event == "not_active":
                        return PollResult(state="not_active")
                    if event == "done":
                        full = "".join(all_tokens)
                        return PollResult(
                            state="completed",
                            answer="".join(answer),
                            thinking_full="\n".join(t for t in thinkings if t) or None,
                            full_stream=full,
                            split_idx=split_pos,
                        )
                    if event == "error":
                        return PollResult(state="failed", error_msg=data)
                    if event == "round_reset":
                        answer.clear()  # answer 仍只保留最后一轮(兼容)
                    elif event == "token":
                        try:
                            c = json.loads(data).get("content", "")
                            answer.append(c)
                            all_tokens.append(c)
                        except json.JSONDecodeError:
                            pass
                    elif event == "thinking":
                        try:
                            c = json.loads(data).get("content")
                            if c:
                                thinkings.append(c)
                        except json.JSONDecodeError:
                            pass
                    # tool_*/todo/heartbeat/notification 不计入正文
        # 流自然结束但没读到 done(少见):当作仍在跑
        return PollResult(state="running", latest_thinking=_last(thinkings))
    except (httpx.ReadTimeout, httpx.ConnectTimeout):
        # R3: 有界读超时 = 任务还在跑
        return PollResult(state="running", latest_thinking=_last(thinkings))
    except Exception:
        return PollResult(state="running", latest_thinking=_last(thinkings))


def _last(items: list[str]) -> Optional[str]:
    return items[-1] if items else None


async def recovery_status(stream_id: str) -> str:
    """消歧:recovery/status,返回 processing/completed/failed/not_found。"""
    try:
        resp = await agent_http.get_json(
            f"/ab/agent/chat/recovery/status/{stream_id}", timeout=8.0
        )
        return resp.get("status") or resp.get("data", {}).get("status") or "not_found"
    except Exception:
        return "not_found"


def is_suspicious_answer(answer: Optional[str]) -> bool:
    """R5: completed 不等于有效结果。占位符 / 空串 / 极短都可疑。"""
    if answer is None or len(answer.strip()) < 10:
        return True
    return any(p in answer for p in _PLACEHOLDERS)
