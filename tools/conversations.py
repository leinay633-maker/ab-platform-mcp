"""对话历史工具:查某实验下问过的对话 + 取某次完整问答。

端点(后端 Agent 服务,/ab/agent/conversations*,X-Username 认证,已实测):
  GET /ab/agent/conversations?entity_id=X&limit=&offset=   列当前用户的对话(可按实验过滤)
  GET /ab/agent/conversations/{thread_id}                  取某对话的元信息 + 全部消息
"""

from __future__ import annotations

import agent_http


async def list_exp_conversations(
    experiment_id: int | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict:
    """列出当前用户的对话历史。传 experiment_id 则只看该实验下的。

    返回每条会话的 thread_id/title/创建与更新时间/消息数。
    用 thread_id 可再调 get_conversation 取完整问答。
    """
    qs = f"?limit={limit}&offset={offset}"
    if experiment_id:
        qs += f"&entity_id={experiment_id}"
    resp = await agent_http.get_json(f"/ab/agent/conversations{qs}")
    sessions = resp.get("sessions", [])
    return {
        "total": resp.get("total", len(sessions)),
        "conversations": [
            {
                "thread_id": s.get("thread_id"),
                "title": s.get("title"),
                "entity_id": s.get("entity_id"),
                "msg_count": s.get("msg_count"),
                "ctime": s.get("ctime"),
                "mtime": s.get("mtime"),
            }
            for s in sessions
        ],
    }


async def get_conversation(thread_id: str) -> dict:
    """取某次对话的完整内容(元信息 + 全部 user/assistant 消息)。"""
    resp = await agent_http.get_json(f"/ab/agent/conversations/{thread_id}")
    return {
        "thread_id": resp.get("thread_id"),
        "title": resp.get("title"),
        "entity_id": resp.get("entity_id"),
        "ctime": resp.get("ctime"),
        "mtime": resp.get("mtime"),
        "messages": [
            {"role": m.get("role"), "content": m.get("content")}
            for m in resp.get("messages", [])
        ],
    }
