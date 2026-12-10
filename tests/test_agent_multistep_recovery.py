from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from src.agents import budget, chat_data, delivery_check, fallback, plan, planreview, reflection, toolpool
from src.agents.context import TaskContext
from src.agents.steps import ToolContractError, check_plan_attempt, plan_step_key


def test_finished_step_reopens_only_when_its_evidence_is_invalidated():
    task = plan.build([
        {"title": "查询订单表并合计", "expect": "得出 1 个汇总数字"},
        {"title": "保存统计结果文件", "expect": "落盘 report.txt"},
    ])
    step = plan.mark(task, "1", "done", "订单合计 42", ok_actions=1)
    step.evidence_actions = [3]
    with pytest.raises(plan.PlanRejected, match="已验收证据"):
        plan.mark(task, "1", "doing")
    task.invalidate({2}, after=8, reason="无关动作失效")
    assert step.status == "done"
    task.invalidate({3}, after=8, reason="用户修改季度")
    assert step.status == "pending"
    assert step.evidence_after == 8
    restored = plan.restore(task.as_dict())
    assert restored.get("1").invalidated[0]["actions"] == [3]


def test_query_without_plan_stops_repeating_the_same_result(monkeypatch):
    monkeypatch.setenv("AGENT_TOOL_STEPS", "1")
    monkeypatch.setenv("AGENT_TOOL_FAIL_LIMIT", "3")
    context = TaskContext()
    for i in range(3):
        cid = f"old{i}"
        context.steps.note_calls([("query_asset", '{"path":"orders.csv"}', cid)])
        context.steps.begin("query_asset")
        check_plan_attempt(context, "query_asset", cid)
        context.steps.finish("query_asset", "合计 42")
    context.steps.note_calls([("query_asset", '{"path":"orders.csv"}', "repeat")])
    context.steps.begin("query_asset")
    with pytest.raises(ToolContractError, match="没有取得新证据"):
        check_plan_attempt(context, "query_asset", "repeat")
    context.steps.note_calls([("query_asset", '{"path":"customers.csv"}', "new")])
    context.steps.begin("query_asset")
    check_plan_attempt(context, "query_asset", "new")

def _planned():
    context = TaskContext()
    context.plan = plan.Plan([
        plan.Step("1", "核实订单", "取得订单总数", status="doing"),
        plan.Step("2", "核实客户", "取得客户数量"),
    ])
    return context


def test_plan_retry_limit_applies_across_tools(monkeypatch):
    monkeypatch.setenv("AGENT_TOOL_STEPS", "1")
    context = _planned()
    current = context.plan.steps[0]
    for tool in ("kb_search", "query_asset", "query_chat_data"):
        check_plan_attempt(context, tool)
        context.steps.begin(tool, plan_step_key(current))
        context.steps.fail(tool, ValueError("no data"))
    with pytest.raises(ToolContractError, match="第 1 步"):
        check_plan_attempt(context, "query_tables")
    current.status = "blocked"
    check_plan_attempt(context, "query_tables")


def test_changing_a_read_only_call_without_new_rows_stops(monkeypatch):
    monkeypatch.setenv("AGENT_TOOL_STEPS", "1")
    context = _planned()
    key = plan_step_key(context.plan.steps[0])
    for body in ("第一批", "第一批", "第二批", "第二批"):
        check_plan_attempt(context, "query_asset")
        context.steps.begin("query_asset", key)
        context.steps.finish("query_asset", body)
    check_plan_attempt(context, "query_asset")
    context.steps.begin("query_asset", key)
    context.steps.finish("query_asset", "第二批")
    with pytest.raises(ToolContractError, match="达到尝试上限"):
        check_plan_attempt(context, "query_asset")


def test_explicit_source_needs_query_evidence(monkeypatch):
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", ".")
    context = _planned()
    context.goal = "请统计 订单.csv 的总金额"
    assert delivery_check.issue(context, check_plan=False)[0] == "missing_source"
    context.queried_sources.add("其他.csv")
    assert delivery_check.issue(context, check_plan=False)[0] == "missing_source"
    context.queried_sources.add("订单.csv")
    assert delivery_check.issue(context, check_plan=False) is None
    assert delivery_check.issue(context, check_plan=True)[0] == "incomplete_plan"


def test_recorded_steps_are_returned_on_budget_stop():
    context = _planned()
    context.plan.steps[0].status = "done"
    context.plan.steps[0].result = "订单共 23 笔"
    answer = fallback.recorded_partial(context, "token_budget")
    verdict = fallback.decide(context, exit_reason="token_budget", answer=answer)
    assert "23 笔" in answer
    assert verdict.outcome == "partial"
    assert "核实客户" in verdict.unfinished_text()


def test_request_budget_shares_reservations_and_charges_unknown_usage():
    ledger = budget.RequestBudget(100, 0)
    first, output = ledger.reserve(50, 30)
    assert (first, output) == (80, 30)
    with pytest.raises(budget.AgentStoppedByBudget):
        ledger.reserve(20, 10)
    ledger.settle(first, SimpleNamespace(input_tokens=30, output_tokens=10))
    second, output = ledger.reserve(30, 60)
    assert (second, output) == (60, 30)
    ledger.settle(second, None)
    with pytest.raises(budget.AgentStoppedByBudget):
        ledger.reserve(0, 1)


def test_save_step_history_keeps_number_and_scope(monkeypatch):
    monkeypatch.setenv("AGENT_TOOL_STEPS", "1")
    context = _planned()
    context.tenant = "tenant"
    context.owner_key = "owner"
    context.steps.begin("query_asset")
    context.steps.finish("query_asset", "23 笔")
    stored = {}
    history = []

    async def save(tenant, owner, reference, body):
        stored[(tenant, owner, reference)] = json.loads(body)
        return True

    async def add(items):
        history.extend(items)

    session = SimpleNamespace(save_chat_data=save, add_items=add)
    reference = asyncio.run(chat_data.save_step_history(session, context, "token_budget"))
    assert stored[("tenant", "owner", reference)]["steps"] == [{
        "number": 1, "action": "query_asset", "result": "23 笔", "status": "ok", "reason": "",
    }]
    assert reference in history[0]["content"]


def test_direct_answer_is_checked_before_delivery(monkeypatch):
    monkeypatch.setenv("AGENT_MULTISTEP_GUARD", "1")
    context = _planned()
    context.goal = "比较两套方案"
    monkeypatch.setattr(reflection, "_reflect_sync", lambda evidence, **kwargs: {
        "problem": "off_track",
        "summary": "缺少第二套方案",
    })
    finding = asyncio.run(reflection.final_issue(context, "这是第一套方案。"))
    assert finding == ("off_track_delivery", "答复与任务目标不一致：缺少第二套方案")


def test_direct_answer_cannot_exceed_the_shared_reflection_limit(monkeypatch):
    monkeypatch.setenv("AGENT_MULTISTEP_GUARD", "1")
    monkeypatch.setenv("AGENT_REFLECT_MAX_FIRES", "1")
    context = _planned()
    calls = []
    monkeypatch.setattr(reflection, "_reflect_sync",
                        lambda evidence, **kwargs: calls.append(evidence) or {"problem": "ok"})
    asyncio.run(reflection.final_issue(context, "第一份答复"))
    asyncio.run(reflection.final_issue(context, "第二份答复"))
    assert len(calls) == 1
    assert context.reflection.fired["delivery"] == 1


def test_plan_review_worker_uses_the_shared_request_budget(monkeypatch):
    sent = []
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
        create=lambda **kwargs: sent.append(kwargs),
    )))
    monkeypatch.setattr(planreview, "_client_or_none", lambda: client)
    scope = budget.request_budget.set(budget.RequestBudget(1, 1))
    try:
        assert asyncio.run(toolpool.run_tool_step(planreview._review_sync, "候选计划")) is None
        assert not sent
    finally:
        budget.request_budget.reset(scope)


def test_reordering_search_citations_does_not_create_evidence(monkeypatch):
    monkeypatch.setenv("AGENT_TOOL_STEPS", "1")
    context = _planned()
    key = plan_step_key(context.plan.steps[0])
    for body in ("[7] A\n[8] B", "[8] 已返回\n[7] 已返回", "[7] A\n[8] B"):
        context.steps.begin("kb_search", key)
        context.steps.finish("kb_search", body)
    with pytest.raises(ToolContractError, match="达到尝试上限"):
        check_plan_attempt(context, "kb_search")


def test_identical_rows_on_different_pages_are_new_progress(monkeypatch):
    monkeypatch.setenv("AGENT_TOOL_STEPS", "1")
    context = _planned()
    key = plan_step_key(context.plan.steps[0])
    for offset in (0, 10, 20):
        context.steps.note_calls([("query_asset", json.dumps({"path": "a.csv", "offset": offset}), str(offset))])
        context.steps.begin("query_asset", key)
        context.steps.finish("query_asset", "相同一行")
    check_plan_attempt(context, "query_asset")
