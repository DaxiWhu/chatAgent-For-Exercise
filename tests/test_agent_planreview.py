"""计划修订审批闸（``planreview``）。

用户口径（2026-12-05）：计划可以改，但**改剩下的步骤**要有人裁定 —— 执行者不能
单方面把契约改小。这里钉住四件事：

* 只有**实质性**修订才送审（原样重述不值得一次模型调用）；
* 评审只拿到**已经发生的事实**，拿不到执行者的自由叙述作为依据；
* 被拒时计划**逐字节不变**，并且回给模型两条出路；
* 评审不可用/超时/关掉开关 → **放行**，不能让挂掉的评审把任务卡死。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from pathlib import Path

import pytest

from src import observability
from src.agents import plan, planreview, tools
from src.agents.steps import ToolStep, active_plan_step, plan_step_key

SCRATCH = Path(__file__).resolve().parent / "_scratch"

GOOD_STEPS = [
    {"title": "查资料并取证", "expect": "3 条结论，每条带 [1] 形式的出处"},
    {"title": "写成文档落盘", "expect": "var/agent_assets/report.md 写出 1KB 以上"},
]

#: 第 1 步原样保留（已收尾的步必须原样带过去），只改第 2 步。
REVISED = [
    GOOD_STEPS[0],
    {"title": "改成交互式网页", "expect": "var/agent_assets/report.html 能打开"},
]


class _Sink:
    def __init__(self) -> None:
        self.counters: list[tuple[str, dict]] = []

    def counter(self, name: str, amount: int = 1, **labels) -> None:
        self.counters.append((name, dict(labels, amount=amount)))

    def histogram(self, name: str, value: float, **labels) -> None:
        pass

    def gauge(self, name: str, value: float, **labels) -> None:
        pass

    def values(self, name: str) -> list[dict]:
        return [labels for n, labels in self.counters if n == name]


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
    path = SCRATCH / f"pr-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True, exist_ok=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture()
def state(scratch):
    from tests._agents_testkit import make_ctx

    return make_ctx(scratch)


@pytest.fixture(autouse=True)
def _fresh_gate(monkeypatch):
    """每条用例都从"默认开、没有缓存客户端"开始。"""
    monkeypatch.delenv("AGENT_PLAN_REVIEW", raising=False)
    planreview._reset_for_tests()
    yield
    planreview._reset_for_tests()


def _call(name: str, ctx, arguments: dict) -> str:
    """按模型调用的方式真的走一次工具（含 ``_isolated`` 与步骤清单）。"""
    from agents.tool_context import ToolContext
    from agents.usage import Usage

    tool = getattr(tools, name)
    payload = json.dumps(arguments, ensure_ascii=False)
    tool_ctx = ToolContext(
        context=ctx,
        usage=Usage(),
        tool_name=name,
        tool_call_id="c1",
        tool_arguments=payload,
    )
    return asyncio.run(tool.on_invoke_tool(tool_ctx, payload))


def _ok_action(ctx, name: str = "kb_search") -> None:
    ctx.steps.steps.append(
        ToolStep(seq=len(ctx.steps.steps) + 1, tool=name, status="ok", settled=True,
                 plan_key=plan_step_key(active_plan_step(ctx)))
    )


def _reviewer(monkeypatch, payload=None):
    """把评审换成"返回固定结论"，并返回收集到的证据（每条一次）。"""
    seen: list[str] = []

    def fake(evidence, *, on_usage=None):
        seen.append(evidence)
        return payload

    monkeypatch.setattr(planreview, "_review_sync", fake)
    return seen


def _started(state) -> None:
    """写一份计划，并把第 1 步真的做完（修订只允许发生在"剩下的步骤"上）。"""
    _call("update_plan", state, {"steps": GOOD_STEPS})
    _ok_action(state)
    _call("finish_step", state, {"step_id": "1", "status": "done", "result": "见 var/a.md"})


# --------------------------------------------------------------------------- #
# 实质性变更判定（确定性，不调模型）
# --------------------------------------------------------------------------- #
def test_restating_the_same_plan_is_not_a_change():
    base = plan.build(GOOD_STEPS)
    assert planreview.material(base, plan.build(GOOD_STEPS)) is False


def test_a_different_expectation_is_a_change_even_with_the_same_title():
    base = plan.build(GOOD_STEPS)
    weaker = plan.build([{**GOOD_STEPS[0], "expect": "说明差异（3 条）"}] + GOOD_STEPS[1:])
    assert planreview.material(base, weaker) is True


def test_reordering_or_dropping_a_pending_step_is_a_change():
    base = plan.build(GOOD_STEPS)
    assert planreview.material(base, plan.build(list(reversed(GOOD_STEPS)))) is True
    assert planreview.material(base, plan.build(GOOD_STEPS[:1])) is True


def test_a_settled_step_does_not_make_the_rest_look_changed():
    existing = plan.build(GOOD_STEPS)
    plan.mark(existing, "1", "done", "见 var/a.md", ok_actions=1)
    proposed = plan.build([GOOD_STEPS[0], *GOOD_STEPS[1:]])
    plan.mark(proposed, "1", "done", "见 var/a.md", ok_actions=1)
    assert planreview.material(existing, proposed) is False


# --------------------------------------------------------------------------- #
# 证据：给评审看什么
# --------------------------------------------------------------------------- #
def test_the_evidence_puts_the_facts_before_the_proposal():
    existing = plan.build(GOOD_STEPS)
    plan.mark(existing, "1", "done", "见 var/a.md", ok_actions=1)
    taken = planreview.compose_evidence(
        goal="把限流方案讲清楚",
        existing=existing,
        proposed=plan.build(REVISED),
        reason="第 2 步 blocked：知识库里没有 2026 年的条款",
        revisions=1,
        denied=0,
        actions=[
            ToolStep(seq=1, tool="kb_search", status="failed", reason="error", detail="超时"),
            ToolStep(seq=2, tool="research", status="ok", detail="ok"),
        ],
    )
    # 事实在前、申请在后：先看目标与已发生的事，再看执行者想怎么改。
    assert taken.index("原始目标：把限流方案讲清楚") < taken.index("它申请改成")
    assert "✓ 1. 查资料并取证 —— 结果：见 var/a.md" in taken
    assert "失败的动作" in taken and "kb_search（error）：超时" in taken
    assert "最近的动作顺序：kb_search → research" in taken
    assert "申请理由（执行者自述，可能与上面的流水不符）" in taken
    assert "第 2 步 blocked" in taken
    assert "新 2. 改成交互式网页" in taken


def test_the_evidence_says_so_when_there_is_no_goal():
    taken = planreview.compose_evidence(
        goal="",
        existing=plan.build(GOOD_STEPS),
        proposed=plan.build(REVISED),
        reason="换一条路",
    )
    assert "（没有写目标）" in taken


# --------------------------------------------------------------------------- #
# 开关
# --------------------------------------------------------------------------- #
def test_the_gate_is_on_by_default_and_off_only_for_known_words(monkeypatch):
    assert planreview.enabled() is True
    monkeypatch.setenv("AGENT_PLAN_REVIEW", "off")
    assert planreview.enabled() is False
    monkeypatch.setenv("AGENT_PLAN_REVIEW", "maybe")
    assert planreview.enabled() is True


def test_turning_the_gate_off_never_calls_the_reviewer(monkeypatch, state, sink):
    _started(state)
    seen = _reviewer(monkeypatch, {"allow": False, "reason": "不该走到这里"})
    monkeypatch.setenv("AGENT_PLAN_REVIEW", "off")

    text = _call("update_plan", state, {"steps": REVISED, "reason": "第 2 步 blocked：没有条款"})

    assert seen == []
    assert "计划已记录" in text
    assert [s.title for s in state.plan.unfinished()] == ["改成交互式网页"]


# --------------------------------------------------------------------------- #
# 首次声明计划：不送审
# --------------------------------------------------------------------------- #
def test_the_first_plan_is_never_reviewed(monkeypatch, state):
    seen = _reviewer(monkeypatch, {"allow": False, "reason": "不该走到这里"})
    text = _call("update_plan", state, {"steps": GOOD_STEPS})
    assert seen == []
    assert "计划已记录" in text
    assert state.plan is not None and len(state.plan.steps) == 2


# --------------------------------------------------------------------------- #
# 拒绝：计划逐字节不变 + 两条出路
# --------------------------------------------------------------------------- #
def test_a_denied_revision_leaves_the_plan_byte_for_byte_unchanged(monkeypatch, state, sink):
    _started(state)
    before = state.plan.as_dict()
    _reviewer(
        monkeypatch,
        {"allow": False, "reason": "新路不再产出可核对的文档", "problem": "goal_gap"},
    )

    text = _call("update_plan", state, {"steps": REVISED, "reason": "第 2 步 blocked：没有条款"})

    assert state.plan.as_dict() == before
    assert "计划修订被拒（goal_gap）" in text
    assert "新路不再产出可核对的文档" in text
    assert "两条出路" in text and "blocked" in text
    assert [c["reason"] for c in sink.values("agent_plan_revision_denied_total")] == ["goal_gap"]


def test_a_denial_does_not_burn_the_revision_quota(monkeypatch, state):
    _started(state)
    _reviewer(monkeypatch, {"allow": False, "reason": "不行", "problem": "other"})
    _call("update_plan", state, {"steps": REVISED, "reason": "第 2 步 blocked：没有条款"})
    assert state.plan_review.revisions == 0
    assert state.plan_review.denied == 1


def test_an_unknown_problem_is_reported_as_other(monkeypatch, state, sink):
    _started(state)
    _reviewer(monkeypatch, {"allow": False, "reason": "不行", "problem": "weird"})
    _call("update_plan", state, {"steps": REVISED, "reason": "第 2 步 blocked：没有条款"})
    assert [c["reason"] for c in sink.values("agent_plan_revision_denied_total")] == ["other"]


# --------------------------------------------------------------------------- #
# 放行
# --------------------------------------------------------------------------- #
def test_an_approved_revision_replaces_the_rest_of_the_plan(monkeypatch, state, sink):
    _started(state)
    _reviewer(monkeypatch, {"allow": True, "reason": "仍在为同一目标服务"})

    text = _call("update_plan", state, {"steps": REVISED, "reason": "第 2 步 blocked：没有条款"})

    assert "计划已记录" in text
    assert [s.title for s in state.plan.unfinished()] == ["改成交互式网页"]
    assert state.plan.revision == 3  # 声明 1 + finish_step 1 + 这次修订 1
    assert state.plan_review.revisions == 1
    assert [c["decision"] for c in sink.values("agent_plan_revision_total")] == ["allow"]


def test_a_missing_reviewer_lets_the_change_through(monkeypatch, state, sink):
    _started(state)
    _reviewer(monkeypatch, None)

    text = _call("update_plan", state, {"steps": REVISED, "reason": "第 2 步 blocked：没有条款"})

    assert "计划已记录" in text
    assert [s.title for s in state.plan.unfinished()] == ["改成交互式网页"]
    assert [c["result"] for c in sink.values("agent_plan_review_total")] == ["unverified"]


def test_a_reviewer_failure_is_recorded_and_treated_as_unavailable(monkeypatch, state, sink):
    _started(state)

    def fail(evidence, *, on_usage=None):
        planreview._note_failure(TimeoutError("评审太慢"))
        return None

    monkeypatch.setattr(planreview, "_review_sync", fail)
    text = _call("update_plan", state, {"steps": REVISED, "reason": "第 2 步 blocked：没有条款"})

    assert "计划已记录" in text
    assert [c["kind"] for c in sink.values("agent_plan_review_error_total")] == ["TimeoutError"]
    assert [c["result"] for c in sink.values("agent_plan_review_total")] == ["unverified"]


def test_the_reviewer_output_is_parsed_leniently():
    assert planreview._parse('好的，我的判断是 {"allow": false, "reason": "不行"}') ["allow"] is False
    assert planreview._parse("不是 JSON") is None
    assert planreview._parse('{"reason": "缺 allow"}') is None
    assert planreview._parse("") is None


# --------------------------------------------------------------------------- #
# 上限与预检
# --------------------------------------------------------------------------- #
def test_two_denials_in_a_row_let_the_next_revision_through(monkeypatch, state, sink):
    _started(state)
    _reviewer(monkeypatch, {"allow": False, "reason": "不行", "problem": "other"})
    first = [GOOD_STEPS[0], {"title": "改法甲路线图", "expect": "var/a.md 写出"}]
    second = [GOOD_STEPS[0], {"title": "改法乙路线图", "expect": "var/b.md 写出"}]
    third = [GOOD_STEPS[0], {"title": "改法丙路线图", "expect": "var/c.md 写出"}]

    _call("update_plan", state, {"steps": first, "reason": "第 2 步 blocked：没有条款"})
    _call("update_plan", state, {"steps": second, "reason": "第 2 步 blocked：没有条款"})
    text = _call("update_plan", state, {"steps": third, "reason": "第 2 步 blocked：没有条款"})

    assert "计划已记录" in text
    assert [s.title for s in state.plan.unfinished()] == ["改法丙路线图"]
    assert [c["result"] for c in sink.values("agent_plan_review_total")] == ["deny", "deny", "forced"]
    assert state.plan_review.denied == 0


def test_the_sixth_revision_is_refused_without_asking_the_reviewer(monkeypatch, state, sink):
    _started(state)
    seen = _reviewer(monkeypatch, {"allow": True, "reason": "可以"})

    for index in range(planreview.MAX_REVISIONS):
        _call(
            "update_plan",
            state,
            {
                "steps": [GOOD_STEPS[0], {"title": f"改法路线第{index}版", "expect": f"var/{index}.md 写出"}],
                "reason": "第 2 步 blocked：没有条款",
            },
        )
    text = _call(
        "update_plan",
        state,
        {
            "steps": [GOOD_STEPS[0], {"title": "改法路线最后一版", "expect": "var/z.md 写出"}],
            "reason": "第 2 步 blocked：没有条款",
        },
    )

    assert len(seen) == planreview.MAX_REVISIONS
    assert "上限" in text
    assert [c["reason"] for c in sink.values("agent_plan_rejected_total")] == ["too_many_revisions"]


def test_a_revision_without_a_reason_never_reaches_the_reviewer(monkeypatch, state, sink):
    _started(state)
    seen = _reviewer(monkeypatch, {"allow": True, "reason": "可以"})

    text = _call("update_plan", state, {"steps": REVISED})

    assert seen == []
    assert "必须说明" in text
    assert [c["reason"] for c in sink.values("agent_plan_rejected_total")] == ["no_reason"]


def test_restating_the_same_plan_costs_nothing(monkeypatch, state):
    _started(state)
    seen = _reviewer(monkeypatch, {"allow": True, "reason": "可以"})

    text = _call(
        "update_plan",
        state,
        {"steps": [{"title": s.title, "expect": s.expect} for s in state.plan.steps]},
    )

    assert seen == []
    assert "计划没有变化" in text
    assert state.plan.revision == 2  # 声明 1 + finish_step 1；原样重述不再前进
