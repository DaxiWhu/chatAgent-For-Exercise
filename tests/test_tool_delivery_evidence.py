import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from src.agents import runner
from tests._agents_testkit import EmptyRetriever, ScriptedModel, call, decide, make_ctx, say


@pytest.fixture
def root(monkeypatch):
    monkeypatch.setenv("AGENT_MULTISTEP_GUARD", "0")
    monkeypatch.setenv("AGENT_TOOL_APPROVAL", "0")
    path = Path("var").resolve()
    path.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=path) as directory:
        yield Path(directory)


def run(root, prompt, script, retriever=None):
    context = make_ctx(root, retriever)
    chunks = []

    async def on_text(text, _):
        chunks.append(text)

    model = ScriptedModel(script)
    outcome = asyncio.run(runner.run_agent(runner.ENTRY_AGENT, prompt=prompt, context=context,
                                           model=model, on_text=None if retriever is not None else on_text))
    model.assert_complete()
    return outcome, context, chunks


@pytest.mark.parametrize("failure", [False, True])
def test_dependency_failure_and_empty_search_have_distinct_step_status(root, failure):
    class Unavailable:
        def search(self, *args, **kwargs):
            raise ConnectionError("internal connection detail")

    digest = {"question": "核实资料", "findings": [], "citations": [], "confidence": "low"}
    _, context, _ = run(root, "用知识库核实资料", [
        call("research", {"input": "核实资料"}, "research"),
        call("kb_search", {"query": "资料"}, "lookup"),
        say(json.dumps(digest, ensure_ascii=False)), decide("本次没有取得依据。"),
    ], Unavailable() if failure else EmptyRetriever())
    step = next(step for step in context.steps.steps if step.tool == "kb_search")
    assert step.status == ("failed" if failure else "ok")
    assert "internal connection detail" not in step.detail


def test_saving_requires_this_turn_to_create_the_requested_file(root):
    assets = root / "assets"
    assets.mkdir()
    (assets / "delivery.txt").write_text("上一轮旧稿", encoding="utf-8")
    prompt = "把这行便签保存为 delivery.txt"
    outcome, _, chunks = run(root, prompt, [decide("已保存"), decide("已保存")])
    assert outcome.fallback.reason == "missing_artifact"
    assert outcome.answer != "已保存" and not chunks
    assert (assets / "delivery.txt").read_text(encoding="utf-8") == "上一轮旧稿"

    outcome, _, _ = run(root, prompt, [decide("已保存"),
        call("save_text_asset", {"name": "delivery", "content": "新稿"}, "write"), decide("已保存")])
    assert outcome.fallback.outcome == "delivered"
    assert (assets / "delivery.txt").read_text(encoding="utf-8") == "新稿"


@pytest.mark.parametrize("tool", ["query_asset", "query_tables"])
def test_wrong_quarter_is_rejected_and_scope_survives_correction(root, monkeypatch, tool):
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(root))
    (root / "sales.csv").write_text("quarter,amount\n1,17\n2,73\n", encoding="utf-8")
    source = {"path": "sales.csv", "op": "sql"} if tool == "query_asset" else {"paths": ["sales.csv"]}
    wrong = {**source, "sql": "SELECT SUM(amount) FROM data WHERE CAST(quarter AS INTEGER) = 1"}
    right = {**source, "sql": "SELECT SUM(amount) FROM data"}
    prompt = "查询 sales.csv 第2季度的金额合计"
    outcome, context, chunks = run(root, prompt, [call(tool, wrong, "wrong"), decide("合计17"),
                                                 decide("合计17")])
    assert outcome.fallback.reason == "missing_source"
    assert "17" not in outcome.answer and not chunks
    assert not context.queried_sources

    outcome, context, _ = run(root, prompt, [call(tool, wrong, "wrong"), decide("合计17"),
                                           call(tool, right, "right"), decide("合计73")])
    assert outcome.fallback.outcome == "delivered"
    assert outcome.answer == "合计73"
    assert [step.status for step in context.steps.steps if step.tool == tool] == ["failed", "ok"]

    outcome, _, _ = run(root, prompt, [call(tool, right, "right"), decide("合计17"), decide("合计17")])
    assert outcome.fallback.reason == "result_mismatch"
