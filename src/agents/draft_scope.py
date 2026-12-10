"""Remember the latest delivered text draft and verify its version on follow-up."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time

from . import delivery_check, taskswitch
from .session import _op_timeout
from .table_scope import source_version
from .workspace import Workspace

_REFERENCE = "active-draft-scope"
_FOLLOW_UP = re.compile(r"^(?:继续|接着|在)(?:改|修改|润色|补充|刚才|上一版)|^(?:刚才那版|上一版)")


async def prepare(session, context, prompt: str) -> str:
    load = getattr(session, "load_chat_data", None)
    save = getattr(session, "save_task_scope", None)
    switching = taskswitch.explicit_switch(prompt)
    if not load or not save or (not switching and not _FOLLOW_UP.search(prompt.strip())):
        return ""
    async with asyncio.timeout(_op_timeout()):
        raw = await load(context.tenant, context.owner_key, _REFERENCE)
        if switching and raw:
            await save(context.tenant, context.owner_key, _REFERENCE, raw, "{}")
    if switching or not raw:
        return ""
    state = json.loads(raw)
    if not state:
        return ""
    try:
        live = await asyncio.to_thread(source_version, Workspace(context.asset_dir).path(state["name"]))
    except OSError:
        live = []
    if live != state["version"] or time.time() - state["at"] > 24 * 3600:
        return "上次交付的稿件已变化或超过一天。这次应以哪个版本为准？"
    context.turn_context_notes.append(
        f"在同一任务中继续改稿时，上一份已确认稿件是 {state['name']}。"
        "需要改内容时先读取这一版；只有用户明确指定目标版本或覆盖时才写入。"
    )
    return ""


async def remember(session, context) -> None:
    load = getattr(session, "load_chat_data", None)
    save = getattr(session, "save_task_scope", None)
    targets = delivery_check.requested_text_assets(context.goal)
    if not load or not save or len(targets) != 1:
        return
    artifact = next((path for path in context.written_text_assets
                     if os.path.normcase(path.name) in targets), None)
    if artifact is None:
        return
    version = await asyncio.to_thread(source_version, artifact)
    state = {"name": artifact.name, "version": version, "at": time.time(), "source": context.goal[:256]}
    async with asyncio.timeout(_op_timeout()):
        previous = await load(context.tenant, context.owner_key, _REFERENCE)
        await save(context.tenant, context.owner_key, _REFERENCE, previous,
                   json.dumps(state, ensure_ascii=False))
