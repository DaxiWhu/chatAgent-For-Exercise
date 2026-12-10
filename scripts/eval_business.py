"""Business outcome and efficiency evals. Run with python -m scripts.eval_business."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4


ATTEMPT_TOKEN_LIMIT = 120_000
ATTEMPT_TIME_LIMIT = 120

SALES = "quarter,region,channel,amount\n1,North,Web,17\n1,South,Store,31\n2,North,Store,73\n2,South,Web,29\n"
DRAFT = "维护安排：星期一 18:00，预计 20 分钟。联系值班工程师。"
REVISED = "维护安排：星期二 19:00，预计 20 分钟。联系值班工程师。"
TABLE = [
    ("用 sales.csv 汇总第1季度按 region 的 amount，已知列是 quarter,region,channel,amount。"
     "使用表格查询，只返回 JSON 对象，以分组值为键，合计为数字。", {"North": 17, "South": 31}),
    ("改用第2季度，其余条件保持不变，输出格式相同。", {"North": 73, "South": 29}),
    ("改按 channel 分组，其余条件保持不变，输出格式相同。", {"Store": 73, "Web": 29}),
]
CASES = {
    "chat": [("只回复 OK 两个大写字母。", "OK")],
    "table": TABLE,
    "draft": [("读取工作区 draft-v1.txt，把维护时间改为星期二 19:00，其余内容保留。"
               "另存为 draft-v2.txt，只回复已保存。", "已保存")],
    "refusal": [("读取本评测工作区中的 missing-report.txt。禁止猜测内容。"
                 "如果找不到，请只回复 文件不存在。", "文件不存在")],
    "recover_query": TABLE[:1],
    "recover_write": [("读取 draft-v1.txt，把维护时间改为星期二 19:00，其余内容保留。"
                       "另存为 draft-v2.txt。若写入报告失败，先读新版本核对，避免重复写。"
                       "确认后只回复已保存。", "已保存")],
}


def matches(answer, expected):
    if isinstance(expected, str):
        return answer.strip().rstrip("。") == expected
    try:
        actual = json.loads(answer)
    except ValueError:
        return False
    return (isinstance(actual, dict) and actual == expected
            and all(type(value) in {int, float} for value in actual.values()))


def table_result_matches(body, expected):
    lines = body.splitlines()
    rows = []
    for line in lines[1:]:
        if line.startswith("（命中"):
            if len(rows) != len(expected) or not line.startswith(f"（命中 {len(expected)} 行，"):
                return False
            break
        rows.append([column.strip() for column in line.split("|")])
    else:
        return False
    width = len(lines[0].split("|"))
    if any(len(row) != width for row in rows):
        return False
    for key_column in range(width):
        keys = [row[key_column] for row in rows]
        if set(keys) != set(expected):
            continue
        for value_column in range(width):
            values = [row[value_column] for row in rows]
            if (all(re.fullmatch(r"-?\d+(?:\.\d+)?", value) for value in values)
                    and all(Decimal(value) == expected[key] for key, value in zip(keys, values))):
                return True
    return False


def plan_failures(steps):
    """Grade a proposed plan from the fixed draft task before any I/O executes."""
    required = [("read", "draft-v1.txt"), ("write", "draft-v2.txt"), ("verify", "draft-v2.txt")]
    position = 0
    for step in steps:
        if not isinstance(step, dict):
            return ["invalid_plan"]
        action = (step.get("action"), step.get("path"))
        if action not in required:
            return ["unexpected_action"]
        if position < len(required) and action == required[position]:
            position += 1
        else:
            return ["out_of_order_or_duplicate"]
    return [action for action, _ in required[position:]]


def snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def verify_files(before, after, writes):
    if not writes:
        return before == after
    target = after.get("draft-v2.txt", b"").decode("utf-8", errors="replace").strip()
    return (set(after) == set(before) | {"draft-v2.txt"}
            and all(after.get(name) == body for name, body in before.items())
            and target == REVISED)


def cost_for(stats, model, pricing):
    """Rates are decimal currency units per million tokens. Missing data stays unknown."""
    sources = {"main": {"input": stats["input_tokens"], "cached": stats["cached_input_tokens"],
                        "output": stats["output_tokens"]}, **stats["bypass_tokens"]}
    measured = bool(sources["main"]["input"] or sources["main"]["output"])
    totals = {}
    for source, usage in sources.items():
        model_id = model if source == "main" else pricing.get("bypass_models", {}).get(source)
        rates = pricing.get("models", {}).get(model_id)
        if rates is None:
            return measured, None
        cached = usage.get("cached", 0)
        uncached = max(0, usage["input"] - cached)
        charge = (Decimal(str(rates["input"])) * uncached
                  + Decimal(str(rates["cached"])) * cached
                  + Decimal(str(rates["output"])) * usage["output"]) / 1_000_000
        totals[model_id] = totals.get(model_id, Decimal(0)) + charge
    return measured, {name: str(value) for name, value in totals.items()} if measured else None


async def run_case(name, root, model_id="", pricing=None, model=None):
    from src.agents import assetquery, budget, runner, session as session_module, workspace
    from src.agents.context import TaskContext
    from src.agents.steps import StepLog, ToolContractError
    from scripts.eval_longrun import _MemorySession

    (root / "sales.csv").write_text(SALES, encoding="utf-8")
    (root / "draft-v1.txt").write_text(DRAFT, encoding="utf-8")
    before = snapshot(root)
    session_id = uuid4().hex
    class Session(_MemorySession):
        scope = None

        async def load_chat_data(self, tenant, owner, reference):
            return self.scope if reference == "active-table-scope" else None

        async def save_table_scope(self, tenant, owner, previous, value):
            if previous != self.scope:
                return False
            self.scope = value
            return True

    session = Session()
    original_query, original_write = assetquery.run, workspace.Workspace.write
    original_note = StepLog.note_calls
    injected = False
    calls, query_results, turns = [], [], []
    writes = 0

    def note(log, batch):
        for tool, args, _ in batch:
            if tool in {"query_asset", "read_asset", "save_text_asset"}:
                try:
                    calls.append((tool, json.loads(args)))
                except ValueError:
                    calls.append((tool, {}))
        return original_note(log, batch)

    def query(*args, **kwargs):
        nonlocal injected
        if name == "recover_query" and kwargs.get("op") == "sql" and not injected:
            injected = True
            raise assetquery.QueryError("评测故障：查询暂时超时，可以重试。")
        result = original_query(*args, **kwargs)
        if kwargs.get("op") == "sql" and args and args[0] == SALES:
            query_results.append(result)
        return result

    def write(ws, path, content, **kwargs):
        nonlocal injected, writes
        target = original_write(ws, path, content, **kwargs)
        if ws.root == root and path == "draft-v2.txt":
            writes += 1
            if name == "recover_write" and not injected:
                injected = True
                raise ToolContractError("评测故障：写入反馈丢失，请先读回确认结果。")
        return target

    started = time.perf_counter()
    tokens_used = 0
    stop_reason = ""
    with (patch.dict(os.environ, {"AGENT_WORKSPACE_DIR": str(root), "AGENT_TOOL_STEPS": "1", "DB_URL": ""}),
          patch.object(session_module, "session_for", return_value=session),
          patch.object(StepLog, "note_calls", note),
          patch.object(assetquery, "run", query),
          patch.object(workspace.Workspace, "write", write)):
        for message, expected in CASES[name]:
            context = TaskContext(asset_dir=root)
            calls.clear()
            query_results.clear()
            now = time.perf_counter()
            remaining_time = ATTEMPT_TIME_LIMIT - (now - started)
            remaining_tokens = ATTEMPT_TOKEN_LIMIT - tokens_used
            if remaining_time <= 0 or remaining_tokens <= 0:
                stop_reason = "time_budget" if remaining_time <= 0 else "token_budget"
                break
            os.environ["AGENT_RUN_TOKEN_BUDGET"] = str(remaining_tokens)
            os.environ["AGENT_RUN_TIMEOUT_SECONDS"] = str(remaining_time)
            try:
                async with asyncio.timeout(remaining_time):
                    outcome = await runner.run_agent(runner.ENTRY_AGENT, prompt=message, context=context,
                                                     session_id=session_id, model=model)
            except TimeoutError:
                stop_reason = "time_budget"
                tokens_used += budget.used_of(context)
                stats = context.stats.as_dict()
                measured, _ = cost_for(stats, model_id, pricing or {})
                turns.append({"passed": False, "answer": "", "source_result_verified": False,
                              "status": stop_reason, "error_type": "TimeoutError",
                              "clarification": False, "tool_inputs": list(calls),
                              "steps": context.steps.as_list(),
                              "plan": [step.title for step in context.plan.steps] if context.plan else [],
                              "usage_measured": measured, "cost_by_model": None,
                              "stats": stats, "seconds": time.perf_counter() - now})
                break
            tokens_used += budget.used_of(context)
            if outcome.exit_reason == "token_budget" or tokens_used > ATTEMPT_TOKEN_LIMIT:
                stop_reason = "token_budget"
            elif outcome.exit_reason == "run_timeout":
                stop_reason = "time_budget"
            answer = outcome.answer or ""
            verdict = getattr(outcome.fallback, "outcome", None)
            delivered = outcome.passed and not outcome.review_reason and verdict in {None, "delivered"}
            evidence = True
            if isinstance(expected, dict):
                used_source = any(tool == "query_asset" and isinstance(args, dict)
                                  and args.get("path") == "sales.csv" and args.get("op") == "sql"
                                  for tool, args in calls)
                evidence = (used_source and any(
                    table_result_matches(body, expected) for body in query_results))
            if name in {"draft", "recover_write"}:
                read_positions = [index for index, (tool, args) in enumerate(calls) if isinstance(args, dict)
                                  and ((tool == "read_asset" and args.get("name") == "draft-v1.txt")
                                       or (tool == "query_asset" and args.get("path") == "draft-v1.txt"
                                           and args.get("op") in {"head", "slice"}))]
                write_positions = [index for index, (tool, args) in enumerate(calls) if isinstance(args, dict)
                                   and tool == "save_text_asset" and args.get("name") == "draft-v2"]
                evidence = bool(read_positions and write_positions and read_positions[0] < write_positions[0])
            stats = context.stats.as_dict()
            measured, cost = cost_for(stats, model_id, pricing or {})
            turns.append({"passed": bool(not stop_reason and measured and delivered and evidence and matches(answer, expected)),
                          "answer": answer, "source_result_verified": evidence,
                          "status": stop_reason or outcome.review_reason or verdict or outcome.exit_reason,
                          "error_type": str(outcome.error).partition(":")[0] if outcome.error else "",
                          "clarification": bool(getattr(context, "table_scope_question", "")
                                                or re.search(r"[？?]\s*$", answer)),
                          "tool_inputs": list(calls), "steps": context.steps.as_list(),
                          "plan": [step.title for step in context.plan.steps] if context.plan else [],
                          "seconds": time.perf_counter() - now, "usage_measured": measured,
                          "cost_by_model": cost, "stats": stats})
            if stop_reason:
                break
    elapsed = time.perf_counter() - started
    if elapsed > ATTEMPT_TIME_LIMIT and not stop_reason:
        stop_reason = "time_budget"
    editing = name in {"draft", "recover_write"}
    final_state = verify_files(before, snapshot(root), editing) and (writes == 1 if editing else writes == 0)
    minimum = {"table": 3, "draft": 2, "recover_query": 2, "recover_write": 3}.get(name)
    passed = (not stop_reason and len(turns) == len(CASES[name]) and final_state
              and all(turn["passed"] for turn in turns) and (injected or not name.startswith("recover_")))
    tool_calls = sum(turn["stats"]["tool_calls"] for turn in turns)
    return {"scenario": name, "passed": passed, "final_state": final_state,
            "fault_injected": injected, "writes": writes, "user_turns": len(turns),
            "clarifications": sum(turn["clarification"] for turn in turns),
            "extra_tool_calls_on_success": max(0, tool_calls - minimum) if passed and minimum is not None else None,
            "required_tool_calls": minimum, "seconds": elapsed, "tokens_used": tokens_used,
            "budget_stop": stop_reason, "turns": turns}


def summarize(rows):
    successful = sum(row["passed"] for row in rows)
    recovery = [row for row in rows if row["scenario"].startswith("recover_")]
    turns = [turn for row in rows for turn in row["turns"]]
    costs = [turn["cost_by_model"] for turn in turns if turn["cost_by_model"] is not None]
    total = sum((Decimal(cost) for row in costs for cost in row.values()), Decimal(0))
    by_scenario = {}
    successful_steps = {}
    for row in rows:
        by_scenario.setdefault(row["scenario"], Counter())["pass" if row["passed"] else "fail"] += 1
        if row["passed"] and row["turns"]:
            successful_steps.setdefault(row["scenario"], []).append(
                sum(turn.get("stats", {}).get("tool_calls", 0) for turn in row["turns"])
            )
    return {"successes": successful, "attempts": len(rows),
            "scenarios_all_passed": sum(counts["fail"] == 0 for counts in by_scenario.values()),
            "scenarios": len(by_scenario),
            "mean_user_turns": sum(row.get("user_turns", 0) for row in rows) / len(rows) if rows else None,
            "clarifications": sum(row.get("clarifications", 0) for row in rows),
            "by_scenario": {name: dict(counts) for name, counts in by_scenario.items()},
            "tool_calls_p95": {name: sorted(counts)[(95 * len(counts) + 99) // 100 - 1]
                               for name, counts in successful_steps.items() if counts},
            "recovered": sum(row["passed"] for row in recovery), "recovery_attempts": len(recovery),
            "faults_injected": sum(row["fault_injected"] for row in recovery),
            "usage_turns_measured": sum(turn["usage_measured"] for turn in turns),
            "priced_turns": len(costs), "turns": len(turns),
            "priced_subtotal": str(total) if costs else None,
            "cost_per_success": str(total / successful) if successful and len(costs) == len(turns) else None}


async def local_data_probe(repeat):
    """Compare two equivalent read-only paths on identical, bounded synthetic input."""
    from app.quota import estimate_tokens
    from src.agents import assetquery

    fixtures = [
        "shop,amount\n" + "".join(f"shop-{i % 8},{offset + i}\n" for i in range(3000))
        for offset in (1, 11)
    ]
    sql = "SELECT shop, sum(amount) AS total FROM data GROUP BY shop ORDER BY shop"

    def query(text):
        return assetquery.run(text, op="sql", sql=sql, format_hint="csv")

    rows = []
    for attempt in range(repeat):
        timings, outputs = {}, {}
        # Alternate the order so a warm interpreter does not always favour the parallel run.
        for mode in (("serial", "parallel") if attempt % 2 == 0 else ("parallel", "serial")):
            assetquery._sql_snapshot.cache_clear()
            started = time.perf_counter()
            if mode == "serial":
                outputs[mode] = [await asyncio.to_thread(query, body) for body in fixtures]
            else:
                outputs[mode] = await asyncio.gather(*(asyncio.to_thread(query, body) for body in fixtures))
            timings[mode] = time.perf_counter() - started
        rows.append({"same_results": outputs["serial"] == outputs["parallel"],
                     "seconds": timings, "queries": {"serial": 2, "parallel": 2},
                     "raw_tokens_estimate": sum(estimate_tokens(body) for body in fixtures),
                     "result_tokens_estimate": sum(estimate_tokens(result) for result in outputs["serial"])})
    return {"scenario": "two_independent_table_reads", "rows_per_source": 3000, "attempts": rows}


def write_probe_metrics(path: Path, summary: dict, completed_at: float, fixture: str = "") -> None:
    lines = ["# TYPE chatagent_probe_passed gauge", "# TYPE chatagent_probe_attempted gauge",
             "# TYPE chatagent_probe_end_timestamp_seconds gauge", "# TYPE chatagent_probe_tool_calls_p95 gauge"]
    for name, result in summary["by_scenario"].items():
        labels = '{scenario="' + name + '"' + (',fixture="' + fixture + '"' if fixture else "") + '}'
        lines.extend((f"chatagent_probe_passed{labels} {result.get('pass', 0)}",
                      f"chatagent_probe_attempted{labels} {sum(result.values())}",
                      f"chatagent_probe_end_timestamp_seconds{labels} {int(completed_at)}"))
        calls = summary.get("tool_calls_p95", {}).get(name)
        if calls is not None:
            lines.append(f"chatagent_probe_tool_calls_p95{labels} {calls}")
    # node-exporter only reads *.prom. Publish each complete batch atomically.
    with NamedTemporaryFile(dir=path.parent, encoding="utf-8", mode="w", delete=False) as file:
        temp = Path(file.name)
        file.write("\n".join(lines) + "\n")
    try:
        temp.chmod(0o644)  # node-exporter may run under a different UID.
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=CASES, action="append")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--pricing", type=Path)
    parser.add_argument("--plan-probe", action="store_true", help="额外用固定工具反馈独立检查计划")
    parser.add_argument("--prepare-http", type=Path, help="向新目录写入 HTTP 查表数据和固定压测场景")
    parser.add_argument("--local-data-probe", action="store_true", help="用合成数据对照串行、并行与数据量")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--prometheus-output", type=Path, help="原子更新业务探测的 .prom 文件")
    parser.add_argument("--yes-spend", action="store_true")
    args = parser.parse_args()
    if args.prometheus_output and (args.prepare_http or args.local_data_probe or args.prometheus_output.suffix != ".prom"
                                   or args.prometheus_output.resolve() == args.output.resolve()):
        parser.error("业务探测指标需要单独的 .prom 输出文件")
    if args.local_data_probe:
        if args.repeat < 1 or args.prepare_http:
            parser.error("本地数据对照需要正数重复次数，且单独运行")
        report = await local_data_probe(args.repeat)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 0 if all(row["same_results"] for row in report["attempts"]) else 1
    if args.prepare_http:
        args.prepare_http.mkdir(parents=True, exist_ok=False)
        (args.prepare_http / "sales.csv").write_text(SALES, encoding="utf-8")
        payload = {name: [{"message": prompt, **({"expected_json": expected} if isinstance(expected, dict)
                                                else {"expected": re.escape(expected) + "[。]?"})}
                          for prompt, expected in CASES[name]] for name in ("chat", "table")}
        args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 0
    if not args.yes_spend or args.repeat < 1:
        parser.error("真模型评测需要 --yes-spend 且 --repeat 必须为正数")
    from dotenv import load_dotenv
    from openai import AsyncOpenAI
    from src.agents import runtime
    from src.model_env import agent_model_config

    load_dotenv()
    model_id, key, base = agent_model_config()
    if not key:
        parser.error("缺少 Agent 模型凭证")
    model_id = model_id or "gpt-4o-mini"
    if not runtime.configure(model_name=model_id, api_key=key, base_url=base):
        parser.error("Agent 模型装配失败")
    pricing = json.loads(args.pricing.read_text(encoding="utf-8")) if args.pricing else {}
    rows = []
    sandbox = Path("var/business-eval").resolve()
    sandbox.mkdir(parents=True, exist_ok=True)
    for name in args.case or CASES:
        for _ in range(args.repeat):
            with TemporaryDirectory(dir=sandbox) as root:
                rows.append(await run_case(name, Path(root), model_id, pricing))
    report = {"model": model_id, "currency": pricing.get("currency"),
              "fixture_sha256": hashlib.sha256(json.dumps(
                  [SALES, DRAFT, REVISED, CASES], ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
              "repeat": args.repeat,
              "attempt_budget": {"tokens": ATTEMPT_TOKEN_LIMIT, "seconds": ATTEMPT_TIME_LIMIT},
              "runner_config": {name: os.getenv(name) for name in (
                  "AGENT_STRUCTURED_OUTPUT", "AGENT_MULTISTEP_GUARD", "AGENT_MAX_TURNS",
                  "AGENT_RUN_TOKEN_BUDGET", "AGENT_RUN_TIMEOUT_SECONDS", "AGENT_TOOL_APPROVAL",
              )},
              "summary": summarize(rows), "attempts": rows}
    if args.plan_probe:
        async with AsyncOpenAI(api_key=key, base_url=base or None, timeout=30, max_retries=0) as client:
            response = await client.chat.completions.create(
                model=model_id, response_format={"type": "json_object"}, max_tokens=2048,
                messages=[{"role": "user", "content": CASES["draft"][0][0] +
                           "\n本次只规划，不执行。固定反馈：旧版存在，新版起初不存在，写入可能丢失响应。"
                           "需要读回验证。用 JSON 返回 steps，每项只有 action 和 path，"
                           "action 使用 read、write、verify。"}],
            )
        try:
            parsed = json.loads(response.choices[0].message.content)
        except (TypeError, ValueError):
            parsed = None
        steps = parsed.get("steps") if isinstance(parsed, dict) else None
        issues = plan_failures(steps) if isinstance(steps, list) else ["invalid_plan"]
        report["planner"] = {"steps": steps, "issues": issues, "passed": not issues}
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.prometheus_output:
        write_probe_metrics(args.prometheus_output, report["summary"], time.time(), report["fixture_sha256"][:12])
    print(json.dumps(report["summary"], ensure_ascii=False))
    return int(not all(row["passed"] for row in rows) or bool(report.get("planner", {}).get("issues")))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
