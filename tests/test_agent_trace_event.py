"""步骤账本：一次运行的每一步，真的到了客户端，且没有把该留的东西带出去。

要护住的三件事
------------
1. **它是按 run 串起来的**：``agent_tool_result_total`` 是跨运行聚合，答不了
   "这一次第 5 步为什么重试" —— 这条事件必须逐条列出本次运行的步骤。
2. **只给有限取值与数字**：工具结果正文（``detail``）、参数摘要（``fingerprint``）、
   上游的 ``call_id`` 一律不下发。它们可能带出用户材料，或反推出输入。
3. **尾部截断但总数诚实**：长任务步骤数无界，只发尾部 40 条；``steps_total``
   仍是全量 —— 两个数字不一致时不至于把"截断"看成"只走了 40 步"。
"""

from __future__ import annotations

import asyncio
import json

import pytest

from src.agents import plan
from src.agents.steps import ToolStep


def _outcome_for(ctx, *, exit_reason="delivered"):
    """按运行器口径造一个结果（结论由同一张表算，不手抄状态）。"""
    from src.agents import fallback as F
    from src.agents.runner import TaskOutcome

    answer = "答复。"
    verdict = F.decide(ctx, exit_reason=exit_reason, answer=answer)
    return TaskOutcome(
        answer=answer,
        attempts=1,
        final_agent="frontline_agent",
        passed=True,
        exit_reason=exit_reason,
        fallback=verdict,
    )


def _events(monkeypatch, *, steps=(), plan_steps=None, reviews=0):
    """跑一遍 ``_stream_run``，返回客户端**真的收到的**事件列表。"""
    import app.main as M

    async def _run(req, *, context, on_text=None, trace_metadata=None):
        for index, (tool, status, reason) in enumerate(steps, start=1):
            context.steps.steps.append(
                ToolStep(seq=index, tool=tool, status=status, reason=reason, settled=True)
            )
        if plan_steps is not None:
            context.plan = plan.build(plan_steps)
            context.plan_review = type("_R", (), {"revisions": reviews})()
        return _outcome_for(context)

    monkeypatch.setattr(M, "run_turn", _run)
    gen = M._stream_run(M.TurnRequest(prompt="hi", thread_id="tr-1"), "chat")

    async def _collect():
        return [ev async for ev in gen]

    return asyncio.run(_collect())


def _trace(events):
    """取出 ``trace`` 事件的 payload（SSE 帧里的 ``data`` 是 JSON 文本）。"""
    for ev in events:
        if ev["event"] == "trace":
            data = ev["data"]
            return json.loads(data) if isinstance(data, str) else data
    raise AssertionError(f"没有 trace 事件：{[e['event'] for e in events]}")


def test_every_step_of_this_run_reaches_the_client(monkeypatch):
    events = _events(
        monkeypatch,
        steps=[("research", "ok", ""), ("calculate", "failed", "bad_args")],
    )
    payload = _trace(events)
    assert payload["steps_total"] == 2
    assert [(s["seq"], s["tool"], s["status"], s["reason"]) for s in payload["steps"]] == [
        (1, "research", "ok", ""),
        (2, "calculate", "failed", "bad_args"),
    ]
    assert payload["exit_reason"] == "delivered"


def test_the_ledger_is_sent_before_the_run_closes(monkeypatch):
    """``done`` 是无 data 的终止帧：账本必须在它**之前**到，否则前端收不到。"""
    events = _events(monkeypatch, steps=[("research", "ok", "")])
    kinds = [ev["event"] for ev in events]
    assert "trace" in kinds and "done" in kinds
    assert kinds.index("trace") < kinds.index("done")


def test_the_ledger_never_carries_tool_output_or_arguments(monkeypatch):
    """工具结果正文、参数摘要、上游 call_id 都不下发。"""
    import app.main as M

    async def _run(req, *, context, on_text=None, trace_metadata=None):
        context.steps.steps.append(
            ToolStep(
                seq=1,
                tool="read_asset",
                fingerprint="fp-用户输入摘要-9f3c",
                call_id="call_abc123",
                status="ok",
                detail="用户的材料原文：第三季度营收 1.2 亿",
                settled=True,
            )
        )
        return _outcome_for(context)

    monkeypatch.setattr(M, "run_turn", _run)
    gen = M._stream_run(M.TurnRequest(prompt="hi", thread_id="tr-2"), "chat")

    async def _collect():
        return [ev async for ev in gen]

    events = asyncio.run(_collect())
    payload = _trace(events)
    blob = json.dumps(payload, ensure_ascii=False)
    for leaked in ("用户的材料原文", "1.2 亿", "fp-用户输入摘要", "call_abc123"):
        assert leaked not in blob, f"{leaked!r} 被下发到了客户端"
    assert set(payload["steps"][0]) == {"seq", "tool", "status", "reason", "ms"}


def test_a_long_run_ships_the_tail_but_counts_everything(monkeypatch):
    steps = [(f"tool_{i}", "ok", "") for i in range(1, 61)]
    payload = _trace(_events(monkeypatch, steps=steps))
    assert payload["steps_total"] == 60
    assert len(payload["steps"]) == 40
    assert payload["steps"][0]["seq"] == 21
    assert payload["steps"][-1]["seq"] == 60


def test_the_ledger_carries_the_in_run_plan_figures(monkeypatch):
    payload = _trace(
        _events(
            monkeypatch,
            steps=[("research", "ok", "")],
            plan_steps=[
                {"title": "查资料并取证", "expect": "3 条结论，每条带 [1] 形式的出处"},
                {"title": "写成文档落盘", "expect": "var/agent_assets/report.md 写出 1KB 以上"},
            ],
            reviews=2,
        )
    )
    assert payload["plan"] == {
        "steps": 2,
        "done": 0,
        "blocked": 0,
        "revisions": 2,
        "closed": False,
    }


def test_a_run_without_tools_sends_no_ledger(monkeypatch):
    """没有可回放的东西 ≠ 丢了：一步没走的运行本来就没有账本。"""
    events = _events(monkeypatch)
    assert "trace" not in [ev["event"] for ev in events]
    assert "done" in [ev["event"] for ev in events]


@pytest.mark.parametrize("exit_reason", ["max_turns", "guard_stop"])
def test_a_broken_run_still_ships_its_ledger(monkeypatch, exit_reason):
    """失败也要能看到走到哪一步 —— 这是排查最需要它的场合。"""
    import app.main as M

    async def _run(req, *, context, on_text=None, trace_metadata=None):
        context.steps.steps.append(
            ToolStep(seq=1, tool="research", status="ok", settled=True)
        )
        return _outcome_for(context, exit_reason=exit_reason)

    monkeypatch.setattr(M, "run_turn", _run)
    gen = M._stream_run(M.TurnRequest(prompt="hi", thread_id="tr-3"), "chat")

    async def _collect():
        return [ev async for ev in gen]

    payload = _trace(asyncio.run(_collect()))
    assert payload["exit_reason"] == exit_reason
    assert payload["steps"][0]["tool"] == "research"
