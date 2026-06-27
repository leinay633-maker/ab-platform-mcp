"""远端 MCP 透传层。

用 MCP 官方 SDK 的 sse_client 连远端 MCP 服务(SSE transport，地址见环境变量 AB_MCP_SSE_URL),
负责:拉取远端既有工具清单、把本地工具调用转发成远端 tools/call。

远端协议(标准 MCP SSE transport):
- GET  /openapi/mcp/sse              建连,SSE 推 `event: endpoint` 给出 message URL
- POST /openapi/mcp/message?sessionId 发 JSON-RPC,返回 202,
                                      真正响应通过 SSE `event: message` 异步推回
sse_client 已处理 endpoint/id 匹配/心跳。

鉴权头(从环境变量读):
  Authorization: Bearer <token>、x-ab-business-id、x-ab-api-key
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any

from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.types import Tool


def _headers() -> dict[str, str]:
    token = os.environ["AB_MCP_AUTH_TOKEN"]
    return {
        "Authorization": f"Bearer {token}",
        "x-ab-business-id": os.environ.get("AB_MCP_BUSINESS_ID", "1"),
        "x-ab-api-key": os.environ["AB_MCP_API_KEY"],
    }


def _sse_url() -> str:
    return os.environ["AB_MCP_SSE_URL"]


@asynccontextmanager
async def remote_session():
    """打开一个到远端 MCP 的会话。

    每次调用新建一条 SSE 连接 + initialize。远端 SSE 30 分钟超时,
    短连接(每次工具调用现连现断)最简单、最稳,避免维护长连和重连状态机。
    """
    async with sse_client(url=_sse_url(), headers=_headers()) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


async def list_remote_tools() -> list[Tool]:
    """拉取远端工具清单(name/description/inputSchema)。"""
    async with remote_session() as session:
        result = await session.list_tools()
        return result.tools


async def call_remote_tool(name: str, arguments: dict[str, Any]) -> Any:
    """转发一次 tools/call,返回远端结果的文本内容(原样)。

    远端工具返回值被组里 McpMessageService 包成 text content,
    这里把 content 列表里的文本拼起来回传,保持与直连远端 MCP 一致。
    """
    async with remote_session() as session:
        result = await session.call_tool(name, arguments=arguments)
        parts: list[str] = []
        for item in result.content:
            text = getattr(item, "text", None)
            if text is not None:
                parts.append(text)
        if result.isError:
            joined = "\n".join(parts) if parts else "未知错误"
            raise RuntimeError(f"远端工具 {name} 调用失败: {joined}")
        return "\n".join(parts)
