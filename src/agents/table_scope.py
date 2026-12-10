"""Carry explicitly selected sources and quarter for clear table follow-ups."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time

from . import delivery_check, taskswitch
from .session import _op_timeout
from .workspace import Workspace


_QUARTER = re.compile(r"(?:第)?([一二三四1234])季度|\bQ([1-4])\b", re.I)
_FOLLOW_UP = re.compile(r"^(?:同一|还是|这(?:张|份)|那(?:张|份)|继续|接着|按|再按|改按|改用|换成|不是|更正|纠正)")
_TABLE_OPERATION = re.compile(r"统计|重新算|汇总|合计|总额|总数|平均|分组|按.*(?:拆|算)")
_OTHER_PERIOD = re.compile(r"本月|上月|下月|本周|上周|下周|今年|去年|最近|\d{4}年|(?:\d{1,2}|[一二三四五六七八九十]+)月(?!份)")
_GROUP = re.compile(r"按\s*([\w]{1,24}?)(?:分组|拆分|拆开|分别统计|拆|汇总)")
_UNGROUP = re.compile(r"不(?:用|要|再)分组|取消分组|只看总(?:数|额|计)")
_SCOPE_MAX_AGE = 24 * 3600
_REFORMAT = re.compile(
    r"(?:请)?(?:把|将)?(?:上次|上一轮|刚才)(?:的)?(?:结果|合计|汇总)?(?:改成|换成|整理成|用)?"
    r"(?:Markdown\s*)?表格(?:展示|呈现|列出)?[。！!]?",
    re.I,
)


def grouping(text: str) -> str | None:
    if _UNGROUP.search(text):
        return ""
    match = _GROUP.search(text)
    return match[1] if match and _quarter(match[1]) is None else None


def source_version(path) -> list[int]:
    stat = path.stat()
    return [stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size]


async def reformat(session, context, prompt: str) -> str:
    load = getattr(session, "load_chat_data", None)
    root = os.getenv("AGENT_WORKSPACE_DIR", "").strip()
    if not load or not root or not _REFORMAT.fullmatch(prompt.strip()):
        return ""
    async with asyncio.timeout(_op_timeout()):
        raw = await load(context.tenant, context.owner_key, "active-table-scope")
    scope = json.loads(raw) if raw else {}
    result = scope.get("result") or {}
    if not result or len(scope.get("sources", ())) != 1:
        return ""
    source = scope["sources"][0]
    try:
        live = await asyncio.to_thread(source_version, Workspace(root).path(source))
    except OSError:
        live = []
    if (result["version"] != live or result["quarter"] != scope.get("quarter")
            or scope.get("grouping") or time.time() - scope.get("confirmed_at", 0) > _SCOPE_MAX_AGE):
        return "上次统计的源表或口径需要重新核对。请确认这次是否按当前表格重新统计。"
    return f"| 指标 | 结果 |\n| --- | ---: |\n| 合计 | {result['total']} |"


async def remember_result(session, context) -> None:
    load = getattr(session, "load_chat_data", None)
    save = getattr(session, "save_table_scope", None)
    if (not load or not save or len(context.scoped_totals) != 1 or context.required_table_group
            or len(context.required_table_sources) != 1):
        return
    source = next(iter(context.required_table_sources))
    version = context.table_source_versions.get(source)
    if not version:
        return
    async with asyncio.timeout(_op_timeout()):
        raw = await load(context.tenant, context.owner_key, "active-table-scope")
        scope = json.loads(raw) if raw else {}
        if (scope.get("sources") != [source] or scope.get("quarter") != context.required_table_quarter
                or scope.get("grouping")):
            return
        scope["result"] = {"version": version, "quarter": context.required_table_quarter,
                           "total": next(iter(context.scoped_totals))}
        await save(context.tenant, context.owner_key, raw, json.dumps(scope, ensure_ascii=False))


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
    group = grouping(text)
    mentioned = delivery_check.mentioned_sources(text)
    if text.startswith(("改用", "换成")) and mentioned:
        own_sources = mentioned
    bare_source = len(mentioned) == 1 and delivery_check.source_path(
        text.strip("`\"“” 。")
    ) in mentioned
    follow_up = bool((_FOLLOW_UP.match(text) and (_TABLE_OPERATION.search(text) or quarter))
                     or group is not None
                     or _QUARTER.fullmatch(text.rstrip("。")))
    explicit_switch = taskswitch.explicit_switch(text)
    if not own_sources and not follow_up and not switched and not explicit_switch and not bare_source:
        return False
    async with asyncio.timeout(_op_timeout()):
        raw = await load(context.tenant, context.owner_key, "active-table-scope")
        old = json.loads(raw) if raw else {}
        previous_sources = set(old.get("sources") or ())
        at = old.get("confirmed_at")
        if own_sources:
            same = own_sources == previous_sources and not explicit_switch
            retain_period = same and not _OTHER_PERIOD.search(text) and not _QUARTER.search(text)
            result = {"sources": sorted(own_sources), "quarter": old.get("quarter") if retain_period else quarter,
                      "grouping": old.get("grouping", "") if same and group is None else group or ""}
        elif bare_source and len(previous_sources) > 1 and mentioned <= previous_sources:
            result = {"sources": sorted(mentioned), "quarter": old.get("quarter"),
                      "grouping": old.get("grouping", "")}
        elif follow_up and not explicit_switch and not mentioned and previous_sources:
            if isinstance(at, (int, float)) and time.time() - at > _SCOPE_MAX_AGE:
                context.table_scope_question = "上次的查表条件已超过一天，请确认这次的源表和统计范围。"
                return True
            if len(previous_sources) != 1:
                context.table_scope_question = "上一项查询涉及多张表。你这次要使用哪张表？"
                return True
            keep_quarter = not _OTHER_PERIOD.search(text) and not _QUARTER.search(text)
            result = {"sources": sorted(previous_sources),
                      "quarter": old.get("quarter") if keep_quarter else quarter,
                      "grouping": old.get("grouping", "") if group is None else group}
        elif switched or explicit_switch:
            result = {}
        else:
            return False
        if result:
            evidence = dict(old.get("evidence", {}))
            unchanged = all(old.get(field) == value for field, value in result.items())
            for field, value in result.items():
                if old.get(field) != value or field not in evidence:
                    evidence[field] = text[:256]
            result.update(evidence=evidence, confirmed_at=time.time())
            if unchanged and old.get("result"):
                result["result"] = old["result"]
        if result != old and not await save(
            context.tenant, context.owner_key, raw, json.dumps(result, ensure_ascii=False),
        ):
            return False
    if not result:
        return False
    context.required_table_sources.update(result["sources"])
    context.required_table_quarter = result.get("quarter")
    context.required_table_group = result.get("grouping", "")
    context.table_scope_note = (
        "本轮查表条件（来自用户明确选择，用户本轮指令优先）："
        + json.dumps({key: result[key] for key in ("sources", "quarter", "grouping")}, ensure_ascii=False)
    )
    if quarter is None and _QUARTER.search(text) and ("不是" in text or follow_up):
        context.table_scope_question = "这次要统计第几季度？"
    return (follow_up or bare_source) and not explicit_switch and not own_sources
