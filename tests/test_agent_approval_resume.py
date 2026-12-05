"""审批恢复的两条边界：``needs_review`` 的字符串形态、以及"现场只能用一次"。

为什么要单独一组
--------------
``tests/test_agent_approval.py`` 已经钉住了主流程（拦下来 → 批准 → 真的做了 → 不重跑）。
这里补的是**两侧的缝**：

1. ``needs_review`` 是**模型生成的参数**，模型会把布尔写成 ``"false"``。``bool("false")``
   是 ``True`` —— 这一处写错的表现是"用户没要求审核，却每次都被停下来"，
   或者反过来"要求了审核，却直接发出去"，两种都只在线上出现，看不出代码错在哪。
2. ``RunState`` 快照**不是一次性令牌**（探针实测：同一份 JSON 可以恢复两次，两次都
   真的执行）。所以"同一个待批项只办一次"这条承诺**完全由服务层**（审核端点里
   ``run_store.drop``）兜着。这组用例把这条分工写下来：谁删现场、删了之后第二次
   审批会得到什么。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from src.agents import approval as A
from src.agents.context import AgentStats, TaskContext
from src.agents.runner import ENTRY_AGENT, run_agent
from tests._agents_testkit import ScriptedModel, call, say
from pathlib import Path

_NO_SUCH_ASSETS = Path(__file__).resolve().parent / "_no_such_assets"


def _ctx() -> TaskContext:
    return TaskContext(docs_dir="", asset_dir=_NO_SUCH_ASSETS, stats=AgentStats())


# --------------------------------------------------------------------------- #
# 一、模型把布尔值写成字符串
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("raw", ["true", "True", " TRUE ", "1", "yes", "y"])
def test_review_is_requested_for_the_true_forms(raw):
    got = asyncio.run(A.delivery_needs_approval(None, {"needs_review": raw}, "c1"))
    assert got is True


@pytest.mark.parametrize("raw", ["false", "False", "0", "", "no", "n", "随便什么"])
def test_review_is_not_requested_for_the_false_forms(raw):
    """``"false"`` 必须判成 False —— ``bool("false")`` 是 True，这是本组的全部理由。"""
    got = asyncio.run(A.delivery_needs_approval(None, {"needs_review": raw}, "c1"))
    assert got is False


def test_review_accepts_real_booleans_and_missing_arguments():
    assert asyncio.run(A.delivery_needs_approval(None, {"needs_review": True}, "c")) is True
    assert asyncio.run(A.delivery_needs_approval(None, {"needs_review": False}, "c")) is False
    # 老模型不传这个参数 ⇒ 行为不变（照常直出），不能因此停下来。
    assert asyncio.run(A.delivery_needs_approval(None, {}, "c")) is False
    assert asyncio.run(A.delivery_needs_approval(None, None, "c")) is False


def test_review_switch_is_independent_of_the_tool_switch(monkeypatch):
    """模型声明要审时，``AGENT_TOOL_APPROVAL`` 关着也照样停 —— 两个开关问的不是一件事。"""
    monkeypatch.delenv("AGENT_TOOL_APPROVAL", raising=False)
    assert asyncio.run(A.delivery_needs_approval(None, {"needs_review": "true"}, "c")) is True


# --------------------------------------------------------------------------- #
# 二、待批项的规范化
# --------------------------------------------------------------------------- #
def test_requests_from_jsonifies_dict_arguments_without_escaping_chinese():
    """官方给的可能已是 JSON 串，也可能给 dict —— 统一成**人能读**的 JSON。

    ``ensure_ascii=False`` 是刻意的：审核人看到的是 ``\\u7a3f`` 还是 ``稿``，
    决定了他能不能一眼判断该不该批。
    """
    result = SimpleNamespace(
        interruptions=[
            SimpleNamespace(tool_name="deliver", arguments={"content": "稿子"}, call_id="c9"),
        ]
    )
    got = A.requests_from(result)
    assert len(got) == 1
    assert json.loads(got[0].arguments) == {"content": "稿子"}
    assert "\\u" not in got[0].arguments
    assert got[0].tool == "deliver" and got[0].call_id == "c9"


def test_requests_from_tolerates_missing_fields():
    """缺字段时退化成空串，而不是抛异常把整轮运行带崩。"""
    got = A.requests_from(SimpleNamespace(interruptions=[SimpleNamespace()]))
    assert got == [A.ApprovalRequest(tool="", arguments="", call_id="")]


def test_requests_from_without_the_field_is_empty():
    """老版本 SDK 没有 ``interruptions`` ⇒ 空列表（等价于"没接审批"）。"""
    assert A.requests_from(object()) == []


def test_summary_truncates_long_arguments():
    """一行说明必须能放进日志：超 200 字符截断加省略号。"""
    long_args = "x" * 500
    summary = A.ApprovalRequest(tool="save_text_asset", arguments=long_args).summary
    assert summary.endswith("…")
    assert len(summary) <= len("save_text_asset：") + 201


# --------------------------------------------------------------------------- #
# 三、现场只能用一次 —— 这条承诺由**服务层**兜
# --------------------------------------------------------------------------- #
def test_the_snapshot_can_be_resumed_twice_so_the_service_must_drop_it():
    """同一份快照恢复两次，两次都会真的再跑一遍。

    这不是 SDK 的 bug，而是"快照是**数据**、不是一次性令牌"的直接后果：``RunState``
    的批准结果只消费在那一次运行里，JSON 本身还能再解析。所以"同一个待批项只办一次"
    只能在**删现场**那一侧保证 —— 审核端点恢复之后立刻 ``run_store.drop``
    （见 ``app/main.py`` 的 `/v1/review`），否则用户点两次同意，动作就执行两次，
    而且不报错。``tests/test_api_v1.py::test_second_review_after_resume_is_a_409``
    钉的是服务层那一半。
    """
    first = ScriptedModel([
        call("deliver", {"content": "稿子", "needs_review": True}, "c1"),
        say("已交付"),
    ])
    out = asyncio.run(run_agent(ENTRY_AGENT, prompt="写个稿", context=_ctx(), model=first))
    assert out.exit_reason == "awaiting_approval"
    assert out.run_snapshot
    assert [a.tool for a in out.approvals] == ["deliver"]

    resumed, models = [], []
    for label in ("第一次", "第二次"):
        model = ScriptedModel([say(f"已交付（{label}）")])
        models.append(model)
        run = asyncio.run(
            run_agent(
                ENTRY_AGENT,
                prompt="",
                context=_ctx(),
                model=model,
                resume=A.ResumeRequest(snapshot=out.run_snapshot, approved=True),
            )
        )
        resumed.append(run)

    assert [r.exit_reason for r in resumed] == ["unreviewed", "unreviewed"]
    # 两次都走了完整一轮（各叫了模型一次），交付的是**同一次**声明里的正文 ——
    # 这正是"动作被执行了两遍"的证据。
    assert [len(m.calls) for m in models] == [1, 1]
    assert [r.answer for r in resumed] == ["稿子", "稿子"]


def test_resume_rejection_carries_the_reason_to_the_model():
    """拒绝时把原因原话交给模型 —— 空的拒绝等于"不知道为什么被拒"。"""
    first = ScriptedModel([
        call("deliver", {"content": "稿子", "needs_review": True}, "c1"),
        say("已交付"),
    ])
    out = asyncio.run(run_agent(ENTRY_AGENT, prompt="写个稿", context=_ctx(), model=first))

    model = ScriptedModel([say("改好了")])
    run = asyncio.run(
        run_agent(
            ENTRY_AGENT,
            prompt="",
            context=_ctx(),
            model=model,
            resume=A.ResumeRequest(
                snapshot=out.run_snapshot, approved=False, reason="请补上来源"
            ),
        )
    )
    # 模型确实被再叫了一次（走通了"拒绝 ⇒ 模型自己想办法"这条路）。
    assert len(model.calls) == 1
    assert run.exit_reason != "error"