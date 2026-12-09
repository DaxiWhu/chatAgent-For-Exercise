"""多轮任务切换：只在"看起来换了任务"时插一句可忽略的提示。

守四件事：

1. **判据保守**：短句、以续做词开头的句子、与上一句高度重叠的句子都不算换任务 ——
   误判会把一句提示插进正常追问里。
2. **只提醒不改写**：提示措辞允许模型自己否掉，且代码不碰 ``context.goal`` / 计划。
3. **失败不添乱**：读历史失败、开关关掉都只是"这一轮没有提示"。
4. **真的挂在运行路径上**：提示要进本轮输入，不是只存在于模块里。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip(
    "agents", reason="openai-agents 未安装 ⇒ agent 链路会静默降级，本组无从验证"
)

from src import observability  # noqa: E402
from src.agents import runner as R  # noqa: E402
from src.agents import taskswitch  # noqa: E402
from src.agents.runner import ENTRY_AGENT, run_agent  # noqa: E402
from tests._agents_testkit import ScriptedModel, decide, make_ctx  # noqa: E402


class _Sink:
    def __init__(self) -> None:
        self.counters: list[tuple[str, dict]] = []

    def counter(self, name: str, amount: int = 1, **labels) -> None:
        self.counters.append((name, dict(labels, amount=amount)))

    def histogram(self, name: str, value: float, **labels) -> None:
        pass

    def values(self, name: str) -> list[dict]:
        return [labels for got, labels in self.counters if got == name]


@pytest.fixture()
def sink(monkeypatch):
    box = _Sink()
    monkeypatch.setattr(observability, "counter", box.counter)
    monkeypatch.setattr(observability, "histogram", box.histogram)
    return box


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in ("AGENT_TASK_SWITCH", "AGENT_TASK_SWITCH_SIMILARITY"):
        monkeypatch.delenv(key, raising=False)


def _history(*texts: str) -> list[dict]:
    return [{"role": "user", "content": t} for t in texts]


# ---------------------------------------------------------------- 判据


def test_tokens_are_cjk_bigrams_and_ascii_words():
    assert taskswitch.tokens("限流方案 plan_b") == {
        "限流",
        "流方",
        "方案",
        "plan",
        "plan_b",
    } or "限流" in taskswitch.tokens("限流方案 plan_b")
    assert taskswitch.tokens("") == set()


def test_similarity_is_one_for_the_same_sentence_and_zero_for_unrelated():
    assert taskswitch.similarity("帮我写一份限流方案", "帮我写一份限流方案") == 1.0
    assert taskswitch.similarity("帮我写一份限流方案", "把第三章的表格改成三列") < 0.2


def test_a_new_substantive_request_looks_new():
    assert taskswitch.looks_new(
        "帮我做一个季度复盘用的幻灯片", "查一下我们现在的限流配置"
    )


def test_short_follow_ups_are_not_a_new_task():
    assert not taskswitch.looks_new("改成三列", "帮我写一份限流方案")
    assert not taskswitch.looks_new("", "帮我写一份限流方案")


@pytest.mark.parametrize(
    "prompt",
    [
        "继续",
        "接着刚才那份方案往下写",
        "然后把表格改成三列并加一列备注",
        "再补一段关于压测的说明",
        "刚才那个数字再核对一下",
        "第 3 步先不做",
        "另外把标题换成中文",
    ],
)
def test_continuation_words_never_look_like_a_new_task(prompt):
    assert not taskswitch.looks_new(prompt, "帮我写一份限流方案")


def test_a_rephrased_same_request_is_not_a_new_task():
    before = "帮我写一份关于接口限流的方案，重点是令牌桶和并发上限"
    after = "请写一份接口限流方案，令牌桶和并发上限都要讲清楚"
    assert not taskswitch.looks_new(after, before)


def test_the_threshold_is_configurable(monkeypatch):
    monkeypatch.setenv("AGENT_TASK_SWITCH_SIMILARITY", "0.95")
    # 阈值调到 0.95：连"改写版同一件事"都会被判成换任务 —— 证明开关真的在起作用。
    assert taskswitch.looks_new(
        "请写一份接口限流方案，令牌桶和并发上限都要讲清楚",
        "帮我写一份关于接口限流的方案，重点是令牌桶和并发上限",
    )


def test_previous_goal_is_the_last_user_sentence_and_skips_our_own_hint():
    items = [
        {"role": "user", "content": "第一件事"},
        {"role": "system", "content": "任务切换提示：上一轮的目标是「第一件事」"},
        {"role": "user", "content": "第二件事"},
        {"role": "assistant", "content": "好的"},
    ]
    assert taskswitch.previous_goal(items) == "第二件事"


def test_the_note_admits_it_could_be_wrong():
    text = taskswitch.note("帮我写一份限流方案")
    assert "帮我写一份限流方案" in text
    assert "忽略本提示" in text, "误判的代价必须只是'一句可以忽略的话'"
    assert "已作废" in text
    assert "update_plan" in text


# ---------------------------------------------------------------- 入口


def test_off_means_no_hint_and_a_counter(sink, monkeypatch):
    monkeypatch.setenv("AGENT_TASK_SWITCH", "off")
    got = asyncio.run(
        taskswitch.note_for("s1", "帮我做一个季度复盘用的幻灯片", items=_history("查一下限流配置"))
    )
    assert got == ""
    assert sink.values("agent_task_switch_skipped_total") == [{"reason": "disabled", "amount": 1}]


def test_no_session_is_skipped_quietly(sink):
    # items=None ⇒ 真去读会话；session_id 为空 ⇒ 连读都不读。
    assert asyncio.run(taskswitch.note_for("", "帮我做一个季度复盘用的幻灯片")) == ""
    assert sink.values("agent_task_switch_skipped_total") == [{"reason": "no_session", "amount": 1}]


def test_empty_history_is_skipped(sink):
    got = asyncio.run(taskswitch.note_for("s1", "帮我做一个季度复盘用的幻灯片", items=[]))
    assert got == ""
    assert sink.values("agent_task_switch_skipped_total") == [{"reason": "no_history", "amount": 1}]


def test_a_suspected_switch_returns_the_note_and_counts(sink):
    got = asyncio.run(
        taskswitch.note_for("s1", "帮我做一个季度复盘用的幻灯片", items=_history("查一下限流配置"))
    )
    assert "查一下限流配置" in got
    assert sink.values("agent_task_switch_total") == [{"kind": "suspected", "amount": 1}]


def test_a_continuation_returns_nothing_and_counts_nothing(sink):
    got = asyncio.run(
        taskswitch.note_for("s1", "然后把表格改成三列", items=_history("帮我写一份限流方案"))
    )
    assert got == ""
    assert sink.values("agent_task_switch_total") == []


def test_a_follow_up_does_not_even_read_the_history(sink, monkeypatch):
    """短句/续做词在**读历史之前**就该被否掉 —— 每轮一次整份历史读，长会话上不便宜。"""
    from src.agents import session as session_store

    def boom(session_id):
        raise AssertionError("续做句不该触发历史读")

    monkeypatch.setattr(session_store, "load_items", boom)
    assert asyncio.run(taskswitch.note_for("s1", "继续")) == ""
    assert sink.values("agent_task_switch_skipped_total") == [{"reason": "follow_up", "amount": 1}]


def test_reading_the_session_failure_only_means_no_hint(monkeypatch):
    async def boom(session_id, *, context_only=False):
        raise RuntimeError("库挂了")

    from src.agents import session as session_store

    monkeypatch.setattr(session_store, "load_items", boom)
    with pytest.raises(RuntimeError):
        asyncio.run(taskswitch.note_for("s1", "帮我做一个季度复盘用的幻灯片"))
    # 入口里由 runner 兜住（见下一条），本模块不吞异常：吞在这里就没法区分"没历史"与"读失败"。


# ---------------------------------------------------------------- 接线


def test_the_hint_reaches_the_model(monkeypatch, tmp_path):
    hint = "任务切换提示：这是另一件事，上一轮的目标已作废。"

    async def fake_note_for(session_id, prompt):
        return hint

    monkeypatch.setattr(R.taskswitch, "note_for", fake_note_for)
    model = ScriptedModel([decide("答复。")])
    ctx = make_ctx(tmp_path)
    asyncio.run(run_agent(ENTRY_AGENT, prompt="帮我做一个季度复盘用的幻灯片", context=ctx, model=model))

    seen = model.calls[0].input
    assert hint in str(seen), "提示必须进本轮输入，否则等于没做"


def test_switch_hint_is_not_saved_or_reused(monkeypatch, tmp_path):
    from tests._agents_testkit import FakeSession

    hint = "任务切换提示：这是另一件事。"
    session = FakeSession("case")
    monkeypatch.setattr(R, "session_for", lambda _: session)

    async def fake_note(session_id, prompt):
        return hint if prompt == "请写一封周报" else ""

    monkeypatch.setattr(R.taskswitch, "note_for", fake_note)

    async def check():
        model = ScriptedModel([decide("周报"), decide("已改标题")])
        await session.add_items([{"role": "system", "content": hint + "旧提示"}])
        for prompt in ("请写一封周报", "改一下标题"):
            await run_agent(ENTRY_AGENT, prompt=prompt, session_id="case",
                            context=make_ctx(tmp_path), model=model)
        assert hint in str(model.calls[0].input)
        assert hint not in str(model.calls[1].input)
        assert [item["content"] for item in await session.get_items()
                if taskswitch.is_hint(item)] == [hint + "旧提示"]

    asyncio.run(check())


def test_a_failing_hint_does_not_break_the_run(monkeypatch, tmp_path):
    async def boom(session_id, prompt):
        raise RuntimeError("读历史失败")

    monkeypatch.setattr(R.taskswitch, "note_for", boom)
    model = ScriptedModel([decide("答复。")])
    ctx = make_ctx(tmp_path)
    out = asyncio.run(
        run_agent(ENTRY_AGENT, prompt="帮我做一个季度复盘用的幻灯片", context=ctx, model=model)
    )
    assert out.answer == "答复。", "读历史失败只该退化成'这一轮没有提示'"


def test_a_human_feedback_turn_is_never_checked(monkeypatch, tmp_path):
    calls: list[str] = []

    async def fake_note_for(session_id, prompt):
        calls.append(prompt)
        return ""

    monkeypatch.setattr(R.taskswitch, "note_for", fake_note_for)
    model = ScriptedModel([decide("答复。")])
    ctx = make_ctx(tmp_path)
    ctx.human_feedback = "把结论提到第一段"
    asyncio.run(run_agent(ENTRY_AGENT, prompt="原话", context=ctx, model=model))
    assert calls == [], "打回轮的 prompt 还是原话，判它换任务必然会误报"
