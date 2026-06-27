"""网页 Agent / skill 端点的共享 HTTP 客户端。

这些端点是后端 Agent 服务(前缀 /ab/agent),认证看 X-Username。
服务地址通过环境变量 AB_AGENT_BASE_URL 配置(见 .env.example)。
"""

from __future__ import annotations

import os

import httpx


def base_url() -> str:
    base = os.environ.get("AB_AGENT_BASE_URL")
    if not base:
        raise RuntimeError("请在 .env 配置 AB_AGENT_BASE_URL（Agent 服务地址）")
    return base.rstrip("/")


def username() -> str:
    return os.environ.get("AB_AGENT_USERNAME", "agile")


def chat_url(experiment_id, thread_id: str) -> str | None:
    """拼实验对话页(聊天框)链接,可在浏览器打开该会话。
    格式来自平台前端:experimentContent/{expid}?tab=3&aiChat=1&shareThread={thread}
    需 experiment_id(=发起时的 entity_id)和 thread_id。
    """
    if not experiment_id or not thread_id:
        return None
    return (f"{base_url()}/#/experiment/experimentContent/{experiment_id}"
            f"?tab=3&aiChat=1&shareThread={thread_id}")


def headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    h = {"X-Username": username()}
    if extra:
        h.update(extra)
    return h


async def post_json(path: str, payload: dict, timeout: float = 20.0) -> dict:
    """POST JSON 到 /ab/agent 下的端点,返回解析后的 dict。"""
    url = base_url() + path
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            url, json=payload, headers=headers({"Content-Type": "application/json"})
        )
        resp.raise_for_status()
        return resp.json()


async def get_json(path: str, timeout: float = 20.0) -> dict:
    """GET /ab/agent 下的端点,返回解析后的 dict。"""
    url = base_url() + path
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(url, headers=headers())
        resp.raise_for_status()
        return resp.json()
