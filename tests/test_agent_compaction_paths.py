"""压缩链路里"平时跑不到、出事才跑"的那些分支。

这些用例钉的是**降级路径**：没有模型 Key 时摘要必须返回空串而不是抛异常、投影
记录比历史还长时必须原样返回而不是切出负索引、窗口压缩算不出收益时必须放弃而
不是硬压。它们都不会真的调用模型、也不会建库 —— 摘要调用全部被替换成确定值。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

import src.agents.compaction as C
import src.agents.memory as MEM
from src.agents.compaction_store import InMemoryCompactionStore
from tests._agents_testkit import FakeSession

HERE = Path(__file__).resolve().parent
# 这台机器上 mkdir 会被沙箱拒绝（WinError 5），所以"不存在的目录"只能是字面路径。
NO_DIR = HERE / "_no_such_assets"


def _run(coro):
    return asyncio.run(coro)


def _rounds(n: int, size: int = 1) -> list[dict]:
    """造 n 轮对话（user/assistant 成对），size 控制正文长短。"""
    body = "请解释限流算法的判定值与窗口关系" * size
    items: list[dict] = []
    for i in range(n):
        items.append({"role": "user", "content": f"第{i}轮：{body}"})
        items.append({"role": "assistant", "content": f"第{i}轮回答：{body}"})
    return items


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in (
        "AGENT_HISTORY_COMPACT",
        "AGENT_HISTORY_KEEP_ROUNDS",
        "AGENT_HISTORY_COMPACT_RATIO",
        "AGENT_HISTORY_COMPACT_TARGET_RATIO",
        "AGENT_HISTORY_COMPACT_RETAIN_RATIO",
        "AGENT_HISTORY_COMPACT_TIMEOUT",
        "AGENT_HISTORY_COMPACT_MAX_CHARS",
    ):
        monkeypatch.delenv(name, raising=False)
    C.reset_compaction_state()
    yield
    C.reset_compaction_state()


def test_switches_and_defaults(monkeypatch):
    """总开关只认明确的真/假词：拼错或空值必须关，否则压缩会在没被告知时启动。"""
    assert C.history_compact_enabled() is False
    monkeypatch.setenv("AGENT_HISTORY_COMPACT", " YES ")
    assert C.history_compact_enabled() is True
    for off in ("0", "off", "false", "no"):
        monkeypatch.setenv("AGENT_HISTORY_COMPACT", off)
        assert C.history_compact_enabled() is False
    monkeypatch.setenv("AGENT_HISTORY_COMPACT", "maybe")
    assert C.history_compact_enabled() is False
    assert C.keep_rounds() == 5
    assert C.window_compact_ratio() == pytest.approx(0.80)
    assert C.target_ratio() == pytest.approx(0.40)
    assert C.retain_ratio() == pytest.approx(0.16)


def test_ratios_budgets_and_window_limits(monkeypatch):
    """预算换算必须夹住非法值：KEEP_ROUNDS=0 会让保留轮数为零，压缩把当前问题也压掉。"""
    monkeypatch.setenv("AGENT_HISTORY_KEEP_ROUNDS", "7")
    assert C.keep_rounds() == 7
    monkeypatch.setenv("AGENT_HISTORY_KEEP_ROUNDS", "0")
    assert C.keep_rounds() == 1

    monkeypatch.setenv("AGENT_HISTORY_COMPACT_RATIO", "0.5")
    monkeypatch.setenv("AGENT_HISTORY_COMPACT_TARGET_RATIO", "0.25")
    monkeypatch.setenv("AGENT_HISTORY_COMPACT_RETAIN_RATIO", "0.5")
    monkeypatch.setattr(C, "history_token_limit", lambda: 1000)
    assert C.window_compact_trigger() == 500
    assert C.window_target() == 250
    assert C.tail_budget() == 500

    # 没有总预算时三个水位都必须是 None —— 0 会被读成"压到零"。
    monkeypatch.setattr(C, "history_token_limit", lambda: None)
    assert C.window_compact_trigger() is None
    assert C.window_target() is None
    assert C.tail_budget() is None

    monkeypatch.setenv("AGENT_HISTORY_COMPACT_TIMEOUT", "abc")
    assert C._summarize_timeout() == pytest.approx(30.0)
    monkeypatch.setenv("AGENT_HISTORY_COMPACT_TIMEOUT", "2")
    assert C._summarize_timeout() == pytest.approx(2.0)
    monkeypatch.setenv("AGENT_HISTORY_COMPACT_MAX_CHARS", "10")
    assert C._max_segment_chars() == 1000
    monkeypatch.setenv("AGENT_HISTORY_COMPACT_MAX_CHARS", "5000")
    assert C._max_segment_chars() == 5000


def test_context_overflow_markers():
    """溢出判据只看文案：类型判据漏一种网关就会静默失效，兜底等于不存在。"""
    assert C.is_context_overflow(RuntimeError("Maximum context length is 8192")) is True
    assert C.is_context_overflow(RuntimeError("上下文长度超过最大限制")) is True
    assert C.is_context_overflow(ValueError("too many tokens")) is True
    assert C.is_context_overflow(RuntimeError("连接被重置")) is False


def test_text_rendering_of_items():
    """历史条目渲染要认 SDK 的三种形态，否则摘要里只剩一串 role 名、没有内容。"""
    assert C._content_text(None) == ""
    assert C._content_text("abc") == "abc"
    assert C._content_text(42) == "42"
    parts = ["a", {"text": "b"}, {"content": "c"}, SimpleNamespace(text="d"), 42, {"other": 1}]
    # 列表里只收字符串部件：非字符串（数字、无 text 的 dict）被跳过而不是转成 str，
    # 否则一条 token 统计会被渲染进摘要正文。
    assert C._content_text(parts) == "a b c d"
    assert C._content_text(SimpleNamespace(content="x")) == str(SimpleNamespace(content="x"))

    assert C._item_text({"type": "function_call", "name": "kb_search",
                         "arguments": '{"query":"x"}'}) == '[工具调用 kb_search] {"query":"x"}'
    assert C._item_text({"type": "function_call_output", "output": "命中 2 条"}) == "[工具返回] 命中 2 条"
    assert C._item_text({"role": "user", "content": "你好"}) == "user: 你好"
    assert C._item_text({"type": "message", "content": "hi"}) == "message: hi"
    # "kind" 是记忆候选块（_parse_candidates 产出）的字段，不是消息的 type；
    # 两个都认，所以这里渲染成 kind 的值。只认 type 的话摘要里会变成 "?:"，
    # 读者分不清那是"用户说的一句话"还是"一条待入库的记忆候选"。
    assert C._item_text({"kind": "message", "content": "hi"}) == "message: hi"
    assert C._item_text({"kind": "decision", "content": "选 A"}) == "decision: 选 A"
    # 两个都没有才退化成 ?（刻意的兜底，不是消息类型名）。
    assert C._item_text({"content": "无 role"}) == "?: 无 role"
    assert C._item_text(SimpleNamespace(type="assistant", content="hi")) == "assistant: hi"

    mixed = [{"role": "user", "content": "q"}, SimpleNamespace(type="human", content="q2"),
             {"role": "assistant", "content": "a"}]
    assert C.round_starts(mixed) == [0, 1]


def test_plan_keep_from_and_tail(monkeypatch):
    """保留段起点必须只有一个算法：按轮数和按 token 两条路分叉时校验会随机通过。"""
    items = _rounds(3)
    assert C.round_starts(items) == [0, 2, 4]
    assert C._plan_keep_from(items, keep=2) == 2
    assert C._plan_keep_from(items, keep=3) is None

    # 没配预算 → 退回按轮数（旧口径）
    monkeypatch.setattr(C, "tail_budget", lambda: None)
    assert C._plan_tail(items, cap=2) == 2

    # budget=0 是强压：只留最后一轮，且不能返回 0（那等于没压）
    monkeypatch.setattr(C, "tail_budget", lambda: 0)
    assert C._plan_tail(items, cap=5) == 4
    # 同一条下限直接钉在 token 那条路上：idx == 0 的短路，budget=0 也切不掉最新一轮
    assert C._keep_from_by_tokens(items, budget=0, cap=5) == 4

    monkeypatch.setattr(C.history_budget, "_item_tokens", lambda x: 1)
    assert C._keep_from_by_tokens(items, budget=2, cap=5) == 4
    # 预算足够装下全部轮次时返回 None（0 会被误当成"从第一条开始保留"）
    assert C._keep_from_by_tokens(items, budget=100, cap=5) is None
    assert C._keep_from_by_tokens([{"role": "assistant", "content": "x"}], budget=1, cap=2) is None


def test_plan_keep_to_target(monkeypatch):
    """目标水位反推：after 必须把摘要上限和抬头也算进去，否则压完仍贴着触发线。"""
    monkeypatch.setattr(C, "_SUMMARY_PREAMBLE", "")
    monkeypatch.setattr(C, "_summary_max_chars", lambda n: 0)
    monkeypatch.setattr(C.history_budget, "_item_tokens", lambda x: 10)

    items = _rounds(5)  # 10 条 ×10 token = 100
    assert C._plan_keep_to_target(items, target=40) == (6, 2, 40, 100)
    assert C._plan_keep_to_target(items, target=200) is None
    assert C._plan_keep_to_target(items, target=1) is None
    assert C._plan_keep_to_target([{"role": "assistant", "content": "x"}], target=1) is None

    monkeypatch.setattr(C, "count_tokens", lambda s: 20 if s else 0)
    monkeypatch.setattr(C.history_budget, "_item_tokens", lambda x: 5)
    assert C._items_tokens_over("说明", [], 12) is True
    assert C._items_tokens_over("", [{"role": "user", "content": "a"}] * 3, 12) is True
    assert C._items_tokens_over("", [{"role": "user", "content": "a"}] * 2, 12) is False


def test_split_summary_and_candidates():
    """候选块要从摘要正文里摘除：留在正文里会被下一轮当成"要执行的事"再喂给模型。"""
    raw = ("第一段\n\n\n\n<memories>\n- [preference] 回答先给结论\n- 没有类别\n"
           "* [PERSONA] 大写也认\n- [bogus] 未知类别\n-   \n不是列表行\n</memories>\n最后")
    body, candidates = C._split_summary(raw)
    assert body == "第一段\n\n最后"
    assert [c["kind"] for c in candidates] == ["preference", "project", "persona", "project"]
    assert candidates[0]["content"] == "回答先给结论"

    assert C._split_summary("纯正文") == ("纯正文", [])
    assert C._split_summary(None) == ("", [])

    block = "\n".join(f"- [preference] 条目{i}" for i in range(12))
    assert len(C._parse_candidates(block)) == 10


def test_summary_prompt_goal_block():
    """目标变化必须钉进提示词，否则摘要会把任务写成另一件事（且没有任何报错）。"""
    base = C._summary_system_prompt()
    assert "这件事一开始的目标" not in base
    assert "600" in base
    short = C._summary_system_prompt(goal="  把限流改成令牌桶\n 谢谢 ", max_chars=800)
    assert "这件事一开始的目标是：把限流改成令牌桶 谢谢" in short
    long_goal = C._summary_system_prompt(goal="g" * 600)
    assert "…（已截断）" in long_goal


def test_summarize_items_client_paths(monkeypatch):
    """摘要失败必须降级成空串：抛异常会把"这轮没压"变成"这轮直接失败"。"""
    monkeypatch.setattr(C, "_client_or_none", lambda: None)
    assert C.summarize_items([{"role": "user", "content": "你好"}]) == ""

    monkeypatch.setattr(C, "_client_or_none", lambda: object())
    assert C.summarize_items([]) == ""

    seen: list = []

    class _Completions:
        def __init__(self, response=None, exc=None):
            self.response = response
            self.exc = exc
            self.kwargs = None

        def create(self, **kwargs):
            self.kwargs = kwargs
            if self.exc:
                raise self.exc
            return self.response

    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="  摘要正文  "))],
        usage=SimpleNamespace(total_tokens=7),
    )
    completions = _Completions(response=response)
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    monkeypatch.setattr(C, "_client_or_none", lambda: fake_client)
    monkeypatch.setattr(C, "_model_config", lambda: ("fake-model", "k", ""))
    text = C.summarize_items([{"role": "user", "content": "你好"}], on_usage=seen.append)
    assert text == "摘要正文"
    assert seen[0].total_tokens == 7
    assert completions.kwargs["model"] == "fake-model"
    assert completions.kwargs["messages"][1]["content"] == "user: 你好"

    monkeypatch.setattr(C, "_client_or_none", lambda: SimpleNamespace(
        chat=SimpleNamespace(completions=_Completions(exc=RuntimeError("boom")))))
    assert C.summarize_items([{"role": "user", "content": "你好"}]) == ""

    monkeypatch.setattr(C, "_client_or_none", lambda: SimpleNamespace(
        chat=SimpleNamespace(completions=_Completions(
            response=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="   "))])))))
    assert C.summarize_items([{"role": "user", "content": "你好"}]) == ""


def test_client_construction_and_failure(monkeypatch):
    """没有 Key 时必须返回 None 而不是报错：降级路径就是"这轮不压"，不是"这轮失败"。"""
    monkeypatch.setattr(C, "agent_model_config", lambda: (None, "", ""))
    assert C._model_config() == ("deepseek-chat", "", "")
    assert C._client_or_none() is None

    monkeypatch.setattr(C, "_model_config", lambda: ("m", "sk-test", ""))
    first = C._client_or_none()
    assert first is not None
    assert first.api_key == "sk-test"
    assert C._client_or_none() is first  # 必须复用，否则每次压缩多建一个连接池

    C.reset_compaction_state()
    monkeypatch.setattr(C, "_model_config", lambda: ("m", "sk-test", "http://127.0.0.1:9/v1"))
    with_base = C._client_or_none()
    assert with_base.base_url.host == "127.0.0.1"

    import openai

    def _boom(**kwargs):
        raise RuntimeError("构造失败")

    C.reset_compaction_state()
    monkeypatch.setattr(openai, "OpenAI", _boom)
    assert C._client_or_none() is None
    assert C._client_failed is True
    assert C._client_or_none() is None


def test_long_summary_sends_each_batch_and_aborts_if_a_batch_fails(monkeypatch):
    monkeypatch.setattr(C, "_max_segment_chars", lambda: 100)
    monkeypatch.setattr(C, "_client_or_none", lambda: object())
    bodies = []

    def call(client, body, **kwargs):
        bodies.append(body)
        assert len(body) <= 100
        return "精简摘要"

    monkeypatch.setattr(C, "_summarize_body", call)
    segment = [{"role": "user", "content": "old-key " + "s" * 150 + " final-key"}]
    assert C.summarize_items(segment) == "精简摘要"
    assert "old-key" in bodies[0] and "final-key" in bodies[-1]
    assert "精简摘要" in bodies[-1]

    monkeypatch.setattr(C, "_summarize_body", lambda client, body, **kw: "摘要" if "old-key" in body else "")
    assert C.summarize_items(segment) == ""


def test_project_history_rules(monkeypatch):
    """投影记录比历史还长时必须原样返回：负索引切片会静默返回错误的历史。"""
    history = _rounds(3)
    assert C.project_history(history, None) == history
    assert C.project_history(history, {}) == history
    assert C.project_history(history, {"summary": "   ", "covered_items": 2}) == history
    assert C.project_history(history, {"summary": "s", "covered_items": 0}) == history
    assert C.project_history(history, {"summary": "s", "covered_items": 99}) == history

    projected = C.project_history(history, {"summary": "摘要正文", "covered_items": 2})
    assert projected[0]["content"] == C._SUMMARY_PREAMBLE + "摘要正文"
    assert projected[1:] == history[2:]

    monkeypatch.setattr(C, "_memory_marker", lambda: "MEM")
    with_memory = [history[0], {"role": "user", "content": "MEM 记忆条目"}, *history[1:]]
    hoisted = C.project_history(with_memory, {"summary": "s", "covered_items": 3})
    assert hoisted[1] == with_memory[1]
    assert hoisted[2:] == with_memory[3:]
    assert C._memory_items([]) == []
    assert C._memory_items(with_memory) == [with_memory[1]]


def test_compacting_session_passthrough_and_read_raw():
    """读写必须原样透传并加锁：投影只影响 get_items，落库的还是原始历史。"""
    inner = FakeSession("T")
    inner.items = _rounds(2)
    session = C.CompactingSession(inner)
    assert session.session_id == "T"

    _run(session.add_items([{"role": "user", "content": "新的一条"}]))
    assert inner.items[-1]["content"] == "新的一条"
    assert _run(session.pop_item())["content"] == "新的一条"

    assert _run(session.read_raw(1, 3)) == inner.items[1:3]
    assert _run(session.read_raw()) == inner.items

    inner.items = _rounds(3)
    assert _run(session.get_items()) == inner.items
    assert len(_run(session.get_items(limit=2))) == 2

    _run(session.clear_session())
    assert inner.items == []


def test_compacting_session_projection_and_run_compaction(monkeypatch):
    """有压缩记录时 get_items 必须换成投影结果，否则每轮都把已压掉的历史再喂一遍。"""
    store = InMemoryCompactionStore()
    history = _rounds(3)
    _run(store.record("T", covered_items=2, summary="摘要正文",
                      summary_tokens=10, shadowed_tokens=90))
    inner = FakeSession("T")
    inner.items = history
    session = C.CompactingSession(inner, store=store)
    items = _run(session.get_items())
    assert items[0] == {"role": "system", "content": C._SUMMARY_PREAMBLE + "摘要正文"}
    assert items[1:] == history[2:]

    captured: dict = {}

    async def fake_compact(session_id, *, session=None, force=False, owner_key=""):
        captured.update(session_id=session_id, session=session, force=force, owner_key=owner_key)
        return 3

    monkeypatch.setattr(C, "compact_session_history", fake_compact)
    # run_compaction 是 SDK 同名钩子：名字与官方一致（官方靠 getattr 识别），
    # 但返回值必须把 compact_session_history 的条数带出来 —— 吞掉它的话，
    # 按返回值判断"这次压了几条"的调用方永远读到 None（= 以为没压）。
    assert _run(session.run_compaction()) == 3
    assert captured["session_id"] == "T"
    assert captured["session"] is session


def test_compact_session_history_guards(monkeypatch):
    """开关关闭、没有会话、后端不可用时都必须静默返回 0，不能把整轮请求带崩。"""
    assert _run(C.compact_session_history("s-1")) == 0

    monkeypatch.setenv("AGENT_HISTORY_COMPACT", "1")
    assert _run(C.compact_session_history("")) == 0

    import src.agents.session as S

    monkeypatch.setattr(S, "session_for", lambda sid: None)
    assert _run(C.compact_session_history("s-1")) == 0

    def _explode(sid):
        raise RuntimeError("后端炸了")

    monkeypatch.setattr(S, "session_for", _explode)
    assert _run(C.compact_session_history("s-1")) == 0


def test_compact_session_history_success(monkeypatch):
    """成功压缩要写一条覆盖记录并返回被压掉的条数：返回 0 会让调用方以为没压、下轮再压。"""
    monkeypatch.setenv("AGENT_HISTORY_COMPACT", "1")
    monkeypatch.setattr(C, "keep_rounds", lambda: 2)
    monkeypatch.setattr(C, "tail_budget", lambda: 0)

    async def fake_summarize(segment, *, on_usage=None, goal=""):
        return "简短摘要。"

    monkeypatch.setattr(C, "_summarize_async", fake_summarize)
    store = InMemoryCompactionStore()
    inner = FakeSession("T")
    inner.items = _rounds(3, size=2)
    session = C.CompactingSession(inner, store=store)

    dropped = _run(C.compact_session_history("T", session=session))
    assert dropped == 4
    record = _run(store.latest_active("T", scope="history"))
    assert record["covered_items"] == 4
    assert record["summary"] == "简短摘要。"
    assert record["status"] == "active"

    projected = _run(session.get_items())
    assert projected[0]["content"].endswith("简短摘要。")
    assert len(projected) == 3


def test_compact_once_failure_branches(monkeypatch):
    """读不到、算不准、没收益、记录失败时都必须返回 0 且不留半条记录。"""
    monkeypatch.setenv("AGENT_HISTORY_COMPACT", "1")
    monkeypatch.setattr(C, "tail_budget", lambda: 0)

    class _RaisingSession:
        async def get_items(self, limit=None):
            raise RuntimeError("读失败")

    store = InMemoryCompactionStore()
    assert _run(C._compact_once(_RaisingSession(), None, session_id="s",
                                keep=2, stage="session", store=store)) == 0

    async def no_gain(segment, *, on_usage=None, goal=""):
        return "长" * 2000

    monkeypatch.setattr(C, "_summarize_async", no_gain)
    inner = FakeSession("T")
    inner.items = _rounds(2)
    assert _run(C._compact_once(inner, None, session_id="T", keep=2,
                                stage="session", store=store)) == 0
    assert _run(store.latest_active("T")) is None

    async def short(segment, *, on_usage=None, goal=""):
        return "摘要。"

    monkeypatch.setattr(C, "_summarize_async", short)

    class _BrokenStore:
        async def latest_active(self, *args, **kwargs):
            return None

        async def record(self, *args, **kwargs):
            raise RuntimeError("写不进去")

    assert _run(C._compact_once(FakeSession("T"), None, session_id="T", keep=2,
                                stage="session", store=_BrokenStore())) == 0

    class _GrowingSession:
        def __init__(self):
            self.calls = 0

        async def get_items(self, limit=None):
            self.calls += 1
            if self.calls == 1:
                return _rounds(3, size=2)
            return [{"role": "user", "content": "抢先插进来的"}, *_rounds(3, size=2)]

    assert _run(C._compact_once(_GrowingSession(), None, session_id="T", keep=2,
                                stage="session", store=store)) == 0
    assert _run(store.latest_active("T")) is None


def test_compact_for_window(monkeypatch):
    """窗口压缩：算不出目标水位时必须放弃；能压时必须把记忆条提到摘要之后。"""
    items = _rounds(5)
    assert _run(C.compact_for_window(items)) is None  # 开关默认关

    monkeypatch.setenv("AGENT_HISTORY_COMPACT", "1")
    monkeypatch.setattr(C, "history_token_limit", lambda: None)
    assert _run(C.compact_for_window(items)) is None

    monkeypatch.setattr(C, "history_token_limit", lambda: 100)
    monkeypatch.setattr(C.history_budget, "_item_tokens", lambda x: 10)
    assert _run(C.compact_for_window([])) is None
    assert _run(C.compact_for_window(_rounds(1))) is None  # 20 < 触发线 80

    # 水位压不下去
    monkeypatch.setattr(C, "target_ratio", lambda: 0.05)
    monkeypatch.setattr(C, "_SUMMARY_PREAMBLE", "")
    monkeypatch.setattr(C, "_summary_max_chars", lambda n: 0)
    assert _run(C.compact_for_window(items)) is None

    # 收益小于 MIN_WINDOW_GAIN
    monkeypatch.setattr(C, "target_ratio", lambda: 0.40)
    assert _run(C.compact_for_window(items)) is None

    async def fake_summarize(segment, *, on_usage=None, goal=""):
        return "窗口摘要"

    monkeypatch.setattr(C, "_MIN_WINDOW_GAIN", 10)
    monkeypatch.setattr(C, "_summarize_async", fake_summarize)
    monkeypatch.setattr(C, "_memory_marker", lambda: "MEM")
    items[5] = {"role": "assistant", "content": "MEM 记忆条目"}

    replacement = _run(C.compact_for_window(items))
    assert replacement is not None
    assert replacement[0] == {"role": "system", "content": "窗口摘要"}
    assert replacement[1] == items[5]
    assert replacement[2:] == items[6:]


def test_absorb_candidates_branches(monkeypatch):
    """吸收候选记忆：没有归属用户、开关关闭、写库异常都不能把压缩本身带失败。"""
    assert _run(C._absorb_candidates([], owner_key="u")) == 0

    def _must_not_run(**kwargs):
        raise AssertionError("无归属用户时不该写记忆")

    monkeypatch.setattr(MEM, "remember_memory", _must_not_run)
    assert _run(C._absorb_candidates([{"kind": "project", "content": "x"}], owner_key="")) == 0

    calls: list[dict] = []

    def fake_remember(**kwargs):
        calls.append(kwargs)
        return {"ok": True}

    monkeypatch.setattr(MEM, "remember_memory", fake_remember)
    monkeypatch.setattr(MEM, "enabled", lambda: True)
    written = _run(C._absorb_candidates(
        [{"kind": "preference", "content": "a"}, {"kind": "bogus", "content": "b"}],
        owner_key="u1", thread_id="T"))
    assert written == 2
    assert calls[0]["batch_id"] == calls[1]["batch_id"]
    assert calls[0]["source"] == "compaction"
    assert calls[0]["source_thread"] == "T"

    monkeypatch.setattr(MEM, "enabled", lambda: False)
    assert _run(C._absorb_candidates([{"kind": "project", "content": "c"}],
                                     owner_key="u1")) == 0

    state = {"n": 0}

    def flaky(**kwargs):
        state["n"] += 1
        if state["n"] == 2:
            raise RuntimeError("库挂了")
        return {"ok": True}

    monkeypatch.setattr(MEM, "enabled", lambda: True)
    monkeypatch.setattr(MEM, "remember_memory", flaky)
    assert _run(C._absorb_candidates(
        [{"kind": "project", "content": f"c{i}"} for i in range(3)], owner_key="u1")) == 1


def test_lock_or_none():
    """没有锁时也要能当异步上下文用；有锁时必须真的互斥并释放。"""

    async def scenario():
        async with C._lock_or_none(None):
            pass
        lock = asyncio.Lock()
        async with C._lock_or_none(lock) as acquired:
            assert acquired is lock
            assert lock.locked()
        assert not lock.locked()

    _run(scenario())
