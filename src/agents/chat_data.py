"""Store long user messages separately from model-visible conversation items."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re

from ..envutil import env_int

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_chat_data (
    thread_id text NOT NULL REFERENCES agent_sessions(session_id) ON DELETE CASCADE,
    tenant text NOT NULL,
    owner_key text NOT NULL,
    id text NOT NULL,
    body text NOT NULL,
    PRIMARY KEY (thread_id, tenant, owner_key, id)
)
"""

_FENCE = re.compile(r"(?m)^[ \t]*```(csv|tsv|json|text|txt)?[ \t]*\r?\n([\s\S]*?)^[ \t]*```[ \t]*(?:\r?\n|$)")
_ID = re.compile(r"[0-9a-f]{32}")
_RESULT = re.compile(r"^\[数据结果 ([0-9a-f]{24})\]\n")


def oversized(body: str) -> bool:
    limit = env_int("AGENT_CHAT_DATA_MIN_CHARS", 6000, lo=0)
    return bool(limit and len(body) >= max(1200, limit))


def payload(body: str) -> tuple[str, str]:
    block = max(_FENCE.finditer(body), key=lambda m: len(m[2]), default=None)
    if block is None:
        return body, ""
    lang = block[1] or ""
    return block[2], {"csv": "csv", "tsv": "csv", "json": "json"}.get(lang, "")


async def externalize(body: str, *, session, tenant: str, owner: str,
                      local: dict[str, str] | None = None) -> str:
    if not oversized(body):
        return body
    reference = hashlib.sha256(body.encode("utf-8")).hexdigest()[:32]
    save = getattr(session, "save_chat_data", None)
    stored = False
    if save is not None:
        from .session import _op_timeout

        async with asyncio.timeout(_op_timeout()):
            stored = await save(tenant, owner, reference, body)
    if not stored:
        if local is None:
            raise RuntimeError("会话数据存储不可用")
        local[reference] = body
    match = max(_FENCE.finditer(body), key=lambda m: len(m[2]), default=None)
    if match is not None:
        request = (body[:match.start()] + "\n" + body[match.end():]).strip()
    else:
        request = body[:400] + "\n…\n" + body[-250:]
    if len(request) > 1200:
        request = request[:700] + "\n…\n" + request[-400:]
    return (f"{request}\n\n[会话数据 {reference}，原文 {len(body)} 字符。"
            "用 query_chat_data 取得准确内容或服务端计算结果。]")


async def read(reference: str, context) -> str | None:
    if not _ID.fullmatch(reference):
        return None
    if reference in context.chat_data:
        return context.chat_data[reference]
    from .session import _op_timeout, session_for

    session = session_for(context.thread_id)
    load = getattr(session, "load_chat_data", None)
    if load is None:
        return None
    async with asyncio.timeout(_op_timeout()):
        body = await load(context.tenant, context.owner_key, reference)
    if body is not None:
        context.chat_data[reference] = body
    return body


async def save_step_history(session, context, exit_reason: str) -> str:
    save = getattr(session, "save_chat_data", None)
    steps = [step for step in context.steps.steps if step.settled]
    if save is None or not steps:
        return ""
    from .session import _op_timeout

    body = json.dumps({
        "kind": "step_history",
        "goal": context.goal[:1200],
        "exit_reason": exit_reason,
        "plan": context.plan.as_dict() if context.plan is not None else None,
        "steps": [{"number": step.seq, "action": step.tool, "result": step.detail,
                   "status": step.status, "reason": step.reason} for step in steps],
    }, ensure_ascii=False)
    reference = hashlib.sha256(body.encode()).hexdigest()[:32]
    async with asyncio.timeout(_op_timeout()):
        if not await save(context.tenant, context.owner_key, reference, body):
            return ""
        await session.add_items([{
            "role": "assistant",
            "content": f"[执行记录 {reference}] 按编号查看动作、结果和成败，可使用 query_chat_data。",
        }])
    return reference


def compact_tool_results(items, context) -> None:
    """Keep a bounded receipt in later calls after exposing a result once."""
    latest_user = max((i for i, item in enumerate(items)
                       if isinstance(item, dict) and item.get("role") == "user"), default=-1)
    for index, item in enumerate(items):
        if not isinstance(item, dict) or item.get("type") != "function_call_output":
            continue
        output = item.get("output")
        if not isinstance(output, str) or len(output) <= 700:
            continue
        marker = _RESULT.match(output)
        if marker is None:
            continue
        reference = marker[1]
        seen = reference in context.seen_data_payloads
        context.seen_data_payloads.add(reference)
        if seen or index < latest_user:
            lookup = (f"read_history(result_ref='{reference}')" if reference in context.data_payloads
                      else f"read_history(query='{reference}')")
            excerpt = output[:320]
            items[index] = {**item, "output": f"{excerpt}\n…（已保留结果引用；需要细节时用 {lookup}。）"}
