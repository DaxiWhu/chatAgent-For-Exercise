"""并发与"按运行切片"：同一条会话上同时跑两轮，读数不能互相串。

为什么单开一份
==============
``runner.run_agent`` 在入口处把 ``context.stats`` 的六项读数切了一份 ``before``，
收尾时再用"现在 - before"播报 ``agent_model_calls`` / ``agent_tool_calls``。这段切片
**写错没有任何报错**：直方图照样有样本，只是样本值变成了"这一次 + 之前所有次"。
分位数统计会把这种污染摊平成一个没有含义的中间值 —— 看板上"每次运行 1 次模型调用"
变成"第二次运行 2 次"，于是容量评估整体翻倍，而日志里一切正常。

第二个问题更贴近线上：同一条 ``thread_id`` 上如果同时进来两轮（用户双击、网关重试、
SSE 断线重连），两轮共享同一个 ``Session``。这时要保证的是**各自交付各自的答案、
会话里不丢也不重**——不是"第二个人等第一个人"。

这两件事都很容易在本地单人跑的时候看不到，所以用 ``asyncio.gather`` 直接压出来。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

pytest.importorskip("agents", reason="openai-agents 未安装 ⇒ agent 链路会静默降级")

from src import observability  # noqa: E402
from src.agents import runner as R  # noqa: E402
from src.agents.context import AgentStats, TaskContext  # noqa: E402
from tests._agents_testkit import FakeSession, ScriptedModel, say  # noqa: E402
from tests.test_agents_pipeline import ENTRY_AGENT  # noqa: E402

#: 资产目录刻意指向不存在的路径：这组用例不写盘（沙箱里临时目录建不了子目录）。
_NO_SUCH_ASSETS = Path(__file__).resolve().parent / "_no_such_assets"


class _RecordingSink:
    """记录型出口：把每次 ``histogram`` 的**原始观测值**留一份。

    ``app.metrics`` 的直方图是 Prometheus 桶，只能读出累积桶计数，反推不出
    "第二次观测到的到底是 1 还是 2"。切片这件事必须看原始值，所以这里自己记。
    """

    def __init__(self) -> None:
        self.histograms: list[tuple[str, float, dict]] = []
        self.counters: list[tuple[str, dict]] = []

    def counter(self, name, amount=1, **labels):  # noqa: ANN001, ANN003
        self.counters.append((name, labels))

    def histogram(self, name, value, **labels):  # noqa: ANN001, ANN003
        self.histograms.append((name, float(value), labels))

    def gauge(self, name, value, **labels):  # noqa: ANN001, ANN003
        pass

    def values(self, name: str) -> list[float]:
        return [v for got, v, _ in self.histograms if got == name]


@pytest.fixture
def sink():
    saved = observability.get_sink()
    rec = _RecordingSink()
    observability.set_sink(rec)
    yield rec
    observability.set_sink(saved)


def _wire(monkeypatch, thread_id: str, session: FakeSession) -> None:
    """把两个模块里的 ``session_for`` 都指到这一条内存会话。

    两个名字都要换：``runner`` 里是惰性取 ``session_module.session_for``，但本文件
    之外还有调用方直接走源模块（见 ``tests/test_agents_pipeline.py`` 的说明）。
    ``REDIS_URL`` 一并摘掉，免得开发机上恰好配了就真往共享实例写。
    """
    from src.agents import session as agentsession

    def _fake_session_for(session_id: str):
        return session if (session_id or "").strip() == thread_id else None

    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setattr(R, "session_for", _fake_session_for)
    monkeypatch.setattr(agentsession, "session_for", _fake_session_for)
    agentsession.reset_sessions()


def _ctx() -> TaskContext:
    return TaskContext(docs_dir="", asset_dir=_NO_SUCH_ASSETS, stats=AgentStats())


# --------------------------------------------------------------------------- #
# ① 同一次请求里的第二次运行：只报自己的调用次数
# --------------------------------------------------------------------------- #
def test_second_run_in_one_request_reports_only_its_own_model_calls(sink):
    """★ 共享一个 ``TaskContext`` 连跑两轮 ⇒ 两次都播报 1，不是 1 然后 2。

    这是"按运行切片"最容易写错的地方：把 ``stats`` 换成累积那份，样本就变成
    ``[1, 2]`` —— 而直方图是分位数统计，混进另一个分布的样本不会报错，
    只会让 P95 变成一个没有含义的中间值。
    """
    ctx = _ctx()
    model = ScriptedModel([say("第一轮"), say("第二轮")])

    first = asyncio.run(R.run_agent(ENTRY_AGENT, prompt="问题一", context=ctx, model=model))
    second = asyncio.run(R.run_agent(ENTRY_AGENT, prompt="问题二", context=ctx, model=model))
    model.assert_complete()

    assert first.answer == "第一轮" and second.answer == "第二轮"
    assert sink.values("agent_model_calls") == [1.0, 1.0], (
        "第二次运行把第一次的调用也数进去了 —— 累积分位数会被摊平，"
        "看板上的'每次运行成本'随请求内节点数线性翻倍"
    )
    assert sink.values("agent_tool_calls") == [0.0, 0.0]


def test_the_same_context_is_not_carrying_a_delivered_buffer(sink):
    """第二轮开始时会清掉 ``delivered``：否则上一轮的答复会被当成这一轮的交付。

    这条与上一条同源（共享上下文），但失败形态不同：答复**内容**串了，
    而不是读数串了 —— 前者用户直接看到，后者只有看板能看到。
    """
    ctx = _ctx()
    model = ScriptedModel([say("甲"), say("乙")])

    asyncio.run(R.run_agent(ENTRY_AGENT, prompt="一", context=ctx, model=model))
    out = asyncio.run(R.run_agent(ENTRY_AGENT, prompt="二", context=ctx, model=model))
    model.assert_complete()

    assert out.answer == "乙", f"第二轮拿到了上一轮的交付：{out.answer!r}"


# --------------------------------------------------------------------------- #
# ② 同一条 thread 上并发两轮：各交各的，会话不丢不重
# --------------------------------------------------------------------------- #
def test_two_concurrent_runs_on_one_thread_keep_their_own_answers(monkeypatch):
    """★ ``asyncio.gather`` 两轮同 thread ⇒ 两个答案各自独立、会话里两句用户话各一条。

    不要求"谁先谁后"（调度本来就不确定），只要求**没有丢、没有重、没有串**。
    串话的具体形态是：B 的模型看到了 A 的问题并照着答，用户看到"答非所问"；
    丢话的形态是会话里少一条用户消息，下一轮模型答得前言不搭后语 —— 都不报错。
    """
    session = FakeSession("T")
    _wire(monkeypatch, "T", session)

    model_a = ScriptedModel([say("A 的答复")])
    model_b = ScriptedModel([say("B 的答复")])

    async def _both():
        return await asyncio.gather(
            R.run_agent(ENTRY_AGENT, prompt="问题 A", context=_ctx(), model=model_a),
            R.run_agent(ENTRY_AGENT, prompt="问题 B", context=_ctx(), model=model_b),
        )

    out_a, out_b = asyncio.run(_both())
    model_a.assert_complete()
    model_b.assert_complete()

    assert {out_a.answer, out_b.answer} == {"A 的答复", "B 的答复"}, (
        f"两个并发运行的答复串了：{out_a.answer!r} / {out_b.answer!r}"
    )
    assert out_a.exit_reason == "unreviewed" and out_b.exit_reason == "unreviewed"

    # 每个模型只被叫一次 —— 若某一轮因并发被重试，脚本会用尽并 assert 失败。
    assert len(model_a.calls) == 1 and len(model_b.calls) == 1

    # 模型**当时看到**的输入里不能有对方的问题（串话的直接证据）。
    seen_a = [item for call in model_a.calls for item in _texts(call.input)]
    seen_b = [item for call in model_b.calls for item in _texts(call.input)]
    assert "问题 B" not in seen_a, f"A 的模型看到了 B 的问题：{seen_a}"
    assert "问题 A" not in seen_b, f"B 的模型看到了 A 的问题：{seen_b}"


def test_concurrent_runs_do_not_crash_the_shared_session(monkeypatch):
    """并发写同一条会话不许抛：``FakeSession.add_items`` 是一次 ``extend``，天然原子。

    这条看起来平淡，但它锁的是**后端契约**：换成逐条 INSERT 的实现后，"两个 run 同时
    收尾"变成两条交叉写入，历史顺序错乱而没有任何异常 —— 线上表现为"模型偶尔记错
    顺序"。真正的 PG 侧断言留给集成测试（需要 DB_URL）。
    """
    session = FakeSession("T2")
    _wire(monkeypatch, "T2", session)

    async def _both():
        return await asyncio.gather(
            R.run_agent(
                ENTRY_AGENT, prompt="甲", context=_ctx(),
                model=ScriptedModel([say("答甲")]), session_id="T2",
            ),
            R.run_agent(
                ENTRY_AGENT, prompt="乙", context=_ctx(),
                model=ScriptedModel([say("答乙")]), session_id="T2",
            ),
        )

    out_a, out_b = asyncio.run(_both())

    assert out_a.exit_reason != "error" and out_b.exit_reason != "error"
    assert {out_a.answer, out_b.answer} == {"答甲", "答乙"}

    blob = "\n".join(str(item) for item in session.items)
    users = [item.get("content") for item in session.items if item.get("role") == "user"]
    assert sorted(users) == sorted(["甲", "乙"]), (
        f"会话里的用户话应当恰好各一条（不丢不重），实际 {users!r}"
    )
    assert len(session.items) == 4, f"两轮 = 两问两答，实际 {session.items!r}"


def _texts(items) -> list[str]:
    """把模型的输入项摊平成文本，用来找"有没有看到对方的问题"。"""
    out: list[str] = []
    for item in items or []:
        if isinstance(item, str):
            out.append(item)
            continue
        content = getattr(item, "content", None)
        if isinstance(content, str):
            out.append(content)
        elif isinstance(content, list):
            for part in content:
                text = getattr(part, "text", None)
                if isinstance(text, str):
                    out.append(text)
    return out