"""Carry explicitly selected sources and quarter for clear table follow-ups."""

from __future__ import annotations

import asyncio
import json
import os
import re

from . import delivery_check, taskswitch
from .session import _op_timeout


_QUARTER = re.compile(r"(?:第)?([一二三四1234])季度|\bQ([1-4])\b", re.I)
_FOLLOW_UP = re.compile(r"^(?:同一|还是|这(?:张|份)|那(?:张|份)|继续|接着|按|再按|改按|改用|换成|不是|更正|纠正)")
_TABLE_OPERATION = re.compile(r"统计|重新算|汇总|合计|总额|总数|平均|分组|按.*(?:拆|算)")
_OTHER_PERIOD = re.compile(r"本月|上月|下月|本周|上周|下周|今年|去年|最近|\d{4}年|(?:\d{1,2}|[一二三四五六七八九十]+)月(?!份)")


def _quarter(prompt: str) -> int | None:
    return delivery_check.quarter_from(prompt)


async def apply(session, context, prompt: str, *, switched: bool) -> bool:
    load = getattr(session, "load_chat_data", None)
    save = getattr(session, "save_table_scope", None)
    if load is None or save is None or not os.getenv("AGENT_WORKSPACE_DIR", "").strip():
        return False
    own_sources = delivery_check.requested_sources(prompt)
    text = prompt.strip()
    quarter = _quarter(text)
    mentioned = delivery_check.mentioned_sources(text)
    if text.startswith(("改用", "换成")) and mentioned:
        own_sources = mentioned
    bare_source = len(mentioned) == 1 and delivery_check.source_path(
        text.strip("`\"“” 。")
    ) in mentioned
    follow_up = bool((_FOLLOW_UP.match(text) and (_TABLE_OPERATION.search(text) or quarter))
                     or _QUARTER.fullmatch(text.rstrip("。")))
    explicit_switch = taskswitch.explicit_switch(text)
    if not own_sources and not follow_up and not switched and not explicit_switch and not bare_source:
        return False
    async with asyncio.timeout(_op_timeout()):
        raw = await load(context.tenant, context.owner_key, "active-table-scope")
        old = json.loads(raw) if raw else {}
        previous_sources = set(old.get("sources") or ())
        if own_sources:
            result = {"sources": sorted(own_sources), "quarter": quarter}
        elif bare_source and len(previous_sources) > 1 and mentioned <= previous_sources:
            result = {"sources": sorted(mentioned), "quarter": old.get("quarter")}
        elif follow_up and not explicit_switch and not mentioned and previous_sources:
            if len(previous_sources) != 1:
                context.table_scope_question = "上一项查询涉及多张表。你这次要使用哪张表？"
                return True
            keep_quarter = not _OTHER_PERIOD.search(text) and not _QUARTER.search(text)
            result = {"sources": sorted(previous_sources),
                      "quarter": old.get("quarter") if keep_quarter else quarter}
        elif switched or explicit_switch:
            result = {}
        else:
            return False
        if result != old and not await save(
            context.tenant, context.owner_key, raw, json.dumps(result, ensure_ascii=False),
        ):
            return False
    if not result:
        return False
    context.required_table_sources.update(result["sources"])
    context.required_table_quarter = result.get("quarter")
    context.table_scope_note = (
        "本轮查表条件（来自用户明确选择，用户本轮指令优先）："
        + json.dumps(result, ensure_ascii=False)
    )
    if quarter is None and _QUARTER.search(text) and ("不是" in text or follow_up):
        context.table_scope_question = "这次要统计第几季度？"
    return (follow_up or bare_source) and not explicit_switch and not own_sources
