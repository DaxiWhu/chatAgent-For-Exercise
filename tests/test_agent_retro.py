"""复盘沉淀：一句话、确定性、失败不添乱、且真的挂在收尾路径上。

这一组守四件事（每一件失效都不报错）：

1. **模板自足**：记忆会在很久以后、另一个话题下被注入。句子必须自带目标与卡点，
   不能写"刚才那个任务"。
2. **确定性**：同一份 StepLog 产出逐字节相同的句子（可测、可缓存、可 diff）。
3. **默认关**：它会改变模型下一轮看到的东西 ⇒ 不配就该与改造前逐字节一致。
4. **不添乱**：写记忆失败只 warning —— 熔断路径上抛异常，用户就收到一条错误报告。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip(
    "agents", reason="openai-agents 未安装 ⇒ agent 链路会静默降级，本组无从验证"
)

from agents.items import Usage  # noqa: E402

from src import observability  # noqa: E402
from src.agents import retro  # noqa: E402
from src.agents.runner import ENTRY_AGENT, run_agent  # noqa: E402
from src.agents.steps import StepLog  # noqa: E402
from tests._agents_testkit import ScriptedModel, call, decide, make_ctx  # noqa: E402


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
    monkeypatch.delenv("AGENT_RETRO_MEMORY", raising=False)
    return monkeypatch


def _ctx(*, owner: str = "u-1", goal: str = "把季度数据整理成一页汇报"):
    steps = StepLog()
    for name, status in (("research", "ok"), ("calculate", "failed"), ("calculate", "failed")):
        steps.steps.append(SimpleNamespace(tool=name, status=status))
    return SimpleNamespace(
        owner_key=owner,
        goal=goal,
        steps=steps,
        tenant="t-1",
        thread_id="th-1",
        stats=SimpleNamespace(tool_calls=3),
    )


def _writes(monkeypatch) -> list[dict]:
    captured: list[dict] = []

    def fake(**kwargs):
        captured.append(kwargs)
        return {"ok": True, "id": "m-1", "action": "added"}

    monkeypatch.setattr(retro.memory, "remember_memory", fake)
    return captured


# --------------------------------------------------------------------------- #
# 模板
# --------------------------------------------------------------------------- #
def test_the_note_names_the_task_the_ending_and_the_sticking_point():
    text = retro.compose(
        goal="把季度数据整理成一页汇报",
        exit_reason="token_budget",
        stuck_tool="calculate",
        stuck_times=2,
    )
    assert "把季度数据整理成一页汇报" in text, "记忆必须自带目标，否则下次认不出来"
    assert "token 预算" in text
    assert "calculate" in text and "2 次" in text


def test_a_repeated_action_is_named_when_nothing_failed():
    text = retro.compose(goal="查资料", exit_reason="max_turns", max_repeat=5)
    assert "重复了 5 次" in text


def test_the_composition_is_deterministic():
    def once():
        return retro.compose(goal="g", exit_reason="run_timeout", stuck_tool="research",
                             stuck_times=1, max_repeat=0, tool_calls=9)

    assert len({once() for _ in range(5)}) == 1


def test_the_note_is_capped_because_it_is_injected_every_turn():
    text = retro.compose(goal="长" * 500, exit_reason="guard_stop", stuck_tool="x", stuck_times=1)
    assert len(text) <= retro._MAX_CHARS
    assert text.endswith("。")


# --------------------------------------------------------------------------- #
# 开关与归属
# --------------------------------------------------------------------------- #
def test_it_is_off_by_default(sink, clean):
    assert not retro.enabled()
    assert retro.note(_ctx(), exit_reason="token_budget") == ""
    assert [c for _n, c in sink.counters] == [{"reason": "disabled", "amount": 1}]


def test_a_normal_ending_never_writes(sink, clean, monkeypatch):
    clean.setenv("AGENT_RETRO_MEMORY", "on")
    assert retro.note(_ctx(), exit_reason="passed") == ""
    assert sink.counters[0][1]["reason"] == "normal"


def test_without_an_owner_there_is_nothing_to_attach_to(sink, clean, monkeypatch):
    clean.setenv("AGENT_RETRO_MEMORY", "on")
    writes = _writes(monkeypatch)
    assert retro.note(_ctx(owner=""), exit_reason="token_budget") == ""
    assert writes == []
    assert sink.counters[0][1]["reason"] == "no_owner"


def test_without_a_goal_the_note_is_skipped(sink, clean, monkeypatch):
    clean.setenv("AGENT_RETRO_MEMORY", "on")
    writes = _writes(monkeypatch)
    assert retro.note(_ctx(goal="   "), exit_reason="token_budget") == ""
    assert writes == []


def test_a_written_note_is_a_feedback_memory_of_its_own_source(sink, clean, monkeypatch):
    clean.setenv("AGENT_RETRO_MEMORY", "on")
    writes = _writes(monkeypatch)
    assert retro.note(_ctx(), exit_reason="token_budget") == "m-1"
    assert len(writes) == 1
    assert writes[0]["owner_key"] == "u-1"
    assert writes[0]["kind"] == "feedback", "这是'踩过的坑'，不是项目事实"
    assert writes[0]["source"] == "retro", "来源要能区分'模型主动记的'与'运行结束时补的'"
    assert "把季度数据整理成一页汇报" in writes[0]["content"]
    assert ("agent_retro_written_total", {"exit_reason": "token_budget", "amount": 1}) in sink.counters


def test_a_write_failure_is_only_a_counter(sink, clean, monkeypatch):
    clean.setenv("AGENT_RETRO_MEMORY", "on")

    def boom(**_kwargs):
        raise RuntimeError("库挂了")

    monkeypatch.setattr(retro.memory, "remember_memory", boom)
    assert retro.note(_ctx(), exit_reason="guard_stop") == ""
    assert sink.counters[0][1]["reason"] == "error"


def test_a_refused_write_is_counted_with_its_reason(sink, clean, monkeypatch):
    clean.setenv("AGENT_RETRO_MEMORY", "on")
    monkeypatch.setattr(
        retro.memory, "remember_memory",
        lambda **_kwargs: {"ok": False, "reason": "duplicate"},
    )
    assert retro.note(_ctx(), exit_reason="max_turns") == ""
    assert sink.counters[0][1]["reason"] == "duplicate"


# --------------------------------------------------------------------------- #
# 接线：真的挂在 run_agent 的收尾路径上
# --------------------------------------------------------------------------- #
def test_a_budget_stop_leaves_a_retro_note(sink, clean, monkeypatch, tmp_path):
    """端到端钉子：``token_budget`` 是**最便宜**能造出来的异常收尾，用它验接线。

    错的话：``retro`` 写得很漂亮但从来没被调用过 —— 那正是本项目最怕的一种
    "做了等于没做"（模块在、单测绿、线上一条记忆都没有）。
    """
    clean.setenv("AGENT_RETRO_MEMORY", "on")
    clean.setenv("AGENT_RUN_TOKEN_BUDGET", "50")
    writes = _writes(monkeypatch)
    model = ScriptedModel(
        [call("research", {"question": "限流是怎么算的？"}, "c1"), decide("答复。")],
        usage=Usage(input_tokens=120, output_tokens=80),
    )
    ctx = make_ctx(tmp_path, owner_key="u-1")

    out = asyncio.run(run_agent(ENTRY_AGENT, prompt="限流怎么算的？", context=ctx, model=model))

    assert out.exit_reason == "token_budget"
    assert len(writes) == 1, "异常收尾必须留下一条复盘记忆"
    assert "限流怎么算的？" in writes[0]["content"]
    assert writes[0]["kind"] == "feedback"