"""换 skill 工具:把本地 SKILL.md 同步到平台个人 skill 存储。

端点(后端 Agent 服务,/ab/agent/skills/*,X-Username 认证,已实测):
  POST /create        一步建目录 + SKILL.md(skill 不存在时用)
  POST /file/update   覆盖已有 skill 的文件(skill 已存在时用;对不存在的 skill 返回 808)
  GET  /list          列出当前用户的 skill + user_skill_dir
  POST /detail        取某 skill 的 content/元信息
  POST /dir/delete    删除整个 skill 目录

设计:sync_skill 做"幂等同步"——先 list 判断 skill 是否存在,
存在走 file/update,不存在走 create,调用方不用关心。
"""

from __future__ import annotations

import os
from pathlib import Path

import agent_http

# 平台 skill 更新后必须开新对话才生效(知识文件已记)。
_NEW_CHAT_HINT = "skill 已同步到平台。注意:平台 skill 更新后必须【开新对话】才生效(在对话页点「新对话」),老会话不会加载新版。"


async def _existing_skill_names() -> set[str]:
    resp = await agent_http.get_json("/ab/agent/skills/list")
    if resp.get("code") != 0:
        raise RuntimeError(f"list skills 失败: {resp.get('message')}")
    skills = resp.get("data", {}).get("skills", [])
    return {s.get("skill_name") for s in skills}


async def list_skills() -> dict:
    """列出当前用户在平台上的所有 skill。"""
    resp = await agent_http.get_json("/ab/agent/skills/list")
    if resp.get("code") != 0:
        raise RuntimeError(f"list skills 失败: {resp.get('message')}")
    data = resp.get("data", {})
    return {
        "skills": data.get("skills", []),
        "total": data.get("total", 0),
        "user_skill_dir": data.get("user_skill_dir"),
    }


async def sync_skill(
    skill_name: str,
    content: str | None = None,
    skill_md_path: str | None = None,
    description: str = "",
) -> dict:
    """把一份 SKILL.md 同步到平台(幂等:不存在则创建,存在则覆盖)。

    content 与 skill_md_path 二选一:
      - skill_md_path: 读本地文件内容(优先)
      - content:       直接给文本
    """
    if skill_md_path:
        p = Path(skill_md_path).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"SKILL.md 不存在: {p}")
        content = p.read_text(encoding="utf-8")
    if content is None:
        raise ValueError("必须提供 content 或 skill_md_path 之一")

    existing = await _existing_skill_names()
    if skill_name in existing:
        resp = await agent_http.post_json(
            "/ab/agent/skills/file/update",
            {"skill_name": skill_name, "filename": "SKILL.md", "content": content},
        )
        action = "updated"
    else:
        resp = await agent_http.post_json(
            "/ab/agent/skills/create",
            {"skill_name": skill_name, "description": description, "content": content},
        )
        action = "created"

    if resp.get("code") != 0:
        raise RuntimeError(f"sync skill 失败({action}): {resp.get('message')}")

    return {
        "action": action,
        "skill_name": skill_name,
        "bytes": len(content.encode("utf-8")),
        "data": resp.get("data", {}),
        "hint": _NEW_CHAT_HINT,
    }


async def get_skill(skill_name: str) -> dict:
    """取平台上某 skill 的内容与元信息。"""
    resp = await agent_http.post_json(
        "/ab/agent/skills/detail", {"skill_name": skill_name}
    )
    if resp.get("code") != 0:
        raise RuntimeError(f"get skill 失败: {resp.get('message')}")
    return resp.get("data", {})
