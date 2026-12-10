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
        assert grouped.required_table_group == "门店"
        assert json.loads(state.body)["evidence"]["grouping"] == "按门店分组"
        await table_scope.apply(state, TaskContext(), "按本月重新算合计", switched=False)
        assert json.loads(state.body)["quarter"] is None
        await table_scope.apply(state, TaskContext(), "另外，帮我写封周报", switched=False)
        assert json.loads(state.body) == {}

    asyncio.run(check())


def test_result_is_reformatted_only_while_source_version_matches(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(tmp_path))
    source = tmp_path / "sales.csv"
    source.write_text("quarter,n\n1,42\n", encoding="utf-8")
    state = StoredScope()

    async def check():
        ctx = TaskContext()
        await table_scope.apply(state, ctx, "统计 sales.csv 第一季度合计", switched=False)
        ctx.scoped_totals.add("42")
        ctx.table_source_versions["sales.csv"] = table_scope.source_version(source)
        await table_scope.remember_result(state, ctx)
        assert "| 合计 | 42 |" in await table_scope.reformat(state, ctx, "把上次结果改成表格")
        source.write_text("quarter,n\n1,600\n", encoding="utf-8")
        assert "重新核对" in await table_scope.reformat(state, ctx, "把上次结果改成表格")
        monkeypatch.setattr(table_scope, "_SCOPE_MAX_AGE", -1)
        stale = TaskContext()
        assert await table_scope.apply(state, stale, "按门店分组", switched=False)
        assert "超过一天" in stale.table_scope_question

    asyncio.run(check())


def test_explicit_switch_and_correction_are_distinguished():
    old = "统计第一季度上海门店销售额"
    assert taskswitch.looks_new("另外，帮我写一封周报", old)
    assert not taskswitch.looks_new("不是第一季度，按第二季度算", old)


def test_group_requires_actual_grouping_evidence():
    result = "store | total\nEast | 23\n（命中 1 行）"
    assert not delivery_check.grouped_result("门店", "stats", {"column": "amount"}, result)
    assert not delivery_check.grouped_result("门店", "sql", {"sql": "select store, total from data"}, result)
    assert delivery_check.grouped_result("门店", "sql", {
        "sql": "select store, sum(amount) from data group by store",
    }, result)
    assert delivery_check.grouped_result("门店", "group", {"by": "store"}, result)


def test_draft_follow_up_verifies_confirmed_version(tmp_path):
    from src.agents import draft_scope

    class DraftSession(StoredScope):
        async def save_task_scope(self, tenant, owner, reference, expected, body):
            return await self.save_table_scope(tenant, owner, expected, body)

    draft = tmp_path / "draft-v2.txt"
    draft.write_text("已交付稿", encoding="utf-8")
    session = DraftSession()
    context = TaskContext(asset_dir=tmp_path, goal="保存为 draft-v2.txt", written_text_assets={draft})

    async def check():
        await draft_scope.remember(session, context)
        await draft_scope.prepare(session, context, "继续润色上一版")
        assert any("draft-v2.txt" in note for note in context.turn_context_notes)
        draft.write_text("另一个人改过", encoding="utf-8")
        assert "哪个版本" in await draft_scope.prepare(session, context, "继续润色上一版")

    asyncio.run(check())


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
