"""租户与用户归属在 agent 链路上的传递（钉住"串租户"这类静默错误）。

为什么值得写
------------
租户/归属写错**不会报错**：模型照常回答，唯一的症状是"某个用户看到了别人的记忆"，
或者在审批恢复时把 A 的草稿恢复进了 B 的上下文。这类错误在日志里看不出来，
只能靠断言"传下去的那个参数是什么"来钉。

全部离线：不连 PG/Redis，不调上游模型。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from src.agents import ENTRY_AGENT, approval, runner, tools

from ._agents_testkit import ScriptedModel, call, make_ctx, say

# 沙箱里 pytest 的 tmp_path 建不出子目录（WinError 5），这里给一个不存在的路径即可：
# 记忆写入被替身挡住，asset_dir 根本不会被创建。
_NO_SUCH_ASSETS = Path(__file__).resolve().parent / "_no_such_assets"


def _silent_store(monkeypatch) -> list[dict]:
    """把记忆写入换成记录器，返回收到的 kwargs 列表。"""
    captured: list[dict] = []

    def fake(**kwargs):
        captured.append(kwargs)
        return {"ok": True, "action": "added", "id": "m-1"}

    monkeypatch.setattr(tools.memory, "remember_memory", fake)
    return captured


def test_memory_write_carries_tenant_thread_and_owner(monkeypatch):
    """模型调 remember 时，租户/线程/归属必须原样传到存储层。

    钉住的是：`remember` 工具把 `context.tenant` / `context.thread_id` /
    `context.owner_key` 三个值交给 `memory.remember_memory`。少传一个
    （尤其是 tenant）就等于关掉了隔离，而调用方看不出任何异常。
    """
    captured = _silent_store(monkeypatch)
    ctx = make_ctx(_NO_SUCH_ASSETS, tenant="t-a", owner_key="u-1")
    model = ScriptedModel([
        call("remember", {"content": "回答先给结论", "kind": "preference"}, "c-1"),
        say("好"),
    ])

    out = asyncio.run(runner.run_agent(
        ENTRY_AGENT, prompt="记住：回答先给结论", context=ctx,
        model=model, session_id="th-tenant",
    ))

    assert out.exit_reason in ("passed", "unreviewed")
    assert len(captured) == 1
    kwargs = captured[0]
    assert kwargs["tenant"] == "t-a"
    assert kwargs["owner_key"] == "u-1"
    assert kwargs["source_thread"] == "th-tenant"


def test_snapshot_records_the_tenant_but_resume_uses_the_live_context(monkeypatch):
    """快照里带租户（留档），但恢复时用的是**调用方给的活上下文**。

    这是一个**必须有人负责**的口径：`approval.restore` 用
    `context_override=RunContextWrapper(context=context)`，所以快照里记录的
    `tenant` 不参与隔离判定 —— 服务层在恢复前必须自己核对"这条待批项属于谁"。
    本用例把这两种行为都钉住，避免有人误以为快照自带隔离。
    """
    _silent_store(monkeypatch)
    ctx_a = make_ctx(_NO_SUCH_ASSETS, tenant="t-a", owner_key="u-1")
    model = ScriptedModel([
        call("deliver", {"content": "稿子", "needs_review": True}, "d-1"),
    ])

    out = asyncio.run(runner.run_agent(
        ENTRY_AGENT, prompt="写个草稿", context=ctx_a, model=model,
        session_id="th-a",
    ))
    assert out.exit_reason == "awaiting_approval"
    assert out.run_snapshot
    payload = json.loads(out.run_snapshot)
    # 官方把「运行上下文包装器」序列化成 context，自定义载荷放在它的 context 字段里
    # （`RunContextWrapper.context`），所以路径是 context → context → tenant。
    assert payload["context"]["context"]["tenant"] == "t-a", "快照应当记录租户，供审计与排障"

    # 恢复时换成另一个租户的活上下文：写记忆拿到的是**活上下文**的租户。
    captured: list[dict] = []

    def fake(**kwargs):
        captured.append(kwargs)
        return {"ok": True, "action": "added", "id": "m-2"}

    monkeypatch.setattr(tools.memory, "remember_memory", fake)
    ctx_b = make_ctx(_NO_SUCH_ASSETS, tenant="t-b", owner_key="u-2")
    resumed = ScriptedModel([
        call("remember", {"content": "用户 B 的偏好", "kind": "preference"}, "c-2"),
        say("好"),
    ])

    async def _resume():
        return await runner.run_agent(
            ENTRY_AGENT, prompt="", context=ctx_b, model=resumed,
            session_id="th-b",
            resume=approval.ResumeRequest(out.run_snapshot, approved=True, reason=""),
        )

    out2 = asyncio.run(_resume())
    assert out2.exit_reason != "error", out2.error
    assert captured, "恢复后的运行应当能继续写记忆"
    assert captured[0]["tenant"] == "t-b", "恢复用的是活上下文，不是快照里的租户"
    assert captured[0]["owner_key"] == "u-2"