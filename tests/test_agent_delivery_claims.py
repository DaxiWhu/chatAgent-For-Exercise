"""交付里的数字结论：认得出、不误报、只提醒不阻断。

要护住的两件事
------------
1. **认得出**：正文写「同比增长 23.5%」而这一轮没调过 ``calculate`` ⇒ 模型收到一句
   可执行的提醒（去算，然后重交），且 ``context.delivered`` **仍然**是那份正文
   —— 提醒不能变成"用户什么都没收到"。
2. **不误报**：「第 3 点」「2020 年」「3 个要点」这类不是结论，不该触发。
   吵起来的模型会开始删数字，而删掉数字比算错数字更难救。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from pathlib import Path

import pytest

from src import observability
from src.agents import claims, tools

#: 为什么不用 ``tmp_path``：本机 DSH 沙箱下 pytest 建的临时目录是 ``0o700``，连创建者
#: 自己都列不动（``WinError 5``）。统一在仓库内的 ``tests/_scratch/`` 下建目录。
SCRATCH = Path(__file__).resolve().parent / "_scratch"


class _Sink:
    def __init__(self) -> None:
        self.counters: list[tuple[str, dict]] = []

    def counter(self, name: str, amount: int = 1, **labels) -> None:
        self.counters.append((name, dict(labels, amount=amount)))

    def histogram(self, name: str, value: float, **labels) -> None:
        pass

    def gauge(self, name: str, value: float, **labels) -> None:
        pass


@pytest.fixture()
def sink():
    recorder = _Sink()
    observability.set_sink(recorder)
    try:
        yield recorder
    finally:
        observability.reset_sink()


@pytest.fixture()
def scratch():
    path = SCRATCH / f"dc-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True, exist_ok=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture()
def state(scratch):
    from tests._agents_testkit import make_ctx

    return make_ctx(scratch)


@pytest.fixture()
def clean(monkeypatch):
    monkeypatch.delenv("AGENT_DELIVERY_VERIFY_NUMBERS", raising=False)
    monkeypatch.delenv("AGENT_TOOL_STEPS", raising=False)
    return monkeypatch


def _deliver(ctx, content: str, **kwargs) -> str:
    from agents.tool_context import ToolContext
    from agents.usage import Usage

    payload = json.dumps(dict(content=content, **kwargs), ensure_ascii=False)
    tool_ctx = ToolContext(
        context=ctx,
        usage=Usage(),
        tool_name="deliver",
        tool_call_id="c1",
        tool_arguments=payload,
    )
    return asyncio.run(tools.deliver.on_invoke_tool(tool_ctx, payload))


def _note_tool(ctx, name: str, status: str = "ok") -> None:
    """往步骤清单里补一条"这个工具被调用过"。"""
    from src.agents.steps import ToolStep

    ctx.steps.steps.append(ToolStep(seq=len(ctx.steps.steps) + 1, tool=name, status=status))


# --------------------------------------------------------------------------- #
# 认得出
# --------------------------------------------------------------------------- #
def test_a_percentage_conclusion_is_recognised():
    kinds = [kind for kind, _s in claims.claims_in("同比增长 23.5%，环比 4% 。")]
    assert kinds.count("percentage") == 2


def test_a_multiple_and_a_money_conclusion_are_recognised():
    found = claims.claims_in("今年的预算是去年的 3 倍，合计 48 万元。")
    kinds = {kind for kind, _s in found}
    assert "multiple" in kinds
    assert "money" in kinds or "total" in kinds


def test_the_same_number_is_reported_once():
    """同一处只报一次：重复报只会让提醒看起来更严重，不提供新信息。"""
    found = claims.claims_in("涨了 23.5%，另外 23.5% 是渠道成本。")
    assert len([1 for _k, s in found if s == "23.5%"]) == 1


def test_ordinary_numbers_are_not_conclusions():
    """「第 3 点」「2020 年」「3 个要点」不是算出来的东西。"""
    assert claims.claims_in("第 3 点；2020 年的情况；这次给 3 个要点；共 5 条建议。") == []


def test_the_reminder_points_at_calculate_and_says_it_is_already_delivered():
    text = claims.reminder([("percentage", "23.5%")])
    assert "calculate" in text
    assert "23.5%" in text
    # 不能让模型误以为"什么都没交出去"
    assert "已交付" in text


# --------------------------------------------------------------------------- #
# 只提醒、不阻断
# --------------------------------------------------------------------------- #
def test_off_by_default_and_the_delivery_is_unchanged(sink, clean, state):
    assert claims.mode() == "off"
    assert _deliver(state, "同比增长 23.5%") == "已交付。"
    assert state.delivered["delivery"] == "同比增长 23.5%"
    assert [n for n, _c in sink.counters if n.startswith("agent_delivery_unverified")] == []


def test_a_nudge_still_leaves_the_text_delivered(sink, clean, state):
    """最关键的一条：提醒不能顶掉交付物 —— 用户必须还能拿到这份正文。"""
    clean.setenv("AGENT_DELIVERY_VERIFY_NUMBERS", "nudge")
    message = _deliver(state, "同比增长 23.5%")

    assert state.delivered["delivery"] == "同比增长 23.5%"
    assert "calculate" in message, "模型需要知道下一步该做什么"
    assert any(n == "agent_delivery_nudge_total" for n, _c in sink.counters)
    assert ("agent_delivery_unverified_numbers_total", {"kind": "percentage", "amount": 1}) in sink.counters


def test_no_nudge_when_the_numbers_were_actually_computed(sink, clean, state):
    clean.setenv("AGENT_DELIVERY_VERIFY_NUMBERS", "nudge")
    _note_tool(state, "calculate")
    assert _deliver(state, "同比增长 23.5%") == "已交付。"
    assert [n for n, _c in sink.counters if n == "agent_delivery_nudge_total"] == []


def test_a_failed_calculation_does_not_count_as_verified(sink, clean, state):
    """算过但算崩了 ⇒ 正文里的数字仍然没人核算过，该提醒还是要提醒。"""
    clean.setenv("AGENT_DELIVERY_VERIFY_NUMBERS", "nudge")
    _note_tool(state, "calculate", status="failed")
    assert "calculate" in _deliver(state, "合计 48 万元")


def test_no_nudge_when_prose_has_no_conclusions(sink, clean, state):
    clean.setenv("AGENT_DELIVERY_VERIFY_NUMBERS", "nudge")
    assert _deliver(state, "第 3 点讲的是排版，2020 年的旧例子可以去掉了。") == "已交付。"


def test_steps_being_off_means_we_cannot_tell_and_say_nothing(sink, clean, state):
    """``AGENT_TOOL_STEPS=0`` 时清单为空是"没记录"，不是"没调用" —— 据此指控是错的。"""
    clean.setenv("AGENT_DELIVERY_VERIFY_NUMBERS", "nudge")
    clean.setenv("AGENT_TOOL_STEPS", "0")
    assert _deliver(state, "同比增长 23.5%") == "已交付。"
    assert [n for n, _c in sink.counters if n == "agent_delivery_nudge_total"] == []


def test_an_unknown_mode_is_off_and_warns_once(clean, caplog):
    clean.setenv("AGENT_DELIVERY_VERIFY_NUMBERS", "block")
    assert claims.mode() == "off"
    assert claims.mode() == "off"
    hits = [r for r in caplog.records if "AGENT_DELIVERY_VERIFY_NUMBERS" in r.getMessage()]
    assert len(hits) == 1