import asyncio
import json

from src.agents import delivery_check, table_scope, taskswitch
from src.agents.context import TaskContext


class StoredScope:
    def __init__(self):
        self.body = None

    async def load_chat_data(self, tenant, owner, reference):
        return self.body

    async def save_table_scope(self, tenant, owner, expected, body):
        assert self.body == expected
        self.body = body
        return True


def test_complete_source_paths_are_preserved(monkeypatch):
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", ".")
    context = TaskContext(goal='统计 reports/sales.csv 和 “数据/销售 汇总.xlsx” 的合计')
    assert delivery_check.requested_sources(context.goal) == {"reports/sales.csv", "数据/销售 汇总.xlsx"}
    context.queried_sources.update({"other/sales.csv", "数据/销售 汇总.xlsx"})
    assert delivery_check.issue(context, check_plan=False)[0] == "missing_source"
    context.queried_sources.add("reports/sales.csv")
    assert delivery_check.issue(context, check_plan=False) is None


def test_ambiguous_sources_request_clarification(monkeypatch):
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", ".")
    state = StoredScope()

    async def check():
        await table_scope.apply(state, TaskContext(), "统计 a.csv 和 b.csv", switched=False)
        follow_up = TaskContext()
        assert await table_scope.apply(state, follow_up, "那张表按门店分组", switched=False)
        assert not follow_up.required_table_sources
        assert "哪张表" in follow_up.table_scope_question

    asyncio.run(check())


def test_scope_carries_the_source_but_applies_new_quarter(monkeypatch):
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", ".")
    state = StoredScope()

    async def check():
        await table_scope.apply(state, TaskContext(), "统计 reports/sales.csv 第一季度合计", switched=False)
        corrected = TaskContext()
        assert await table_scope.apply(state, corrected, "不是第一季度，按第二季度算", switched=False)
        assert corrected.required_table_sources == {"reports/sales.csv"}
        assert json.loads(state.body)["quarter"] == 2
        grouped = TaskContext()
        assert await table_scope.apply(state, grouped, "按门店分组", switched=True)
        assert '"quarter": 2' in grouped.table_scope_note
        await table_scope.apply(state, TaskContext(), "按本月重新算合计", switched=False)
        assert json.loads(state.body)["quarter"] is None
        await table_scope.apply(state, TaskContext(), "另外，帮我写封周报", switched=False)
        assert json.loads(state.body) == {}

    asyncio.run(check())


def test_explicit_switch_and_correction_are_distinguished():
    old = "统计第一季度上海门店销售额"
    assert taskswitch.looks_new("另外，帮我写一封周报", old)
    assert not taskswitch.looks_new("不是第一季度，按第二季度算", old)


def test_a_negated_quarter_without_a_replacement_is_not_carried(monkeypatch):
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", ".")
    state = StoredScope()

    async def check():
        await table_scope.apply(state, TaskContext(), "统计 a.csv 的第一季度合计", switched=False)
        next_turn = TaskContext()
        await table_scope.apply(state, next_turn, "不是第一季度，重新算合计", switched=False)
        assert json.loads(state.body)["quarter"] is None
        assert "第几季度" in next_turn.table_scope_question

    asyncio.run(check())


def test_table_follow_up_uses_saved_source_at_the_runner_entry(tmp_path, monkeypatch):
    from src.agents import runner
    from tests._agents_testkit import FakeSession, ScriptedModel, call, make_ctx, say

    class ScopeSession(FakeSession, StoredScope):
        def __init__(self):
            FakeSession.__init__(self, "sales")
            StoredScope.__init__(self)

    async def no_hint(*args):
        return ""

    session = ScopeSession()
    monkeypatch.setattr(runner, "session_for", lambda _: session)
    monkeypatch.setattr(taskswitch, "note_for", no_hint)
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path))
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "sales.csv").write_text("quarter,n\n1,1\n2,2\n", encoding="utf-8")
    (tmp_path / "sales.csv").write_text("n\n999\n", encoding="utf-8")
    model = ScriptedModel([
        call("query_asset", {"path": "reports/sales.csv", "op": "stats", "column": "n"}, "first"),
        say("第一轮"),
        call("query_asset", {"path": "sales.csv", "op": "stats", "column": "n"}, "wrong"),
        say("错误源表的数值"),
        call("query_asset", {"path": "reports/sales.csv", "op": "stats", "column": "n"}, "correct"),
        say("使用已确认的表"),
    ])

    async def check():
        first = await runner.run_agent(runner.ENTRY_AGENT, prompt="统计 reports/sales.csv 第一季度合计",
                                       context=make_ctx(tmp_path), session_id="sales", model=model)
        second = await runner.run_agent(runner.ENTRY_AGENT, prompt="不是第一季度，按第二季度算",
                                        context=make_ctx(tmp_path), session_id="sales", model=model)
        assert first.answer == "第一轮"
        assert second.answer == "使用已确认的表"
        assert "缺少指定源表" in str(model.calls[4].input)
        assert '"quarter": 2' in str(model.calls[2].input)

    asyncio.run(check())
