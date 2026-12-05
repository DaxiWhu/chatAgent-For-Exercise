"""检索式动态加载：打分、保守底线、以及"不要改到共享单例"。

为什么值得单独测
--------------
这是**唯一一处会让工具清单随输入变化**的代码，而它的两种失效方式都很安静：

* 判据判错 ⇒ 模型"这次没有这个能力"，表现是答得很像但做不到（不是报错）；
* 裁到**共享单例**上 ⇒ 这一轮的裁剪泄漏到下一轮，且进程重启前再也回不去。

所以这里既钉打分与保守底线，也钉 ``narrow`` 的返回语义（``off`` = 同一个对象；
``keyword`` = 副本，原对象不动）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src import observability
from src.agents import toolselect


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
def clean(monkeypatch):
    for key in ("AGENT_TOOL_SELECT", "AGENT_TOOL_SELECT_MAX", "AGENT_TOOL_SELECT_KEEP"):
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def _tool(name: str, description: str) -> SimpleNamespace:
    return SimpleNamespace(name=name, description=description)


KEEP = frozenset({"deliver", "calculate"})


def _results(sink) -> list[str]:
    """只取 ``agent_tool_select_total`` 的 result 档（同一次调用还会播"裁掉几个"）。"""
    return [c["result"] for name, c in sink.counters if name == "agent_tool_select_total"]

TOOLS = [
    _tool("research", "查资料、找依据；需要事实时用它。"),
    _tool("build_slide_deck", "把材料整理成结构化 PPT 大纲（标题 / 要点 / 备注）。"),
    _tool("make_illustration", "生成一张插图并返回资产路径。"),
    _tool("deliver", "把正文交出去。"),
    _tool("calculate", "算一道算术题。"),
]


# --------------------------------------------------------------------------- #
# 打分
# --------------------------------------------------------------------------- #
def test_tokens_keep_ascii_words_and_chinese_bigrams():
    got = toolselect.tokens("写一篇关于 PPT 的小说")
    assert "ppt" in got
    assert {"写一", "一篇", "小说"} <= got
    # 单字查询也必须能得分，否则标题式输入永远选不出任何东西
    assert toolselect.tokens("图") == {"图"}


def test_a_name_hit_weighs_more_than_a_description_hit():
    """名字是"这个工具干什么"的最强信号；描述里同一个词只算弱证据。"""
    slides = _tool("build_slide_deck", "整理材料。")
    other = _tool("research", "做一份 slide 版的摘要。")
    assert toolselect.score("slide", slides) > toolselect.score("slide", other)


def test_an_unrelated_goal_scores_zero_everywhere():
    assert [toolselect.score("随便聊聊天气", t) for t in TOOLS] == [0] * len(TOOLS)


# --------------------------------------------------------------------------- #
# 选谁
# --------------------------------------------------------------------------- #
def test_optional_tools_within_the_limit_are_all_exposed(sink, clean):
    chosen = toolselect.select("做 PPT", TOOLS, keep=KEEP, limit=3)
    assert [t.name for t in chosen] == [t.name for t in TOOLS]
    assert _results(sink) == ["all"]


def test_only_the_best_optional_tools_survive_and_the_keep_list_is_untouched(sink, clean):
    chosen = toolselect.select("把材料做成一份 PPT 大纲", TOOLS, keep=KEEP, limit=1)
    names = [t.name for t in chosen]
    assert "build_slide_deck" in names
    # keep 里的两个永远在，即使目标里一个字都没提到
    assert {"deliver", "calculate"} <= set(names)
    assert len(names) == 3
    assert _results(sink) == ["narrowed"]


def test_the_original_order_is_preserved():
    """顺序变了会让 schema 的顺序每轮抖动 —— 一次缓存命中都保不住。"""
    chosen = toolselect.select("PPT 大纲", TOOLS, keep=KEEP, limit=1)
    order = [t.name for t in TOOLS]
    assert [t.name for t in chosen] == [n for n in order if n in {t.name for t in chosen}]


def test_no_hit_at_all_falls_back_to_everything(sink, clean):
    """保守底线：目标里没有任何线索时，宁可多花 token 也不能让能力面变成空集。"""
    chosen = toolselect.select("随便聊聊天气", TOOLS, keep=KEEP, limit=1)
    assert [t.name for t in chosen] == [t.name for t in TOOLS]
    assert _results(sink) == ["fallback"]
    assert any(name == "agent_tool_select_fallback_total" for name, _c in sink.counters)


def test_selection_is_reproducible():
    first = [t.name for t in toolselect.select("生成一张插图", TOOLS, keep=KEEP, limit=1)]
    for _ in range(5):
        assert [t.name for t in toolselect.select("生成一张插图", TOOLS, keep=KEEP, limit=1)] == first


# --------------------------------------------------------------------------- #
# 配置口径
# --------------------------------------------------------------------------- #
def test_the_switch_is_off_by_default(clean):
    assert toolselect.mode() == "off"


def test_an_unknown_value_is_off_and_warns_only_once(clean, caplog):
    clean.setenv("AGENT_TOOL_SELECT", "smart")
    assert toolselect.mode() == "off"
    assert toolselect.mode() == "off"
    hits = [r for r in caplog.records if "AGENT_TOOL_SELECT" in r.getMessage()]
    assert len(hits) == 1, "同一条配置错误不该每次调用都刷一遍日志"


def test_the_limit_has_a_floor_of_one(clean):
    """配 0 是"写错了"，不是"全裁掉"：全裁会让模型连 deliver 之外的什么都用不了。"""
    clean.setenv("AGENT_TOOL_SELECT_MAX", "0")
    assert toolselect.limit() == 1


def test_the_keep_list_can_be_overridden(clean):
    clean.setenv("AGENT_TOOL_SELECT_KEEP", "deliver, research")
    assert toolselect.keep() == frozenset({"deliver", "research"})
    clean.setenv("AGENT_TOOL_SELECT_KEEP", "")
    assert "calculate" in toolselect.keep()


# --------------------------------------------------------------------------- #
# narrow 的返回语义：不许改到共享单例
# --------------------------------------------------------------------------- #
def test_narrow_returns_the_same_object_when_off(clean):
    agent = SimpleNamespace(tools=list(TOOLS))
    assert toolselect.narrow(agent, "做 PPT") is agent


def test_narrow_returns_a_copy_and_leaves_the_original_alone(clean):
    clean.setenv("AGENT_TOOL_SELECT", "keyword")
    clean.setenv("AGENT_TOOL_SELECT_MAX", "1")
    agent = SimpleNamespace(tools=list(TOOLS), instructions="别的事别做")
    narrowed = toolselect.narrow(agent, "把材料做成一份 PPT 大纲")
    assert narrowed is not agent
    assert len(narrowed.tools) < len(agent.tools), "这个目标本该裁掉一些可选工具"
    assert [t.name for t in agent.tools] == [t.name for t in TOOLS], "原对象被改了 —— 会泄漏到下一轮"
    assert narrowed.instructions == "别的事别做"


def test_the_real_frontline_agent_is_not_mutated(clean, monkeypatch):
    """回归钉子：``frontline_agent`` 是模块级单例，裁剪只能发生在副本上。

    这条用**真的** agent 跑一遍 —— 用假对象测不出 `copy.copy(Agent)` 在 SDK 的数据类上
    到底能不能赋值（实测能，但换 SDK 版本后未必）。
    """
    from src.agents.frontline import frontline_agent

    before = [t.name for t in frontline_agent.tools]
    monkeypatch.setenv("AGENT_TOOL_SELECT", "keyword")
    monkeypatch.setenv("AGENT_TOOL_SELECT_MAX", "1")
    narrowed = toolselect.narrow(frontline_agent, "把材料做成一份 PPT 大纲")

    assert [t.name for t in frontline_agent.tools] == before
    assert narrowed is not frontline_agent
    assert len(narrowed.tools) <= len(before)
    # 交付永远在：裁掉它等于这一轮什么都交不出去
    assert "deliver" in [t.name for t in narrowed.tools]