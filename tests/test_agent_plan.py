"""开局显式计划：每一步强绑定一个可核对的结果，防假完成、防跑偏。

要护住的三件事
------------
1. **计划本身立得住**：``expect`` 必须是可核对的东西（数字 / 路径 / 引用片段）；
   写"完成调研"这种等于没写 —— 后面就没法用它判完成。
2. **完成声明要有动作撑着**：一层没动就把五步全标 done，是这套机制最想拦的形态；
   拦的依据只能是"本轮真的发生过动作"这个客观事实（内容对不对判不了）。
3. **计划不是一次性装饰**：它要活到交付（未完成时提醒一次并放行）、活过审批恢复
   （不然模型一回来就"没有计划"，提醒静默失效）、并且不被"打转"判据误伤。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from pathlib import Path

import pytest

from src import observability
from src.agents import approval, plan, policy, toolselect, tools
from src.agents.steps import ToolContractError, ToolStep, active_plan_step, plan_step_key

#: 为什么不用 ``tmp_path``：本机 DSH 沙箱下 pytest 建的临时目录是 ``0o700``，
#: 连创建者自己都列不动（``WinError 5``）。统一在仓库内的 ``tests/_scratch/`` 下建。
SCRATCH = Path(__file__).resolve().parent / "_scratch"

GOOD_STEPS = [
    {"title": "查资料并取证", "expect": "3 条结论，每条带 [1] 形式的出处"},
    {"title": "写成文档落盘", "expect": "var/agent_assets/report.md 写出 1KB 以上"},
]


@pytest.fixture(autouse=True)
def _plan_review_off(monkeypatch):
    """这个文件测的是计划本身；修订审批闸在 ``test_agent_planreview.py`` 里测。

    关掉它只影响"要不要送审"，不影响 ``reason`` 必填与四道机械校验。
    """
    monkeypatch.setenv("AGENT_PLAN_REVIEW", "off")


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
    path = SCRATCH / f"pl-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True, exist_ok=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture()
def state(scratch):
    from tests._agents_testkit import make_ctx

    return make_ctx(scratch)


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
    """往步骤清单里补一条"这个动作真的成功了"。"""
    ctx.steps.steps.append(
        ToolStep(seq=len(ctx.steps.steps) + 1, tool=name, status="ok", settled=True,
                 plan_key=plan_step_key(active_plan_step(ctx)))
    )


# --------------------------------------------------------------------------- #
# 计划本身立得住
# --------------------------------------------------------------------------- #
def test_a_plan_gets_sequential_ids_and_starts_pending():
    made = plan.build(GOOD_STEPS)
    assert [s.id for s in made.steps] == ["1", "2"]
    assert [s.status for s in made.steps] == ["pending", "pending"]


def test_an_empty_plan_is_refused():
    with pytest.raises(plan.PlanRejected) as caught:
        plan.build([])
    assert caught.value.reason == "empty"


def test_too_many_steps_are_refused():
    """步数一多，「结果」就会退化成一句话 —— 上限是这条机制能不能守住的边界。"""
    with pytest.raises(plan.PlanRejected) as caught:
        plan.build([
            {"title": f"第 {i} 项工作内容", "expect": "产出 1 份文件 a.md"}
            for i in range(plan.MAX_STEPS + 1)
        ])
    assert caught.value.reason == "too_many"


def test_a_short_title_is_refused():
    with pytest.raises(plan.PlanRejected) as caught:
        plan.build([{"title": "做", "expect": "产出 a.md"}])
    assert caught.value.reason == "title"


@pytest.mark.parametrize("expect", ["完成调研", "把这一步做好", "处理完毕并确认无误"])
def test_an_expectation_without_anything_checkable_is_refused(expect):
    """这是"强绑定具体结果"的落点：没有核对物的预期，事后无从判断成没成。"""
    with pytest.raises(plan.PlanRejected) as caught:
        plan.build([{"title": "查资料并取证", "expect": expect}])
    assert caught.value.reason == "expect"


@pytest.mark.parametrize(
    "expect",
    ["3 条结论，每条带 [1] 出处", "var/agent_assets/report.md 写出 1KB 以上", "引用「原文」这一段"],
)
def test_an_expectation_with_a_checkable_artifact_is_accepted(expect):
    assert plan.build([{"title": "查资料并取证", "expect": expect}]).steps[0].expect == expect


# --------------------------------------------------------------------------- #
# 完成声明要有动作撑着
# --------------------------------------------------------------------------- #
def test_marking_the_wrong_step_is_refused():
    made = plan.build(GOOD_STEPS)
    with pytest.raises(plan.PlanRejected) as caught:
        plan.mark(made, "9", "done", "写出 report.md 共 2KB", ok_actions=5)
    assert caught.value.reason == "unknown_step"
    # 被拒时计划**保持原样**
    assert [s.status for s in made.steps] == ["pending", "pending"]


def test_an_unknown_status_is_refused():
    made = plan.build(GOOD_STEPS)
    with pytest.raises(plan.PlanRejected) as caught:
        plan.mark(made, "1", "finished", "写出 report.md 共 2KB", ok_actions=5)
    assert caught.value.reason == "status"


def test_done_without_a_checkable_result_is_refused():
    made = plan.build(GOOD_STEPS)
    with pytest.raises(plan.PlanRejected) as caught:
        plan.mark(made, "1", "done", "已完成", ok_actions=5)
    assert caught.value.reason == "result"


def test_done_without_any_action_this_run_is_refused():
    """零动作的完成声明 —— 这是"假完成"最直接的形态。"""
    made = plan.build(GOOD_STEPS)
    with pytest.raises(plan.PlanRejected) as caught:
        plan.mark(made, "1", "done", "3 条结论，带 [1] 出处", ok_actions=0)
    assert caught.value.reason == "unsupported"
    assert made.steps[0].status == "pending"


def test_the_second_done_needs_a_second_action():
    made = plan.build(GOOD_STEPS)
    plan.mark(made, "1", "done", "3 条结论，带 [1] 出处", ok_actions=1)
    with pytest.raises(plan.PlanRejected) as caught:
        plan.mark(made, "2", "done", "report.md 写出 2KB", ok_actions=1)
    assert caught.value.reason == "unsupported"


def test_done_with_an_action_succeeds_and_bumps_the_revision():
    made = plan.build(GOOD_STEPS)
    before = made.revision
    step = plan.mark(made, "1", "done", "3 条结论，带 [1] 出处", ok_actions=1)
    assert step.status == "done"
    assert made.revision == before + 1
    assert [s.id for s in made.unfinished()] == ["2"]


def test_blocked_does_not_need_an_action_but_does_need_a_reason():
    """做不下去是**说实话**，不该因为它没动作就拒 —— 但必须写清卡在哪。"""
    made = plan.build(GOOD_STEPS)
    with pytest.raises(plan.PlanRejected):
        plan.mark(made, "1", "blocked", "卡住了", ok_actions=0)
    step = plan.mark(made, "1", "blocked", "缺 KB 权限，需要运维开 kb_reader 账号", ok_actions=0)
    assert step.status == "blocked"


def test_doing_needs_no_result():
    made = plan.build(GOOD_STEPS)
    assert plan.mark(made, "1", "doing", "", ok_actions=0).status == "doing"


# --------------------------------------------------------------------------- #
# 工具层：真的接上了
# --------------------------------------------------------------------------- #
def test_the_plan_tool_records_the_plan_and_tells_the_model_what_is_next(state):
    out = _call("update_plan", state, {"steps": GOOD_STEPS})
    assert state.plan is not None
    assert "计划已记录（2 步" in out
    assert "finish_step" in out


def test_finish_step_without_a_plan_says_so(state):
    out = _call("finish_step", state, {"step_id": "1", "status": "done", "result": "a.md 2KB"})
    assert "还没有计划" in out


def test_finish_step_refuses_a_fake_completion_at_the_tool_layer(state):
    _call("update_plan", state, {"steps": GOOD_STEPS})
    out = _call(
        "finish_step", state, {"step_id": "1", "status": "done", "result": "3 条结论，带 [1] 出处"}
    )
    assert "动作" in out
    assert state.plan.steps[0].status == "pending"


def test_finish_step_accepts_a_completion_backed_by_an_action(state):
    _call("update_plan", state, {"steps": GOOD_STEPS})
    _ok_action(state, "kb_search")
    out = _call(
        "finish_step", state, {"step_id": "1", "status": "done", "result": "3 条结论，带 [1] 出处"}
    )
    assert "1/2 已完成" in out
    assert state.plan.steps[0].status == "done"
    assert state.plan.steps[0].evidence_actions == [1]


def test_an_action_from_the_first_step_cannot_complete_the_second(state):
    _call("update_plan", state, {"steps": GOOD_STEPS})
    _ok_action(state, "kb_search")
    _ok_action(state, "list_assets")
    output = _call("finish_step", state, {
        "step_id": "2", "status": "done", "result": "report.md 写出 2KB",
    })
    assert "本步骤的成功工具动作" in output
    assert state.plan.steps[1].status == "pending"


def test_replanning_the_rest_keeps_what_already_happened(state):
    """计划要活到收尾：做到一半发现后面该拆细，可以改 —— 但改不动已经发生的。"""
    _call("update_plan", state, {"steps": GOOD_STEPS})
    _ok_action(state, "kb_search")
    _call("finish_step", state, {"step_id": "1", "status": "done", "result": "3 条结论，带 [1] 出处"})
    before = state.plan.revision
    out = _call(
        "update_plan",
        state,
        {
            "steps": [
                GOOD_STEPS[0],
                {"title": "把数字算清楚并写成正文", "expect": "var/agent_assets/report.md 写出 1KB 以上"},
                {"title": "把正文交付出去", "expect": "用户收到正文，内含 3 条结论"},
            ],
            "reason": "第 2 步 blocked：报告要拆成「算数」和「成文」两段才写得完",
        },
    )
    assert "已收尾的 1 步原样保留" in out
    assert len(state.plan.steps) == 3
    assert state.plan.steps[0].status == "done"
    assert state.plan.steps[0].result == "3 条结论，带 [1] 出处"
    assert state.plan.revision == before + 1
    # 新的一步从 pending 开始，没有被"继承"成完成
    assert state.plan.steps[1].status == "pending"


def test_replanning_before_anything_is_finished_also_bumps_the_revision(state):
    """一步都还没收尾时整份换掉是允许的，但版本号仍要递增（前端靠它判断"变过"）。"""
    _call("update_plan", state, {"steps": GOOD_STEPS})
    before = state.plan.revision
    _call(
        "update_plan",
        state,
        {
            "steps": [{"title": "换个角度重新查一次", "expect": "2 条结论，带 [3] 出处"}],
            "reason": "第 1 步 blocked：这个角度的材料在库里根本没有",
        },
    )
    assert state.plan.revision == before + 1
    assert len(state.plan.steps) == 1
    assert state.plan.steps[0].status == "pending"


def test_dropping_a_finished_step_from_the_replan_is_refused(sink, state):
    """整体重写把已完成的步骤删掉 = 把"做成了什么"抹掉，必须拒。"""
    _call("update_plan", state, {"steps": GOOD_STEPS})
    _ok_action(state, "kb_search")
    _call("finish_step", state, {"step_id": "1", "status": "done", "result": "3 条结论，带 [1] 出处"})
    out = _call(
        "update_plan",
        state,
        {"steps": [{"title": "重新规划：换个方向再查一次", "expect": "3 条新结论，带 [2] 出处"}]},
    )
    assert "不能从计划里删掉" in out
    assert {"reason": "dropped_settled", "amount": 1} in sink.values("agent_plan_rejected_total")
    assert state.plan.steps[0].status == "done"  # 计划保持原样


def test_changing_a_finished_steps_expectation_is_refused(sink, state):
    """改已收尾步骤的 expect = 换一把尺子去量已经量过的东西。"""
    _call("update_plan", state, {"steps": GOOD_STEPS})
    _ok_action(state, "kb_search")
    _call("finish_step", state, {"step_id": "1", "status": "done", "result": "3 条结论，带 [1] 出处"})
    out = _call(
        "update_plan",
        state,
        {
            "steps": [
                {"title": GOOD_STEPS[0]["title"], "expect": "5 条结论，每条带 [1] 出处"},
                GOOD_STEPS[1],
            ]
        },
    )
    assert "expect 不能改" in out
    assert {"reason": "changed_settled", "amount": 1} in sink.values("agent_plan_rejected_total")


def test_reordering_finished_steps_is_refused(sink, state):
    """先后顺序记录着因果，不能为了好看重排。"""
    _call("update_plan", state, {"steps": GOOD_STEPS})
    _ok_action(state, "kb_search")
    _call("finish_step", state, {"step_id": "1", "status": "done", "result": "3 条结论，带 [1] 出处"})
    _ok_action(state, "list_assets")
    _call("finish_step", state, {"step_id": "2", "status": "done", "result": "report.md 写出 2KB"})
    out = _call("update_plan", state, {"steps": [GOOD_STEPS[1], GOOD_STEPS[0]]})
    assert "相对顺序变了" in out
    assert {"reason": "reordered", "amount": 1} in sink.values("agent_plan_rejected_total")


def test_two_steps_with_the_same_title_are_refused_on_a_replan(sink, state):
    """标题是"把已收尾的步骤带过去"的匹配键，重名会让匹配不唯一。"""
    _call("update_plan", state, {"steps": GOOD_STEPS})
    _ok_action(state, "kb_search")
    _call("finish_step", state, {"step_id": "1", "status": "done", "result": "3 条结论，带 [1] 出处"})
    out = _call(
        "update_plan",
        state,
        {
            "steps": [
                GOOD_STEPS[0],
                {"title": "再查一次资料", "expect": "2 条补充结论，带 [2] 出处"},
                {"title": "再查一次资料", "expect": "1 条反向证据，带 [3] 出处"},
            ]
        },
    )
    assert "都叫" in out
    assert {"reason": "duplicate_title", "amount": 1} in sink.values("agent_plan_rejected_total")


def test_closing_the_plan_marks_it_done(sink, state):
    """计划走到头要留一个终点标记：全绿是 done，混着 blocked 是 blocked。"""
    _call("update_plan", state, {"steps": GOOD_STEPS})
    _ok_action(state, "kb_search")
    _call("finish_step", state, {"step_id": "1", "status": "done", "result": "3 条结论，带 [1] 出处"})
    _ok_action(state, "save_text_asset")
    _call("finish_step", state, {"step_id": "2", "status": "done", "result": "report.md 写出 2KB"})
    assert state.plan.closed() is True
    assert {"outcome": "done", "amount": 1} in sink.values("agent_plan_closed_total")


def test_a_plan_closed_with_a_blocked_step_is_not_counted_as_done(sink, state):
    _call("update_plan", state, {"steps": GOOD_STEPS})
    _ok_action(state, "kb_search")
    _call("finish_step", state, {"step_id": "1", "status": "done", "result": "3 条结论，带 [1] 出处"})
    _call(
        "finish_step",
        state,
        {"step_id": "2", "status": "blocked", "result": "缺 KB 写入权限，需要运维开账号；先交付已知部分"},
    )
    assert state.plan.closed() is True
    assert {"outcome": "blocked", "amount": 1} in sink.values("agent_plan_closed_total")
    assert sink.values("agent_plan_closed_total") != [{"outcome": "done", "amount": 1}]


# --------------------------------------------------------------------------- #
# 交付时的完成度：提醒一次、不阻断
# --------------------------------------------------------------------------- #
def test_delivery_with_an_unfinished_plan_nudges_but_keeps_the_text(sink, state):
    state.plan = plan.build(GOOD_STEPS)
    out = _call("deliver", state, {"content": "这是正文。"})
    assert "还有 2 步没收尾" in out
    # 提醒不能变成"用户什么都没收到"
    assert state.delivered["delivery"] == "这是正文。"
    assert sink.values("agent_plan_unfinished_delivery_total")


def test_delivery_with_every_step_settled_is_unchanged(state):
    state.plan = plan.build(GOOD_STEPS)
    _ok_action(state, "kb_search")
    _ok_action(state, "save_text_asset")
    plan.mark(state.plan, "1", "done", "3 条结论，带 [1] 出处", ok_actions=2)
    plan.mark(state.plan, "2", "done", "report.md 写出 2KB", ok_actions=2)
    assert _call("deliver", state, {"content": "这是正文。"}) == "已交付。"


def test_delivery_without_a_plan_is_unchanged(state):
    """短任务本来就不必规划：没有计划是正常状态，不能被当成"缺步骤"。"""
    assert _call("deliver", state, {"content": "这是正文。"}) == "已交付。"


# --------------------------------------------------------------------------- #
# 与既有机制的接缝
# --------------------------------------------------------------------------- #
def test_both_tools_are_allowlisted_and_never_pruned():
    """未登记 ⇒ 调用被判未声明；被裁剪 ⇒ 模型照着计划做事却没有更新它的手段。"""
    policy.check("update_plan")
    policy.check("finish_step")
    kept = toolselect.keep()
    assert "update_plan" in kept and "finish_step" in kept


def test_bookkeeping_does_not_look_like_spinning(sink):
    """``update_plan → finish_step → update_plan`` 是正常推进，不是"在原地打转"。

    走**真实**的 ``note_calls → begin → finish``（而不是手搭 ``ToolStep``）：
    判据有三处，手搭只能覆盖其中两处（``repeat_counts`` / ``tail_cycle``），
    ``_settle`` 里那次播报才是真正会打到指标上的那一处。
    """
    from src.agents.steps import StepLog

    log = StepLog()
    names = ["update_plan", "finish_step", "update_plan", "finish_step"]
    log.note_calls([(n, '{"step_id": "1"}', f"c{i}") for i, n in enumerate(names)])
    for name in names:
        log.begin(name)
        log.finish(name, "ok")

    assert log.repeat_counts() == {}
    assert log.tail_cycle() == (0, 0)
    assert sink.values("agent_action_repeats_total") == []
    assert sink.values("agent_action_oscillation_total") == []


def test_the_plan_survives_an_approval_snapshot(state):
    state.plan = plan.build(GOOD_STEPS)
    state.plan.steps[0].status = "done"
    payload = approval._context_payload(state)
    assert payload["plan"]["steps"][0]["status"] == "done"
    snapshot = json.dumps({"context": {"context": payload}}, ensure_ascii=False)
    carried = approval.carried_plan(snapshot)
    assert carried["steps"][0]["title"] == GOOD_STEPS[0]["title"]


def test_restoring_junk_yields_no_plan_instead_of_raising():
    """旧现场 / 坏快照只该退化成"没有计划"，不能把恢复打挂。"""
    assert plan.restore(None) is None
    assert plan.restore({"steps": "nope"}) is None
    assert plan.restore({"steps": [{"title": ""}]}) is None
    assert approval.carried_plan("not json") is None
    assert approval.carried_plan(json.dumps({"context": {}})) is None


def test_the_round_trip_keeps_status_and_revision():
    made = plan.build(GOOD_STEPS)
    made.marked = None  # 不存在的属性不参与序列化，这里只是说明 as_dict 的字段是白名单
    plan.mark(made, "1", "blocked", "缺 KB 权限，需要运维开 kb_reader 账号", ok_actions=0)
    back = plan.restore(made.as_dict())
    assert back is not None
    assert back.revision == made.revision
    assert [s.status for s in back.steps] == ["blocked", "pending"]
    assert back.steps[0].result == "缺 KB 权限，需要运维开 kb_reader 账号"

def test_the_fallback_lists_the_plan_steps_that_never_started(state):
    """兜底的部分结果里，计划里**压根没开始**的步骤也要露出来。

    只看动作流水发现不了它们：`pending` 的步骤在 `steps` 里没有任何痕迹，
    于是"还有三步没做"在用户那里会表现为"它说到此为止了"，而没人知道缺了什么。
    """
    from src.agents import fallback as F

    state.plan = plan.build(GOOD_STEPS)
    verdict = F.decide(state, exit_reason="max_turns", answer="做了一部分")
    assert any("计划第 1 步" in item for item in verdict.unfinished), verdict.unfinished
    assert any("计划第 2 步" in item for item in verdict.unfinished), verdict.unfinished


def test_the_fallback_shares_one_quota_between_plan_and_failed_steps(state):
    """两份清单共用一个额度：不能各自 5 条，加起来翻倍。"""
    from src.agents import fallback as F

    state.plan = plan.build(GOOD_STEPS)
    for index in range(1, 8):
        state.steps.steps.append(
            ToolStep(seq=index, tool=f"kb_search", status="failed", settled=True)
        )
    verdict = F.decide(state, exit_reason="max_turns", answer="做了一部分")
    # 去掉"…还有 N 项"那一行之后，真正的条目不超过 MAX_UNFINISHED 条
    items = [x for x in verdict.unfinished if not x.startswith("…还有")]
    assert len(items) <= F.MAX_UNFINISHED
    assert verdict.unfinished[-1].startswith("…还有")


# --------------------------------------------------------------------------- #
# 事件层：`plan` 真的推到了客户端（而不是"模块在、单测绿、没人调用"）
# --------------------------------------------------------------------------- #
def _outcome_for(ctx):
    """按运行器口径造一个正常交付的结果（verdict 由同一张表算，不手抄结论）。"""
    from src.agents import fallback as F
    from src.agents.runner import TaskOutcome

    answer = "答复。"
    verdict = F.decide(ctx, exit_reason="delivered", answer=answer)
    return TaskOutcome(answer=answer, attempts=1, final_agent="frontline_agent",
                       passed=True, exit_reason="delivered", fallback=verdict)


def _events(monkeypatch, *, plan_steps=None, settle=0.0):
    """跑一遍 `_stream_run`，返回客户端**真的收到的**事件列表。"""
    import asyncio

    import app.main as M

    async def _run(req, *, context, on_text=None, trace_metadata=None):
        if plan_steps is not None:
            context.plan = plan.build(plan_steps)
            # 等一个轮询周期：要验的是"运行中的计划事件"，不是收尾那次兜底推送
            await asyncio.sleep(settle)
        return _outcome_for(context)

    monkeypatch.setattr(M, "run_turn", _run)
    gen = M._stream_run(M.TurnRequest(prompt="hi", thread_id="pl-1"), "chat")

    async def _collect():
        return [ev async for ev in gen]

    return asyncio.run(_collect())


def test_the_plan_reaches_the_client_as_its_own_event(monkeypatch):
    settle = 0.5
    events = _events(monkeypatch, plan_steps=GOOD_STEPS, settle=settle)
    kinds = [ev["event"] for ev in events]
    assert "plan" in kinds, kinds
    payload = [ev for ev in events if ev["event"] == "plan"][0]["data"]
    if isinstance(payload, str):  # SSE 帧里的 data 是 JSON 文本（有的出口直接给 dict）
        payload = json.loads(payload)
    assert [s["title"] for s in payload["steps"]] == [s["title"] for s in GOOD_STEPS]
    assert all(s["status"] == "pending" for s in payload["steps"])
    assert "done" in kinds


def test_the_plan_event_is_not_counted_as_the_answer(monkeypatch):
    """计划不是正文：它先到、正文仍然只有答复本身那一段。"""
    events = _events(monkeypatch, plan_steps=GOOD_STEPS, settle=0.5)
    kinds = [ev["event"] for ev in events]
    assert kinds.index("plan") < kinds.index("token")
    text = "".join(str(ev["data"]) for ev in events if ev["event"] == "token")
    assert "预期" not in text and GOOD_STEPS[0]["title"] not in text


def test_no_plan_means_no_plan_event(monkeypatch):
    events = _events(monkeypatch, plan_steps=None)
    kinds = [ev["event"] for ev in events]
    assert "plan" not in kinds
    assert "done" in kinds
