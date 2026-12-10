import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest

from scripts import eval_business as business, eval_rubric as rubric, load_test


@pytest.mark.parametrize(("frames", "status"), [
    ("event: token\ndata: OK\n\nevent: done\n\n", "verified"),
    ("event: token\ndata:  OK\n\nevent: done\n\n", "verified"),
    ("event: token\ndata: 好的\n\nevent: done\n\n", "wrong_answer"),
    ("event: timeout\ndata: {}\n\n", "timeout"),
    ("event: token\ndata: OK\n\nevent: timeout\ndata: {}\n\n", "timeout"),
    ("event: need_review\ndata: {}\n\n", "need_review"),
    ('event: task_outcome\ndata: {"outcome":"partial"}\n\nevent: done\n\n', "partial"),
    ("event: token\ndata: OK\n\n", "missing_terminal"),
    ("event: token\ndata:    \n\nevent: done\n\n", "empty"),
])
def test_http_200_is_classified_by_sse_and_business_result(frames, status):
    async def run():
        def transport(request):
            assert request.headers["X-Report-Delivery-Mode"] == "1"
            return httpx.Response(200, text="event: delivery_mode\ndata: buffered\n\n" + frames)

        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            return await load_test._hit_chat(client, "http://test", {}, "attempt", turn={
                "message": "test", "expected": "OK",
            })

    result = asyncio.run(run())
    assert result.status == status
    assert result.mode == "buffered"
    if status == "verified":
        assert 0 <= result.first_text <= result.seconds


def test_cost_counts_cache_and_failed_attempts_and_marks_gaps():
    stats = {"input_tokens": 500, "output_tokens": 100, "cached_input_tokens": 200,
             "bypass_tokens": {"reflection": {"input": 100, "output": 20}}}
    pricing = {"models": {"main": {"input": 2, "cached": 1, "output": 4},
                          "judge": {"input": 1, "cached": 1, "output": 2}},
               "bypass_models": {"reflection": "judge"}}
    measured, cost = business.cost_for(stats, "main", pricing)
    assert measured and cost == {"main": "0.0012", "judge": "0.00014"}
    attempt = {"scenario": "draft", "turns": [{"cost_by_model": cost, "usage_measured": True}]}
    rows = [{**attempt, "passed": True}, {**attempt, "passed": False}]
    report = business.summarize(rows)
    assert report["cost_per_success"] == "0.00268"
    assert (report["successes"], report["attempts"]) == (1, 2)
    assert (report["scenarios_all_passed"], report["scenarios"]) == (0, 1)
    assert business.cost_for(stats, "main", {"models": pricing["models"]}) == (True, None)


def test_rubric_routes_calibration_mismatch_for_independent_review():
    def primary(draft):
        return {**dict.fromkeys(rubric.DIMENSIONS, True), "uncertain": False}

    def secondary(draft):
        return {"requirements": False, "factuality": False, "clarity": True, "uncertain": False}

    result = rubric.calibrate(rubric.EXAMPLES[:2], primary, secondary)
    assert result["agreement"] == {"requirements": 1, "factuality": 1, "clarity": 2}
    assert [row["human_review"] for row in result["results"]] == [False, True]


def test_business_judges_actual_results_and_recovers_without_repeating_writes(monkeypatch):
    from tests._agents_testkit import ScriptedModel, Usage, call, decide

    monkeypatch.setenv("AGENT_MULTISTEP_GUARD", "0")
    monkeypatch.setenv("AGENT_TOOL_APPROVAL", "0")
    root = Path("var").resolve()
    root.mkdir(exist_ok=True)
    query = {"path": "sales.csv", "op": "sql",
             "sql": "SELECT region, sum(amount) n FROM data WHERE quarter=1 GROUP BY region"}
    scripts = {
        "recover_query": [call("query_asset", query, "first"), call("query_asset", query, "retry"),
                          decide('{"North":17,"South":31}')],
        "recover_write": [call("read_asset", {"name": "draft-v1.txt"}, "read"),
                          call("save_text_asset", {"name": "draft-v2", "content": business.REVISED}, "save"),
                          call("read_asset", {"name": "draft-v2.txt"}, "verify"), decide("已保存")],
        "draft": [decide("已保存")],
    }
    for name, script in scripts.items():
        with TemporaryDirectory(dir=root) as scratch:
            model = ScriptedModel(script, usage=Usage(input_tokens=5, output_tokens=2, total_tokens=7))
            row = asyncio.run(business.run_case(name, Path(scratch), model=model))
            model.assert_complete()
            assert row["passed"] == (name != "draft"), row
            if name == "recover_write":
                assert row["writes"] == 1


def test_correct_business_output_over_budget_or_without_usage_is_not_success(tmp_path, monkeypatch):
    from tests._agents_testkit import ScriptedModel, Usage, decide

    monkeypatch.setattr(business, "ATTEMPT_TOKEN_LIMIT", 10)
    for usage, expected_stop in ((Usage(input_tokens=10, output_tokens=1, total_tokens=11), "token_budget"),
                                 (Usage(), "")):
        model = ScriptedModel([decide("OK")], usage=usage)
        row = asyncio.run(business.run_case("chat", tmp_path, model=model))
        assert not row["passed"]
        assert row["budget_stop"] == expected_stop


def test_business_attempt_stops_at_time_limit(tmp_path, monkeypatch):
    from src.agents import runner

    async def slow(*args, **kwargs):
        await asyncio.sleep(1)
        raise AssertionError("evaluation should have stopped")

    monkeypatch.setattr(runner, "run_agent", slow)
    monkeypatch.setattr(business, "ATTEMPT_TIME_LIMIT", 0.03)
    row = asyncio.run(business.run_case("chat", tmp_path))
    assert not row["passed"]
    assert row["budget_stop"] == "time_budget"


def test_side_effects_and_wrong_quarter_rejected():
    before = {"old.txt": b"original"}
    after = {**before, "draft-v2.txt": business.REVISED.encode()}
    assert business.verify_files(before, after, True)
    assert not business.verify_files(before, {**after, "extra.txt": b"duplicate"}, True)
    assert not business.matches('{"North":17,"South":31}', business.TABLE[1][1])
    expected = business.TABLE[0][1]
    assert business.table_result_matches("region | n\nSouth | 31\nNorth | 17\n（命中 2 行，正文）", expected)
    assert business.table_result_matches(
        "region | total | n\nSouth | 31.0 | 1\nNorth | 17 | 1\n（命中 2 行，正文）", expected,
    )
    assert not business.table_result_matches("region | n\nSouth | 31\nNorth | 17.5\n（命中 2 行，正文）", expected)
    assert business.plan_failures([{"action": "read", "path": "draft-v1.txt"}]) == ["write", "verify"]
    assert business.plan_failures([{"action": "write", "path": "draft-v2.txt"}]) == ["out_of_order_or_duplicate"]


def test_probe_metrics_preserve_failures_and_replace_stale_scenarios(tmp_path):
    output = tmp_path / "agent-probe.prom"
    business.write_probe_metrics(output, {"by_scenario": {"table": {"pass": 3}}}, 10)
    business.write_probe_metrics(output, {"by_scenario": {"draft": {"fail": 3}}}, 20)
    text = output.read_text(encoding="utf-8")
    assert 'chatagent_probe_passed{scenario="draft"} 0' in text
    assert 'chatagent_probe_attempted{scenario="draft"} 3' in text
    assert 'chatagent_probe_end_timestamp_seconds{scenario="draft"} 20' in text
    assert 'scenario="table"' not in text
    assert list(tmp_path.iterdir()) == [output]
