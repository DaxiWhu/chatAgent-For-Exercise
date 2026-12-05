"""交付里的"数字结论"是不是算出来的 —— 只提醒，不阻断。

要治的形态
---------
模型把「JSON 拼对了、工具也调了，但用的工具不对」这件事，最典型的落点是**数字**：
正文里写「同比增长 23.5%」「合计 48 万元」这类结论，但这一轮**从没调用过** ``calculate``
—— 数字是模型"顺手写的"，读起来像算出来的，实际没人核算过。它不会报错，也不会被任何
现有判据看见（重复/震荡看的是动作形态，护栏看的是内容风险），属于最贵的一种隐形错误：
**用户拿去用了**。

为什么只提醒、不阻断
------------------
1. ``deliver`` 是"已知最好的正文"的唯一出口。硬拒一次，模型要么改措辞绕开（数字还在），
   要么干脆不交了 —— 后者让用户拿到的东西**更少**，而这不是本条的目的。
2. 判据是正则，必然有假阳性（"3 个要点"不是结论，"§2 讲了 40 页"也不是算术）。
   假阳性的代价必须小：一句提醒 + 一个指标，而不是把一次正常交付打回。
3. 提醒本身就是**可执行的下一步**：模型手上有 ``calculate``，复算一遍再交一次即可
   （``deliver`` 会把新正文覆盖上去）。

所以这里给出的是「这次交付里有 N 处数字结论，本轮没算过；要可信就用 ``calculate``
复算后重交」，而不是"交付被拒"。同时记 ``agent_delivery_unverified_numbers_total{kind}``
—— 这条指标回答的是"提醒到底在治什么、治住了没有"，不是"拦了几次"。

⚠️ 判据刻意**窄**（百分比 / 倍数 / 金额 / 合计这类"一看就是结论"的形态）：
"第 3 点""2020 年""3 个要点"都不该命中。宁可漏，不可吵 —— 吵起来模型会开始删数字，
而删掉数字的正文比算错数字的正文更难救。
"""

from __future__ import annotations

import logging
import re
from typing import Iterable

from .. import observability
from ..envutil import env_str

__all__ = ["VERIFY_MODES", "claims_in", "mode", "reminder", "report_claims"]

#: ``off``（默认，行为与改造前逐字节相同）/ ``nudge``（提醒模型复算）。
#: 没有 ``block`` 这一档：挡住交付的代价见模块 docstring 第 1 条。
VERIFY_MODES = ("off", "nudge")

_WARNED: set[str] = set()

#: (kind, 正则)。kind 进指标标签，便于"到底哪类结论在裸奔"这个问题有数据可答。
_CLAIMS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # 百分比：23.5% / 百分之三十
    ("percentage", re.compile(r"(?:^|[^0-9A-Za-z])\d+(?:\.\d+)?\s*[%％]")),
    ("percentage", re.compile(r"百分之[0-9一二三四五六七八九十百点]+")),
    # 倍数：3 倍 / 1.5 倍
    ("multiple", re.compile(r"\d+(?:\.\d+)?\s*倍")),
    # 金额：48 万元 / 3,200 元 / 12 美元（千分位先在这里吃掉）
    ("money", re.compile(r"\d[\d,]*(?:\.\d+)?\s*(?:万元|亿元|元|美元|万美元|亿|块钱)")),
    # 合计类：合计 48 / 总计 3,200 / 人均 1.2 万
    (
        "total",
        re.compile(r"(?:合计|总计|共计|总额|总金额|人均|平均)[^。\n]{0,12}?\d+(?:\.\d+)?\s*(?:万|亿)?"),
    ),
)

#: 提醒文案里最多列几处（列太多会把模型带进"逐条解释"的沟里）。
_MAX_SNIPPETS = 3


def mode() -> str:
    """``AGENT_DELIVERY_VERIFY_NUMBERS``：``off``（默认）/ ``nudge``。"""
    raw = (env_str("AGENT_DELIVERY_VERIFY_NUMBERS", "off") or "").strip().lower()
    if raw not in VERIFY_MODES:
        if raw not in _WARNED:
            _WARNED.add(raw)
            logging.warning(
                "AGENT_DELIVERY_VERIFY_NUMBERS 的取值 %r 不认识（只支持 %s），按 off 处理",
                raw,
                "/".join(VERIFY_MODES),
            )
        return "off"
    return raw


def claims_in(text: str) -> list[tuple[str, str]]:
    """正文里"看起来是算出来的"数字结论 —— ``[(kind, 命中片段)]``，按出现顺序去重。

    每个位置只报一次：同一处百分比既满足 ``percentage`` 也可能被 ``total`` 顺带扫到，
    重复报只会让提醒看起来更严重，而不提供新信息。
    """
    body = text or ""
    found: list[tuple[int, str, str]] = []
    seen: set[str] = set()
    for kind, pattern in _CLAIMS:
        for match in pattern.finditer(body):
            snippet = match.group(0).strip()
            if not snippet or snippet in seen:
                continue
            seen.add(snippet)
            found.append((match.start(), kind, snippet))
    found.sort(key=lambda item: item[0])
    return [(kind, snippet) for _pos, kind, snippet in found]


def reminder(claims: Iterable[tuple[str, str]]) -> str:
    """给模型的一句可执行提醒（不是给用户看的）。"""
    items = list(claims)
    shown = "、".join(f"「{snippet}」" for _kind, snippet in items[:_MAX_SNIPPETS])
    more = "" if len(items) <= _MAX_SNIPPETS else f"等 {len(items)} 处"
    return (
        f"这次已交付，但正文里 {len(items)} 处数字结论{more}看起来是算出来的，"
        f"而这一轮没有调用过 `calculate`：{shown}。\n"
        "数字要么是「算出来的」，要么明确写成估算/来源（例如「按去年口径估算」）。"
        "如果是前者，用 `calculate` 复算一遍，再把修正后的正文重新 `deliver` 一次"
        "（新的正文会覆盖这次已交付的那份）；如果确实不需要算，保持原样即可，"
        "不必为了这句话改动措辞。"
    )


def report_claims(claims: list[tuple[str, str]]) -> None:
    """按 kind 播指标（提醒发出去时才播：没发提醒就是没发生）。"""
    for kind, _snippet in claims:
        observability.counter("agent_delivery_unverified_numbers_total", kind=kind)