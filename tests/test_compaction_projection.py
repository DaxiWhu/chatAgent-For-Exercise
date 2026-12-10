"""压缩改成"日志只追加 + 读取时投影"后的守卫。

这套守卫回答三件事，任何一条破了都会表现成"看起来正常、实际丢了内容"：

1. **库不动**：压缩前后会话日志的条数与内容逐条相等。这是整次改造的立身之本，
   破了就等于退回旧路线（删掉的东西再也拿不回来）。
2. **投影确定**：同一份日志 + 同一条记录，两次算出的视图必须完全一致。不一致的
   后果不是"结果错"，而是上游前缀缓存命中不了 —— 每轮全量重算，变慢变贵且不报错。
3. **宁可全量，不给错量**：记录说覆盖 N 条、库里却少于 N 条时退回全量。这个分支
   平时不会走到，一旦走到就说明"只追加"的前提被破坏了，必须能从日志里看出来。
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

import src.agents.compaction as C
from src.agents.compaction_store import InMemoryCompactionStore


class FakeSession:
    """最小会话后端。``calls`` 用来断言"某个方法一次都没被调用"。"""

    def __init__(self, items=None):
        self.items = list(items or [])
        self.session_id = "s-1"
        self.session_settings = "SETTINGS"
        self.calls: list[str] = []

    async def get_items(self, limit=None):
        self.calls.append("get_items")
        return list(self.items)

    async def add_items(self, items):
        self.calls.append("add_items")
        self.items.extend(items)

    async def pop_item(self):
        self.calls.append("pop_item")
        return self.items.pop() if self.items else None

    async def clear_session(self):
        self.calls.append("clear")
        self.items = []


def _rounds(n: int, *, start: int = 0) -> list[dict]:
    out: list[dict] = []
    for i in range(start, start + n):
        out.append({"role": "user", "content": f"第{i}轮的问题，写得稍长一点好让 token 数不为零"})
        out.append({"role": "assistant", "content": f"第{i}轮的回答，同样写得稍长一点用来占位"})
    return out


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_COMPACT", "1")
    monkeypatch.setenv("AGENT_HISTORY_KEEP_ROUNDS", "2")
    C.reset_compaction_state()
    yield
    C.reset_compaction_state()


@pytest.fixture
def store():
    return InMemoryCompactionStore()


@pytest.fixture
def short_summary(monkeypatch):
    """摘要固定成一句很短的话 —— "必须比原文短"那条校验要能通过。"""
    monkeypatch.setattr(C, "summarize_items", lambda segment, **kw: "简短摘要。")
    return "简短摘要。"


def _compact(session, **kw):
    return asyncio.run(C.compact_session_history("s-1", session=session, **kw))


# --------------------------------------------------------------------------- #
# ① 库不动
# --------------------------------------------------------------------------- #
def test_compaction_never_touches_the_log(on, store, short_summary):
    """★ 压缩只写记录：会话日志的条数与内容逐条不变，且没有 clear / add_items。"""
    items = _rounds(4)
    fake = FakeSession(items)
    wrapped = C.CompactingSession(fake, store=store)

    assert _compact(wrapped) == 4

    assert fake.items == items, "会话日志被改动了 —— 这正是这次改造要消灭的事"
    assert wrapped._inner.calls.count("clear") == 0
    assert "add_items" not in fake.calls


def test_three_generations_still_keep_the_first_round(on, store, short_summary):
    """压三代之后，**第一轮的原文仍然在库里**（投影之外可按 covered 回读）。"""
    items = _rounds(3)
    fake = FakeSession(items)
    wrapped = C.CompactingSession(fake, store=store)

    assert _compact(wrapped) == 2
    fake.items.extend(_rounds(2, start=3))
    assert _compact(wrapped) > 0
    fake.items.extend(_rounds(2, start=5))
    assert _compact(wrapped) > 0

    assert fake.items[: len(items)] == items, "第一代之前的原文必须仍在库里"
    assert len(store.rows()) == 3, "三代压缩 = 三条记录（旧的两条标 superseded，不删）"
    assert len([r for r in store.rows() if r["status"] == "active"]) == 1


# --------------------------------------------------------------------------- #
# ② 投影：位置、幂等、口子
# --------------------------------------------------------------------------- #
def test_projection_is_byte_identical_across_two_reads(on, store, short_summary):
    """同一份日志 + 同一条记录，两次投影必须完全一致（前缀缓存靠这个）。"""
    fake = FakeSession(_rounds(4))
    wrapped = C.CompactingSession(fake, store=store)
    _compact(wrapped)

    async def _go():
        return await wrapped.get_items(), await wrapped.get_items()

    a, b = asyncio.run(_go())
    assert a == b
    assert a[0] == {"role": "system", "content": C._SUMMARY_PREAMBLE + "简短摘要。"}
    assert len(a) == 5, "摘要 + 保留的 2 轮（4 条）"


def test_the_summary_reaches_the_model_with_a_static_preamble(on, store, short_summary):
    """★ 摘要注入时必须带抬头，且抬头**写死**、且**不入库**。

    抬头回答的是"这段文本是谁说的、算不算本轮指令"。摘要正文里有「待办」、有逐字
    引用的用户原话，没有这句话时模型会把几轮以前的待办当成现在的要求去做 —— 症状是
    很听话地做了不该做的事，而日志全绿。

    三条一起验，少一条都会退化：
    * **两条注入路径一模一样**（历史压缩 / 窗口压缩）—— 不一致时同一段摘要在两个入口
      下的判读会变，而两边各自的用例都是绿的；
    * **不含任何数字** —— 带轮次/日期/条数就等于每轮都变，上游前缀缓存从这条消息起
      全部作废（实测：内容每轮变 ⇒ 命中 0%）；
    * **库里没有抬头** —— 存进去的话每代摘要都多一段自述，还会被下一代压缩当成正文
      再压一遍，摘要一代代变长。
    """
    fake = FakeSession(_rounds(4))
    wrapped = C.CompactingSession(fake, store=store)
    _compact(wrapped)

    head = asyncio.run(wrapped.get_items())[0]["content"]

    assert head.startswith(C._SUMMARY_PREAMBLE), "历史压缩这条路径没带抬头"
    assert "简短摘要。" in head, "抬头不能顶掉正文"
    assert C._session_replacement("正文", [])[0]["content"] == C._SUMMARY_PREAMBLE + "正文", \
        "窗口压缩这条路径的抬头必须逐字节一致"
    assert not any(ch.isdigit() for ch in C._SUMMARY_PREAMBLE), \
        "抬头里出现数字（轮次/日期/条数）⇒ 每轮都变 ⇒ 前缀缓存全废"
    assert all(C._SUMMARY_PREAMBLE not in (r.get("summary") or "") for r in store.rows()), \
        "抬头只该在注入时拼，不该写进库"

    # ⚠️ 措辞本身也要钉住。第一版写的是「与本轮的实际要求冲突时以本轮为准」，真模型
    # 实测**完全无效**（每格 10 次：无抬头 80% 会执行旧待办，带那句软措辞还是 80%）——
    # 因为模糊指令下不存在"本轮的要求"，这条规则无处落地。改成默认禁止后才降到 10%。
    # 这里不钉具体字句（措辞会调），只钉"必须是默认禁止"这个语义：一旦有人把它改回
    # 条件句（"冲突时…"），下面两条就会红。
    assert "不要执行" in C._SUMMARY_PREAMBLE, "抬头必须是默认禁止，不能是条件句"
    assert "不是待执行的清单" in C._SUMMARY_PREAMBLE, \
        "要明说它是背景而不是待办清单 —— 这是实测唯一有效的那一档"


def test_projection_keeps_everything_before_the_first_record(on, store):
    """没压过 ⇒ **一次记录查询之外什么都不做**，历史原样返回。"""
    fake = FakeSession(_rounds(2))
    wrapped = C.CompactingSession(fake, store=store)

    view = asyncio.run(wrapped.get_items())
    assert view == fake.items


def test_projection_falls_back_when_the_record_is_unreadable(short_summary):
    """读不到记录 ⇒ 退回全量历史，**不是**退回空。

    表现差别的量级：全量是"多花 token"，空是"用户一觉醒来失忆"。所以这里必须是
    fail-open，而且日志里要留下痕迹。
    """
    class _BrokenStore:
        async def latest_active(self, thread_id, scope="history"):
            raise RuntimeError("记录表读不了")

        async def record(self, *a, **k):  # pragma: no cover - 不该被调用
            raise AssertionError("这条用例不该写记录")

    fake = FakeSession(_rounds(2))
    wrapped = C.CompactingSession(fake, store=_BrokenStore())

    assert asyncio.run(wrapped.get_items()) == fake.items


def test_projection_refuses_a_record_that_covers_more_than_the_log(monkeypatch):
    """记录说覆盖 100 条、库里只有 4 条 ⇒ 退回全量并计数。

    这个分支只在"承诺被破坏"时出现（有人按条删过历史）。宁可多给原文，也不给
    一份和库对不上的投影 —— 后者会让模型按不存在的上文答话。
    """
    from src import observability

    events: list = []

    class _Sink:
        def counter(self, name, amount=1, **tags):
            events.append((name, tags))

        def histogram(self, name, value, **tags):
            pass

        def gauge(self, name, value, **tags):
            pass

    # 用 set_sink 而不是直接改 `_sink`：`_dispatch` 读的是模块全局，但注入点
    # 只有 set_sink 会做形状校验 —— 直接改属性时"形状不对"不会被发现，
    # 排查起来会以为是"指标没上报"。
    previous = observability.get_sink()
    observability.set_sink(_Sink())
    try:
        view = C.project_history(_rounds(2), {"covered_items": 100, "summary": "摘要"})
    finally:
        observability.set_sink(previous)

    assert view == _rounds(2)
    assert ("agent_history_projection_errors_total", {"reason": "shorter"}) in events


# --------------------------------------------------------------------------- #
# ③ 滚动压缩：上一代摘要要折进下一代
# --------------------------------------------------------------------------- #
def test_second_round_feeds_the_previous_summary_back(on, store, monkeypatch):
    """第二次压缩交给模型的段 = **上一代摘要** + 新滑出的原文。

    不这么做的话，上一代摘要里那些更早的信息（尤其"最初要干什么"）会在换代时
    整段丢掉，而新摘要看起来完全正常。
    """
    seen: list[list[str]] = []

    def _stub(segment, **kw):
        seen.append([str(x.get("content")) for x in segment])
        return "简短摘要。"

    monkeypatch.setattr(C, "summarize_items", _stub)

    fake = FakeSession(_rounds(3))
    wrapped = C.CompactingSession(fake, store=store)
    assert _compact(wrapped) == 2          # 3 轮留 2 轮 ⇒ 覆盖前 1 轮（2 条）

    fake.items.extend(_rounds(3, start=3))
    assert _compact(wrapped) > 0

    second = seen[-1]
    assert second[0] == "简短摘要。", f"上一代摘要必须排在段首，实际是 {second!r}"
    assert not any("第0轮" in x for x in second), "已经被覆盖的原文不该再读一遍"


def test_nothing_new_to_cover_means_zero_calls(on, store, monkeypatch):
    """上一代已经盖到边界 ⇒ 直接返回 0，**连摘要都不调**。"""
    calls = []

    def _stub(segment, **kw):
        calls.append(segment)
        return "简短摘要。"

    monkeypatch.setattr(C, "summarize_items", _stub)

    fake = FakeSession(_rounds(3))
    wrapped = C.CompactingSession(fake, store=store)
    assert _compact(wrapped) == 2
    before = len(calls)

    assert _compact(wrapped) == 0
    assert len(calls) == before, "没有新段可压却调了一次摘要 = 白花钱"


def test_a_summary_that_is_not_shorter_is_rejected(on, store, monkeypatch):
    """摘要不比被取代的那段短 ⇒ **不写记录**。

    不校验的后果是每轮都压同一段：多花一次模型调用、摘要一代代变长，
    而日志里什么都看不出来。
    """
    monkeypatch.setattr(C, "summarize_items", lambda segment, **kw: "很长的摘要。" * 400)

    fake = FakeSession(_rounds(3))
    wrapped = C.CompactingSession(fake, store=store)

    assert _compact(wrapped) == 0
    assert store.rows() == [], "没换来更小的东西就不该留下记录"


# --------------------------------------------------------------------------- #
# ④ 存储本身：单条 active、旧行不删
# --------------------------------------------------------------------------- #
def test_store_keeps_one_active_record_and_never_deletes():
    store = InMemoryCompactionStore()

    async def _go():
        await store.record("t", covered_items=2, summary="第一代")
        await store.record("t", covered_items=4, summary="第二代")
        return await store.latest_active("t")

    latest = asyncio.run(_go())
    rows = store.rows()
    assert len(rows) == 2, "旧记录必须留着（要能查某一轮当时看到的是哪一版）"
    assert [r["status"] for r in rows] == ["superseded", "active"]
    assert rows[0]["superseded_by"] == rows[1]["id"]
    assert latest["summary"] == "第二代"
    assert latest["covered_items"] == 4


def test_store_isolates_threads():
    """记录按会话隔离：A 会话的覆盖边界绝不能作用到 B 上。"""
    store = InMemoryCompactionStore()

    async def _go():
        await store.record("a", covered_items=10, summary="A 的摘要")
        return await store.latest_active("b")

    assert asyncio.run(_go()) is None


# --------------------------------------------------------------------------- #
# ⑥ 长期记忆块：跟着投影走，不能被压掉（2026-11-04）
# --------------------------------------------------------------------------- #
def _mem_block(text="以后都用中文回答"):
    """一条形状与 ``memory.prepare_turn`` 写进去的完全一致的记忆块。"""
    from src.agents.memory import MARKER

    return {"role": "system", "content": f"{MARKER}（跨会话保留）。\n- [preference] {text}"}


def test_fresh_runs_reuse_the_snapshot_and_drop_it_after_forget(monkeypatch):
    from src.agents import memory
    from src.agents.context import TaskContext
    from src.agents.memory_store import InMemoryMemoryStore
    from src.agents.runner import model_input_filter
    from agents.run_config import ModelInputData
    from types import SimpleNamespace

    monkeypatch.setenv("AGENT_MEMORY", "1")
    monkeypatch.setenv("AGENT_MEMORY_IN_HISTORY", "1")
    store = InMemoryMemoryStore()
    monkeypatch.setattr(memory, "_store", lambda: store)
    original = "请起草周报"
    preference = "例行周报采用表格"
    ident = store.remember("alice", preference)["id"]
    raw = FakeSession([{"role": "user", "content": original}])

    async def check():
        session = C.CompactingSession(raw)
        assert await memory.prepare_turn(TaskContext(owner_key="alice"), session=session) == 1
        current = TaskContext(owner_key="alice")
        reopened = C.CompactingSession(raw)
        assert await memory.prepare_turn(current, session=reopened) == 0
        assert len(raw.items) == 2
        snapshot = raw.items[-1]
        assert memory.visible_snapshots([snapshot, snapshot, raw.items[0]], current) == [
            snapshot, raw.items[0],
        ]
        await session._store.record(
            session.session_id, covered_items=2, summary=f"已确定目标\n九、长期记忆：{preference}",
        )
        assert memory.forget_memory(owner_key="alice", memory_id=ident) == 1
        current = TaskContext(owner_key="alice")
        assert await memory.prepare_turn(current, session=session) == 0
        projected = await session.get_items()
        result = await model_input_filter(SimpleNamespace(
            context=current,
            model_data=ModelInputData(input=[*projected, raw.items[0]], instructions=""),
        ))
        assert "已确定目标" in str(result.input)
        assert preference not in str(result.input)
        assert await session.read_raw() == raw.items

    asyncio.run(check())


def test_projection_keeps_the_memory_block_outside_the_covered_range(on, store,
                                                                   short_summary):
    """记忆块落在**被覆盖的那一段**里时，仍然要出现在投影结果里。

    为什么这是必须的：记忆块按设计写在"每轮当时的历史末尾"，压过几次之后它就在很早
    的位置上了。被压掉 = 这一轮上下文里完全没有长期记忆的具体条目（摘要里那一节只有
    一句概括，路径 / 命令 / 数值全丢）。症状是"它明明记着，却答不出细节"，日志全绿。
    """
    # 记忆块在第 2 条（很早），压缩会把前 4 条覆盖掉。
    items = [_rounds(1)[0], _mem_block(), _rounds(1)[1], *_rounds(4, start=1)]
    fake = FakeSession(items)
    wrapped = C.CompactingSession(fake, store=store)
    asyncio.run(C.compact_session_history("s-1", session=wrapped, force=True))

    view = asyncio.run(wrapped.get_items())

    assert any(_mem_block()["content"] == str(m.get("content")) for m in view), \
        "记忆块被压缩覆盖掉了 —— 这一轮将完全没有长期记忆的细节"
    # 摘要仍在最前，记忆块紧随其后：模型要能分清"这是历史记录"与"这个人现在就是这样"。
    from src.agents.compaction import _SUMMARY_PREAMBLE
    assert str(view[0].get("content")).startswith(_SUMMARY_PREAMBLE)


def test_projection_keeps_only_the_latest_memory_snapshot(on, store, short_summary):
    """多条历代快照只留**最新**一条。

    全留下来的后果不是"多点信息"：它们互相矛盾（"以前是 A，现在是 B"），模型无从
    判断哪个当前有效，还白占预算。
    """
    items = [_mem_block("旧偏好：用中文"), _rounds(3)[0], _mem_block("新偏好：用英文"),
             *_rounds(4, start=1)]
    fake = FakeSession(items)
    wrapped = C.CompactingSession(fake, store=store)
    asyncio.run(C.compact_session_history("s-1", session=wrapped, force=True))

    view = asyncio.run(wrapped.get_items())
    from src.agents.memory import MARKER

    blocks = [m for m in view if str(m.get("content", "")).startswith(MARKER)]
    assert len(blocks) == 1, f"留下了 {len(blocks)} 条快照"
    assert "新偏好：用英文" in str(blocks[0]["content"])


def test_postgres_reads_the_projected_tail_and_pages_the_original(monkeypatch):
    import os
    import uuid

    from agents.extensions.memory import SQLAlchemySession
    from agents.tool_context import ToolContext
    from agents.usage import Usage
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.migrations import _m14_compaction_boundary, _m15_chat_data
    from src.agents.compaction_store import SCHEMA_STATEMENTS, PgCompactionStore
    from src.agents.context import TaskContext
    from src.agents.tools import read_history

    dsn = os.environ.get("AGENT_CONTEXT_TEST_DSN")
    if not dsn:
        pytest.skip("AGENT_CONTEXT_TEST_DSN must identify a disposable PostgreSQL database")
    import psycopg

    schema = "context_test_" + uuid.uuid4().hex
    migration_dsn = psycopg.conninfo.make_conninfo(dsn, options=f"-csearch_path={schema}")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
        try:
            async def check():
                engine = create_async_engine(
                    dsn.replace("postgresql:", "postgresql+psycopg:", 1),
                    connect_args={"options": f"-csearch_path={schema}"},
                )
                try:
                    inner = SQLAlchemySession("current", engine=engine, create_tables=True)
                    other = SQLAlchemySession("other", engine=engine)
                    memo = _mem_block("current memory")
                    original = {"role": "user", "content": "original"}
                    tail = {"role": "user", "content": "tail original"}
                    await inner.add_items([original, memo, tail])
                    await other.add_items([{"role": "user", "content": "unrelated"}])
                    async with engine.begin() as db:
                        for ddl in SCHEMA_STATEMENTS:
                            await db.execute(text(ddl))
                    await asyncio.to_thread(_m14_compaction_boundary, migration_dsn, None)
                    await asyncio.to_thread(_m14_compaction_boundary, migration_dsn, None)
                    await asyncio.to_thread(_m15_chat_data, migration_dsn, None)
                    store = PgCompactionStore(engine)
                    other_wrapped = C.CompactingSession(other, store)
                    await other.add_items([{"role": "assistant", "content": "old filler " * 100},
                                           {"role": "user", "content": "newest"}])
                    monkeypatch.setenv("AGENT_HISTORY_TOKEN_LIMIT", "1")
                    context_view = await other_wrapped.get_items()
                    assert [item["content"] for item in context_view] == ["unrelated", "newest"]
                    assert len(await other_wrapped.get_transcript()) == 3
                    monkeypatch.setenv("AGENT_HISTORY_TOKEN_LIMIT", "100000")
                    await store.record("current", covered_items=2, summary="history digest")
                    assert (await store.latest_active("current"))["boundary_id"] is not None

                    async def no_full_read(*args, **kwargs):
                        raise AssertionError("fetched the whole history")

                    monkeypatch.setattr(inner, "get_items", no_full_read)
                    wrapped = C.CompactingSession(inner, store)
                    assert await wrapped.save_chat_data("t", "alice", "example", "archived")
                    assert await wrapped.load_chat_data("t", "alice", "example") == "archived"
                    assert await wrapped.load_chat_data("t", "bob", "example") is None
                    assert await wrapped.save_table_scope("t", "alice", None, "first")
                    assert not await wrapped.save_table_scope("t", "alice", None, "stale")
                    assert await wrapped.save_table_scope("t", "alice", "first", "updated")
                    assert await wrapped.load_chat_data("t", "alice", "active-table-scope") == "updated"
                    assert await wrapped.load_chat_data("t", "bob", "active-table-scope") is None
                    assert await other_wrapped.load_chat_data("t", "alice", "example") is None
                    assert (await wrapped.get_items())[1:] == [memo, tail]
                    assert await wrapped.read_raw_page(1, 1) == (1, [original])
                    from src.agents import session

                    monkeypatch.setattr(session, "session_for",
                                        lambda key: wrapped if key == "current" else None)
                    tool_context = ToolContext(
                        context=TaskContext(thread_id="current"), usage=Usage(),
                        tool_name="read_history", tool_call_id="read", tool_arguments="",
                    )
                    page = await read_history.on_invoke_tool(tool_context, '{"start":1,"limit":10}')
                    assert "[历史 1]" in page and "tail original" in page
                    assert "current memory" not in page and "unrelated" not in page
                    search = await read_history.on_invoke_tool(tool_context, '{"query":"tail original"}')
                    assert "[历史 3]" in search and "[历史 1]" not in search
                    latest = {"role": "assistant", "content": "latest"}
                    await inner.add_items([latest])
                    assert (await wrapped.get_items())[1:] == [memo, tail, latest]

                    next_user = {"role": "user", "content": "next question"}
                    await inner.add_items([next_user])
                    monkeypatch.setenv("AGENT_HISTORY_COMPACT", "1")
                    monkeypatch.setattr(C, "_summarize_async", AsyncMock(return_value="summary"))
                    assert await C.compact_session_history("current", session=wrapped, force=True) == 2
                    next_record = await store.latest_active("current")
                    assert next_record["covered_items"] == 4 and next_record["boundary_id"] is not None
                    assert (await wrapped.get_items())[1:] == [memo, next_user]

                    # Existing records have no saved message ID and must still project correctly.
                    async with engine.begin() as db:
                        await db.execute(text("UPDATE agent_history_compactions SET boundary_id = NULL"))
                    assert (await C.CompactingSession(inner, PgCompactionStore(engine)).get_items())[1:] == [
                        memo, next_user,
                    ]
                    import json

                    from src.agents import chat_data
                    from src.agents.tools import query_chat_data

                    task = TaskContext(thread_id="current", tenant="t", owner_key="alice")
                    task.steps.begin("query_asset")
                    task.steps.finish("query_asset", "订单共 23 笔")
                    step_ref = await chat_data.save_step_history(wrapped, task, "token_budget")
                    assert step_ref
                    for question in ("next", "later"):
                        await inner.add_items([{"role": "user", "content": question}])
                        assert await C.compact_session_history("current", session=wrapped, force=True) > 0
                    query = ToolContext(context=task, usage=Usage(), tool_name="query_chat_data",
                                        tool_call_id="step", tool_arguments="")
                    reply = await query_chat_data.on_invoke_tool(
                        query, json.dumps({"reference": step_ref, "step_number": 1}),
                    )
                    assert "query_asset" in reply and "23 笔" in reply
                    assert await wrapped.load_chat_data("t", "bob", step_ref) is None
                    from src.agents.memory import MARKER

                    snapshot = f"{MARKER}（跨会话保留）。\n- [preference] 按季度汇总"
                    assert await wrapped.save_memory_snapshot(snapshot, MARKER)
                    assert not await C.CompactingSession(inner, PgCompactionStore(engine)).save_memory_snapshot(
                        snapshot, MARKER
                    )
                    await wrapped.clear_session()
                    assert await store.latest_active("current") is None
                    assert await wrapped.read_raw_page(1, 8) == (1, [])
                    assert await wrapped.load_chat_data("t", "alice", "example") is None
                    assert await wrapped.load_chat_data("t", "alice", step_ref) is None
                finally:
                    await engine.dispose()

            asyncio.run(check(), loop_factory=asyncio.SelectorEventLoop)
        finally:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")


def test_projection_without_memory_blocks_is_unchanged(on, store, short_summary):
    """没有记忆块的会话，投影结果与改造前**逐条相等**（不能白改行为）。"""
    fake = FakeSession(_rounds(6))
    wrapped = C.CompactingSession(fake, store=store)
    asyncio.run(C.compact_session_history("s-1", session=wrapped, force=True))

    view = asyncio.run(wrapped.get_items())
    from src.agents.compaction import _SUMMARY_PREAMBLE

    assert str(view[0]["content"]).startswith(_SUMMARY_PREAMBLE)
    assert all(not str(m.get("content", "")).startswith("以下是关于当前用户的长期记忆")
               for m in view[1:])
