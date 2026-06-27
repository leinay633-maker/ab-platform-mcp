"""ab-platform 本地 MCP server(stdio)。

= 远端组 MCP 的 14 个工具透传 + 本地新增工具(对话转发 / 换 skill)。

用 MCP 低层 Server API(不是 FastMCP 装饰器):因为远端 14 个工具是
运行时从远端拉取的动态清单,需要在 list_tools / call_tool 里动态分发。

工具分两类:
  - 远端工具(create_experiment 等 14 个):透传到远端 MCP(relay.py)
  - 本地工具:start_agent_analysis(发起)/ get_run_details(取执行详情·复刻调试器)/
    list_exp_conversations(找历史)/ sync_skill / list_skills
"""

from __future__ import annotations

import asyncio
import json

import dotenv
import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server

# 显式从 server.py 同目录加载 .env(stdio 启动时 cwd 不一定是项目目录)
import pathlib

dotenv.load_dotenv(pathlib.Path(__file__).parent / ".env")

import relay  # noqa: E402
from tools import agent_analysis, conversations, run_details, sync_skill  # noqa: E402

server = Server("ab-platform-local")

# ── 本地新工具清单 ────────────────────────────────────────────────────────────
LOCAL_TOOLS: list[types.Tool] = [
    types.Tool(
        name="start_agent_analysis",
        description=(
            "向实验平台网页 Agent 发起一次实验分析对话(异步)。必须指定 experiment_id"
            "(网页从页面带上下文,MCP 无页面,必须显式传)。发起后不会立刻有结果,"
            "返回 thread_id 和 stream_id;请随后用 get_run_details 凭 thread_id 看进度与最终报告。"
            "听视频等非预计算分析可能需 15-25 分钟。"
            "重要:想让 Agent 走某个个人 skill,message 里要明确点名 skill 并写清执行要求"
            "(如'用 XX skill,严格按其 SQL 模板/GROUPING SETS,下钻维度全走,不要漏'),"
            "否则 Agent 可能走内置默认逻辑、不加载该 skill。"
        ),
        inputSchema={
            "type": "object",
            "required": ["message", "experiment_id"],
            "properties": {
                "message": {"type": "string", "description": "要问 Agent 的分析诉求(自然语言)。点名 skill 时写清执行要求"},
                "experiment_id": {"type": "integer", "description": "实验ID(必填,正整数)"},
                "start_date": {"type": "string", "description": "统计开始日期 yyyyMMdd(可选)"},
                "end_date": {"type": "string", "description": "统计结束日期 yyyyMMdd(可选)"},
                "base_group_id": {"type": "string", "description": "对照组ID(可选,默认0)"},
                "exp_group_id_list": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "实验组ID列表(可选)",
                },
                "space": {"type": "string", "description": "空间标识(可选)"},
            },
        },
    ),
    types.Tool(
        name="get_run_details",
        description=(
            "取某次对话的完整执行详情,等价平台「Agent 对话调试器」。数据从 LangGraph "
            "checkpoint 读,运行中和完成后都能用(按 thread_id,不会像实时流那样完成后失效)。"
            "返回:①chat_url 这次对话的网页聊天页链接;②stats 执行统计(消息数/各类型/工具调用次数·"
            "成功失败/总耗时/各工具耗时/token/是否运行中 is_running 及当前步 running_step);"
            "③thinking_process 完整思考与执行过程;④final_report 最终报告正文。"
            "【呈现原则·重要】默认优先把 chat_url(网页链接)给用户——尤其调试/批量场景"
            "(用户一次发起多个对话时,把每个的 chat_url 列成清单给他,别把多份长报告全塞进回复)。"
            "用户【明确要内容/报告】时,才完整呈现 thinking_process(英文翻中文,不省略)+ final_report"
            "(含 ```ab-table 转 markdown 表格)。这样调试时省上下文,要看详情用户会去点链接或让你读。"
            "诊断:skill 跑挂/结果不对时传 diagnose=true 看 diagnostics(每个工具 SQL 入参/结果/报错),"
            "据此定位(没读skill?SQL写错?权限?数据空?哪步报错?)。status=running 时报当前进度。"
        ),
        inputSchema={
            "type": "object",
            "required": ["thread_id"],
            "properties": {
                "thread_id": {"type": "string", "description": "对话 thread_id(来自 start_agent_analysis 或 list_exp_conversations)"},
                "experiment_id": {"type": "integer", "description": "实验ID(可选)。用于拼 chat_url;mcp-local 类 thread 的实验ID debug 接口不带,建议传"},
                "diagnose": {"type": "boolean", "description": "true=额外返回每个工具的 SQL 入参/结果/报错,用于诊断跑挂(默认 false)"},
            },
        },
    ),
    types.Tool(
        name="sync_skill",
        description=(
            "把一份 SKILL.md 同步到实验平台个人 skill 存储(幂等:不存在则创建,存在则覆盖)。"
            "content 与 skill_md_path 二选一。注意:平台 skill 更新后必须【开新对话】才生效。"
        ),
        inputSchema={
            "type": "object",
            "required": ["skill_name"],
            "properties": {
                "skill_name": {"type": "string", "description": "skill 名称"},
                "content": {"type": "string", "description": "SKILL.md 文本内容(与 skill_md_path 二选一)"},
                "skill_md_path": {"type": "string", "description": "本地 SKILL.md 路径(优先,与 content 二选一)"},
                "description": {"type": "string", "description": "skill 描述(创建时用,可选)"},
            },
        },
    ),
    types.Tool(
        name="list_skills",
        description="列出当前用户在实验平台上的所有个人 skill,以及 user_skill_dir。",
        inputSchema={"type": "object", "properties": {}},
    ),
    types.Tool(
        name="list_exp_conversations",
        description=(
            "列出当前用户在实验平台问过的对话历史(标题/时间/消息数/thread_id)。"
            "传 experiment_id 则只看该实验下的对话。拿到 thread_id 后用 get_run_details 取完整执行详情。"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "experiment_id": {"type": "integer", "description": "实验ID(可选)。传了只看该实验下的对话,不传看全部"},
                "limit": {"type": "integer", "description": "返回条数,默认20"},
                "offset": {"type": "integer", "description": "翻页偏移,默认0"},
            },
        },
    ),
]
LOCAL_TOOL_NAMES = {t.name for t in LOCAL_TOOLS}


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    """远端 14 工具 + 本地 4 工具合并清单。"""
    remote = await relay.list_remote_tools()
    return list(remote) + LOCAL_TOOLS


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[types.ContentBlock]:
    """分发:本地工具本地跑,其余透传远端。"""
    if name in LOCAL_TOOL_NAMES:
        result = await _call_local(name, arguments or {})
    else:
        result = await relay.call_remote_tool(name, arguments or {})
    if not isinstance(result, str):
        result = json.dumps(result, ensure_ascii=False, indent=2)
    return [types.TextContent(type="text", text=result)]


async def _call_local(name: str, args: dict):
    if name == "start_agent_analysis":
        return await agent_analysis.start_agent_analysis(**args)
    if name == "get_run_details":
        return await run_details.get_run_details(**args)
    if name == "sync_skill":
        return await sync_skill.sync_skill(**args)
    if name == "list_skills":
        return await sync_skill.list_skills()
    if name == "list_exp_conversations":
        return await conversations.list_exp_conversations(**args)
    raise ValueError(f"未知本地工具: {name}")


async def main():
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
