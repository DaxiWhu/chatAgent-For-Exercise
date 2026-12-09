"""多轮任务切换：用户换了需求，别让模型继续按上一个目标干。

问题在哪
--------
``context.goal`` 是**单次运行**的：每一轮开始时由 ``runner._goal_of`` 定格成这一轮
的用户原话。跨轮没有"上一个目标"这个概念 —— 模型看到的是会话历史，而它没有任何
提示告诉自己"上面那件事已经作废了"。于是出现一种**没有报错、也很难从指标里看出来**
的失败：用户中途换了需求（"先别弄那个了，改成……"），模型仍然按旧目标收尾，甚至还
去补完旧计划里剩下的步骤，因为它把"把上一件事做完"当成了义务。

为什么放在会话层、为什么只看"上一句用户原话"
--------------------------------------------
目标的权威表述就是用户这句话（人工打回轮是意见，见 ``runner._goal_of``）。历史里
更早的用户消息已经被后续追问覆盖过多次，拿它们比只会放大噪声。所以判据只有一对：
**这一轮的原话 ↔ 上一轮的最后一句话**。

为什么是启发式而不是再调一次模型
--------------------------------
* 这件事每轮都要做，调用一次模型就是每轮多一次往返与一份 token；
* 误判的代价不对称：**漏判**只是维持现状（模型照旧干，和今天一样）；**误判**（把
  追问当成新任务）会插一句提示 —— 所以提示必须写成"如果你判断其实还是同一件事，
  忽略本提示"，让误判退化成一句可忽略的话，而不是一次强制的目标重写。
  这也是本模块**从不**清空计划、从不动 ``context.goal`` 的原因：只提醒，不改写。

阈值与拦截
----------
``looks_new`` 三道闸：原话要**够长**（一句话的追问不算换任务）、不能以"接着/把/
改成/刚才…"这类**续做词**开头、与上一句的 CJK 二元组 / ASCII 词 Jaccard 相似度
**低于**阈值（默认 0.18，可用 ``AGENT_TASK_SWITCH_SIMILARITY`` 调）。三道都满足才
算"疑似换任务"，播 ``agent_task_switch_total{kind="suspected"}``。

关掉：``AGENT_TASK_SWITCH=off``。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Iterable

from .. import observability
from ..envutil import env_float, env_str

__all__ = ["looks_new", "note", "note_for", "previous_goal", "similarity", "tokens"]


_CJK = re.compile(r"[\u4e00-\u9fff]+")
_ASCII = re.compile(r"[a-z0-9]+")

#: 原话至少这么长（字符）才可能是"另一件事"。短句一律按续做处理。
_MIN_CHARS = 8

#: Jaccard 相似度低于它才算"换了话题"。
_SIMILARITY = 0.18
HINT_PREFIX = "任务切换提示："
_EXPLICIT_SWITCH = re.compile(r"^(?:另外[，,、\s]|换个话题|换一个话题|另一个问题|新任务|讲讲)")
_CORRECTION = re.compile(r"^(?:不是|不是说|我说错了|纠正|更正|上面的不对)")


def explicit_switch(prompt: str) -> bool:
    return bool(_EXPLICIT_SWITCH.match((prompt or "").strip()))


def is_correction(prompt: str) -> bool:
    return bool(_CORRECTION.match((prompt or "").strip()))


def is_hint(item: Any) -> bool:
    return (isinstance(item, dict) and item.get("role") == "system"
            and isinstance(item.get("content"), str) and item["content"].startswith(HINT_PREFIX))

#: 以这些词开头的，一律按"接着上一件事做"处理。
_CONTINUATION = (
    "继续",
    "接着",
    "然后",
    "再",
    "还是",
    "刚才",
    "上面",
    "这个",
    "那个",
    "第",
    "把",
    "改成",
    "改为",
    "加",
    "删",
    "顺便",
    "同样",
    "也",
    "另外",
)


def mode() -> str:
    """``off`` / ``note``。默认 ``note``（只提醒，不改写任何状态）。"""
    raw = (env_str("AGENT_TASK_SWITCH", "note") or "note").strip().lower()
    if raw in ("off", "0", "false", "no"):
        return "off"
    if raw != "note":
        # 写了不认识的值：按 note 处理并只警告一次 —— 这个开关的"开"是安全的那一侧。
        _warn_once(f"AGENT_TASK_SWITCH={raw!r} 不认识，按 note 处理（可选 off / note）")
        return "note"
    return "note"


def similarity_floor() -> float:
    return env_float("AGENT_TASK_SWITCH_SIMILARITY", _SIMILARITY, lo=0.0, hi=1.0)


def tokens(text: str) -> set[str]:
    """CJK 二元组 + 小写 ASCII 词。与 ``toolselect.tokens`` 同口径，但这里要的是集合。"""
    body = (text or "").lower()
    out: set[str] = set()
    for run in _CJK.findall(body):
        if len(run) == 1:
            out.add(run)
        else:
            out.update(run[i : i + 2] for i in range(len(run) - 1))
    out.update(w for w in _ASCII.findall(body) if len(w) > 1)
    return out


def similarity(a: str, b: str) -> float:
    left, right = tokens(a), tokens(b)
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def looks_new(prompt: str, previous: str) -> bool:
    """这一轮原话是否**看起来**是另一件事（纯函数，不管开关）。"""
    now = (prompt or "").strip()
    before = (previous or "").strip()
    if before and explicit_switch(now):
        return True
    if is_correction(now):
        return False
    if len(now) < _MIN_CHARS or not before:
        return False
    if now.startswith(_CONTINUATION):
        return False
    return similarity(now, before) < similarity_floor()


def previous_goal(items: Iterable[Any]) -> str:
    """会话历史里**最后一条**用户原话（跳过系统消息、跳过本模块自己插的提示）。"""
    from .supplements import PREFIX

    found = ""
    for item in items or ():
        if not isinstance(item, dict):
            continue
        if item.get("role") != "user":
            continue
        content = item.get("content")
        if not isinstance(content, str):
            continue
        text = content.strip()
        if not text or text.startswith((HINT_PREFIX, PREFIX, "人工审核意见：")):
            continue
        found = text
    return found


def note(previous: str) -> str:
    """插进本轮输入的那句话（system）。措辞刻意允许模型否掉它自己。"""
    head = (previous or "").strip()
    if len(head) > 120:
        head = head[:120] + "…"
    return (
        "任务切换提示：这句话看起来是**另一件事**，不是上一轮任务的延续。"
        f"上一轮的目标是「{head}」。"
        "如果你判断其实还是同一件事的一部分，**忽略本提示**，照旧继续；"
        "如果确实是新任务，请把上一轮的目标与计划当作**已作废**：不要沿用旧计划的步骤号，"
        "也不要为了让旧计划收尾而继续做已经不相关的事。新任务如果是长任务，"
        "用 `update_plan` 重新开一份计划。"
    )


async def note_for(session_id: str, prompt: str, *, items: list[Any] | None = None) -> str:
    """该给这一轮插什么提示；空串 = 什么都不插。

    ``items`` 只为测试注入历史；生产一律读会话（``session.load_items``）。
    """
    if mode() == "off":
        observability.counter("agent_task_switch_skipped_total", reason="disabled")
        return ""
    text = (prompt or "").strip()
    # 便宜的先判：短句与续做词开头的句子根本不可能"换了任务"，而且它们是最常见的一类。
    # 放在读历史之前，省掉每轮一次 ``session.get_items()``（那是一整份历史的读，
    # 长会话上不便宜）。判据本身与 ``looks_new`` 同一份常量，不会两处漂移。
    if not explicit_switch(text) and (len(text) < _MIN_CHARS or text.startswith(_CONTINUATION) or is_correction(text)):
        observability.counter("agent_task_switch_skipped_total", reason="follow_up")
        return ""
    history = items
    if history is None:
        if not (session_id or "").strip():
            observability.counter("agent_task_switch_skipped_total", reason="no_session")
            return ""
        from . import session as session_store

        history = await session_store.load_items(session_id, context_only=True)
    before = previous_goal(history or [])
    if not before:
        observability.counter("agent_task_switch_skipped_total", reason="no_history")
        return ""
    if not looks_new(prompt, before):
        return ""
    observability.counter("agent_task_switch_total", kind="suspected")
    return note(before)


_warned: set[str] = set()


def _warn_once(text: str) -> None:
    if text in _warned:
        return
    _warned.add(text)
    logging.warning("%s", text)
