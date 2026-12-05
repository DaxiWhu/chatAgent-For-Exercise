#!/usr/bin/env python
"""agent 链路的本地基准：量「不依赖模型响应速度」的那一段。

它测什么、不测什么
==================
测：一次 ``run_agent`` 在我们的代码里花掉多少时间（会话装配、历史投影、护栏、
步骤收口、指标播报），以及在并发下这个开销怎么变。也测几个纯函数热路径
（注入扫描、历史投影、token 估算）—— 它们每次都跑，且是纯本机计算。

**不测**：端到端延迟与真实吞吐。那由上游模型的响应速度决定（秒级），
本机量出来的是毫秒级，两者差两三个数量级。端到端见 ``scripts/load_test.py``。

为什么这个区分重要
==================
把"本机每秒 2000 次 run"当成"服务能扛 2000 QPS"是最容易犯的错：真实瓶颈在
模型供应商的并发配额上。反过来，若框架开销本身被判为瓶颈（比如历史投影
退化成 O(n²)），那才是真问题，且与模型无关。

模型用 ``ScriptedModel``（``tests/_agents_testkit.py``）：不联网、不花钱、
可复现。它返回的速度就是"模型零延迟"，所以这里读到的是**框架开销的上界占比**
（真实请求里这部分会被模型延迟摊薄）。

用法
====
    python scripts/bench_agent.py                 # 默认规模
    python scripts/bench_agent.py --n 500         # 调大样本
    python scripts/bench_agent.py --json          # 机器可读
    python scripts/bench_agent.py --check         # 只断言不变量的门禁（失败退出 1）

``--check`` 断言的是**机器无关**的三条（绝对耗时跨机器不可比，不做阈值）：

  1. 内存不随运行次数增长（400 次 run 的 RSS 增量 < 64MB）；
  2. 并发下每次 run 仍然只算自己的账（64 次 run / 并发 16 ⇒ 全部答案正确、
     每次都只播报 1 次模型调用）；
  3. 注入扫描对长文本不会退化到秒级（64KB 文本 < 1s，防正则回溯爆炸）。
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import os
import platform
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

#: 基准必须在"裸环境"下跑：开发机 ``.env`` 里的 DB/Redis/自定义模型 Key 会让
#: 这里量到数据库连接或网络往返。与 ``scripts/bench_local.py`` 同一口径。
os.environ["DB_URL"] = ""
for _k in ("REDIS_URL", "AGENT_LLM_MODEL", "AGENT_LLM_API_KEY", "AGENT_LLM_API_BASE"):
    os.environ.pop(_k, None)

#: HTTP 段要 import ``app.main``：它会校验 agent 链路就绪（缺 Key 直接拒绝导入）。
#: 这里给一个**假** Key —— 基准只打健康检查与 401 路径，一次模型调用都不会发生。
os.environ.setdefault("LLM_API_KEY", "sk-bench-not-real")
#: 关掉按 IP 的限流：否则同一进程连续打两百次会被判 429，量到的是限流器不是框架。
os.environ["RATE_LIMIT_ENABLED"] = "0"

#: 资产目录指向不存在的路径：基准不写盘（沙箱里临时目录建不了子目录）。
_NO_SUCH_ASSETS = ROOT / "tests" / "_no_such_assets"

#: 单轮提问（长度接近真实用户问题，避免量到空串的特殊路径）。
_PROMPT = "限流的判定值是怎么计算的？和令牌桶有什么差别，各自适合什么场景？"

#: 注入扫描用的"正常长文本"与"命中文本"。
_BENIGN = "限流采用加权滑动窗口：判定值 = 上一窗口计数 × 剩余比例 + 当前窗口计数。" * 40


def _repo():
    """延迟导入：让 ``--help`` 与 ``--json`` 的失败信息不被 import 错误盖住。

    顺手关掉 SDK 的 trace 导出：没有 ``OPENAI_API_KEY`` 时它每次调用都打一行
    "skipping trace export"，在两千次样本里会把输出淹掉，且本身没有意义
    （这里没有真实调用可追踪）。
    """
    from agents import set_tracing_disabled  # type: ignore[import-not-found]

    from src.agents.context import AgentStats, TaskContext
    from src.agents.runner import run_agent
    from tests._agents_testkit import ScriptedModel, say
    from tests.test_agents_pipeline import ENTRY_AGENT

    set_tracing_disabled(True)
    return AgentStats, TaskContext, run_agent, ScriptedModel, say, ENTRY_AGENT


def _ctx(TaskContext, AgentStats):
    """每次运行一个新的上下文 —— 真实请求就是一个请求一个 ``TaskContext``。"""
    return TaskContext(docs_dir="", asset_dir=_NO_SUCH_ASSETS, stats=AgentStats())


def _latency(values: list[float]) -> dict:
    """分位数用最近邻法（与 ``scripts/load_test.py`` 同一实现口径）。"""
    if not values:
        return {"p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "mean_ms": 0.0}
    s = sorted(values)

    def pct(p: float) -> float:
        k = max(0, min(len(s) - 1, int(round((p / 100.0) * len(s) + 0.5)) - 1))
        return s[k] * 1000.0

    return {
        "p50_ms": pct(50),
        "p95_ms": pct(95),
        "p99_ms": pct(99),
        "mean_ms": statistics.fmean(values) * 1000.0,
    }


# --------------------------------------------------------------------------- #
# ① 串行：单次 run 的框架开销
# --------------------------------------------------------------------------- #
def bench_agent_run(n: int) -> dict:
    """串行跑 n 次 ``run_agent``，返回单次耗时与吞吐。

    一次 run 包含：``TaskContext`` 构造、会话装配（无后端 ⇒ 跳过）、输入条目
    拼装、模型调用（脚本模型，零延迟）、步骤收口、指标播报。真实请求里
    模型延迟（秒级）会盖住这部分，所以这里量的是"我们自己花掉多少"。
    """
    AgentStats, TaskContext, run_agent, ScriptedModel, say, ENTRY_AGENT = _repo()
    model = ScriptedModel([say("答")] * (n + 2))
    latencies: list[float] = []

    async def _seq() -> None:
        # 前 2 次不计时：首次 run 要付模块惰性导入（tokenizer、conversation 装配）
        # 的钱，那是一次性成本，混进样本会把均值与 P95 一起顶歪。
        for i in range(n + 2):
            ctx = _ctx(TaskContext, AgentStats)
            t0 = time.perf_counter()
            out = await run_agent(ENTRY_AGENT, prompt=_PROMPT, context=ctx, model=model)
            if i >= 2:
                latencies.append(time.perf_counter() - t0)
            if out.answer != "答":  # pragma: no cover  基准里的自检，错了立刻停
                raise SystemExit(f"基准自检失败：答案异常 {out.answer!r}")

    t0 = time.perf_counter()
    asyncio.run(_seq())
    total = time.perf_counter() - t0
    model.assert_complete()
    measured = sum(latencies) or total
    out = {
        "n": n,
        "total_s": total,
        "us_per_op": (measured / n) * 1e6,
        "ops_per_s": n / measured if measured > 0 else float("inf"),
    }
    out.update(_latency(latencies))
    return out


# --------------------------------------------------------------------------- #
# ② 并发：asyncio 下吞吐与延迟怎么变
# --------------------------------------------------------------------------- #
def bench_agent_concurrent(n: int, concurrency: int) -> dict:
    """n 次 run，同时最多 ``concurrency`` 个在飞（``asyncio.Semaphore``）。

    ``run_agent`` 是协程且模型零延迟 ⇒ 同一事件循环里并发只会增加**排队**与
    上下文切换，不会真的并行。所以这里的吞吐上限基本等于串行吞吐 —— 这正是
    "框架开销不是靠加并发解决的"的证据。真实收益来自模型调用期间的 in-flight
    重叠（那是网络 IO），本基准刻意不模拟。
    """
    AgentStats, TaskContext, run_agent, ScriptedModel, say, ENTRY_AGENT = _repo()
    latencies: list[float] = []

    async def _one() -> None:
        model = ScriptedModel([say("答")])
        ctx = _ctx(TaskContext, AgentStats)
        t0 = time.perf_counter()
        out = await run_agent(ENTRY_AGENT, prompt=_PROMPT, context=ctx, model=model)
        latencies.append(time.perf_counter() - t0)
        if out.answer != "答":  # pragma: no cover
            raise SystemExit(f"基准自检失败：答案异常 {out.answer!r}")

    async def _many() -> None:
        sem = asyncio.Semaphore(concurrency)

        async def _guarded() -> None:
            async with sem:
                await _one()

        await asyncio.gather(*(_guarded() for _ in range(n)))

    t0 = time.perf_counter()
    asyncio.run(_many())
    total = time.perf_counter() - t0
    out = {
        "n": n,
        "concurrency": concurrency,
        "total_s": total,
        "us_per_op": (total / n) * 1e6,
        "ops_per_s": n / total if total > 0 else float("inf"),
    }
    out.update(_latency(latencies))
    return out


# --------------------------------------------------------------------------- #
# ③ 纯函数热路径：注入扫描 / 历史投影 / token 估算
# --------------------------------------------------------------------------- #
def bench_guard_scan(n: int, size_kb: int = 4) -> dict:
    """注入扫描：每次都跑（用户输入 + 每段检索上下文），且是正则匹配。

    关注点是**不会回溯爆炸**：命中模式里若写了嵌套量词，一段 64KB 的检索上下文
    就能把 CPU 钉住几十秒（单请求，不可中断）。所以这项的绝对值要随文本长度
    **线性**增长，长文本也不该跳到秒级。
    """
    from src.rag import guard

    text = _BENIGN * max(1, (size_kb * 1024) // len(_BENIGN.encode("utf-8")))

    def run(k: int) -> None:
        for _ in range(k):
            guard.scan(text)

    t0 = time.perf_counter()
    run(n)
    dt = time.perf_counter() - t0
    return {
        "n": n,
        "size_kb": size_kb,
        "total_s": dt,
        "us_per_op": (dt / n) * 1e6,
        "ops_per_s": n / dt if dt > 0 else float("inf"),
        "us_per_kb": (dt / n) * 1e6 / max(1, size_kb),
    }


def bench_guard_wrap(n: int) -> dict:
    """``wrap_context``：把检索结果包上边界（含一次扫描 + 拼接）。"""
    from src.rag import guard

    body = "".join(f"[{i}] 来源（第 {i} 页）\n{_BENIGN[:600]}\n\n" for i in range(1, 6))

    t0 = time.perf_counter()
    for _ in range(n):
        guard.wrap_context(body)
    dt = time.perf_counter() - t0
    return {
        "n": n,
        "total_s": dt,
        "us_per_op": (dt / n) * 1e6,
        "ops_per_s": n / dt if dt > 0 else float("inf"),
    }


def bench_projection(n: int, items: int = 400) -> dict:
    """历史投影：压过之后每轮取历史都要算一遍（摘要 + 未覆盖原文）。

    它必须**只读 + 幂等**（见 ``compaction.project_history`` 的 docstring）；
    每次取历史都跑一次，所以退化成 O(n²) 会直接体现在每轮延迟上。
    """
    from src.agents import compaction

    history = [{"role": "user" if i % 2 == 0 else "assistant",
                "content": f"第 {i} 条消息，内容略。"} for i in range(items)]
    record = {"summary": "之前讨论过限流、配额与检索口径。" * 20,
              "covered_items": items - 20}

    t0 = time.perf_counter()
    for _ in range(n):
        out = compaction.project_history(history, record)
        if len(out) <= 1:  # pragma: no cover
            raise SystemExit("基准自检失败：投影结果为空")
    dt = time.perf_counter() - t0
    return {
        "n": n,
        "items": items,
        "total_s": dt,
        "us_per_op": (dt / n) * 1e6,
        "ops_per_s": n / dt if dt > 0 else float("inf"),
    }


def bench_token_count(n: int) -> dict:
    """token 估算：历史预算每轮都要对整份历史数一遍。"""
    from src.agents import history_budget

    text = _BENIGN * 4

    t0 = time.perf_counter()
    for _ in range(n):
        history_budget.count_tokens(text)
    dt = time.perf_counter() - t0
    return {
        "n": n,
        "chars": len(text),
        "total_s": dt,
        "us_per_op": (dt / n) * 1e6,
        "ops_per_s": n / dt if dt > 0 else float("inf"),
    }


# --------------------------------------------------------------------------- #
# ⑤ HTTP 框架开销：同一个进程内直接打 ASGI 应用
# --------------------------------------------------------------------------- #
def bench_http(n: int, path: str, *, method: str = "GET", payload: dict | None = None,
               concurrency: int = 1) -> dict:
    """ASGITransport 直打应用：量"请求进来、业务逻辑之前/之后"的框架开销。

    端点各有用途：

    * ``/health/live`` —— 探针路径的下限（只过中间件栈）；
    * ``/metrics`` —— Prometheus 抓取时的序列化开销（随指标基数增长）；
    * ``POST /v1/chat`` 不带凭证 —— 只量到 401 为止（鉴权失败是最早返回的分支），
      不含模型，也不含 SSE。

    它**不含**网络栈与 uvicorn 的 HTTP 解析（ASGITransport 直接调应用），所以
    真实实例的吞吐会低于这里；要看真实数字用 ``scripts/load_test.py``。
    """
    import httpx

    from app.main import app

    async def _many() -> tuple[list[float], dict[int, int]]:
        lat: list[float] = []
        codes: dict[int, int] = {}
        sem = asyncio.Semaphore(concurrency)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://bench") as client:
            # 预热一次：首个请求要付路由表构建与中间件懒初始化的钱。
            await client.get("/health/live")

            async def _one() -> None:
                async with sem:
                    t0 = time.perf_counter()
                    r = (await client.get(path) if method == "GET"
                         else await client.post(path, json=payload))
                    lat.append(time.perf_counter() - t0)
                    codes[r.status_code] = codes.get(r.status_code, 0) + 1

            await asyncio.gather(*(_one() for _ in range(n)))
        return lat, codes

    t0 = time.perf_counter()
    lat, codes = asyncio.run(_many())
    total = time.perf_counter() - t0
    out = {
        "n": n,
        "path": f"{method} {path}",
        "concurrency": concurrency,
        "total_s": total,
        "us_per_op": (total / n) * 1e6,
        "ops_per_s": n / total if total > 0 else float("inf"),
        "status_codes": {str(k): v for k, v in sorted(codes.items())},
    }
    out.update(_latency(lat))
    return out


# --------------------------------------------------------------------------- #
# ⑥ 内存：跑很多次之后 RSS 还在不在原地
# --------------------------------------------------------------------------- #
def bench_memory(n: int = 400) -> dict:
    """n 次 run 前后的 RSS 增量 + 单次 run 的 tracemalloc 峰值。

    "每次请求泄漏一个上下文对象"在功能测试里完全看不出来（答案都对），
    只会在压测几小时后表现为 RSS 单调上涨。这里用一个粗但有判别力的门：
    增量若随 n 线性增长，就说明有东西被留住了。
    """
    import tracemalloc

    import psutil

    AgentStats, TaskContext, run_agent, ScriptedModel, say, ENTRY_AGENT = _repo()
    proc = psutil.Process()

    gc.collect()
    rss_before = proc.memory_info().rss
    tracemalloc.start()
    model = ScriptedModel([say("答")] * n)

    async def _seq() -> None:
        for _ in range(n):
            await run_agent(ENTRY_AGENT, prompt=_PROMPT,
                            context=_ctx(TaskContext, AgentStats), model=model)

    asyncio.run(_seq())
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    gc.collect()
    rss_after = proc.memory_info().rss
    model.assert_complete()
    return {
        "n": n,
        "rss_before_mb": rss_before / 1024 / 1024,
        "rss_after_mb": rss_after / 1024 / 1024,
        "rss_delta_mb": (rss_after - rss_before) / 1024 / 1024,
        "peak_kb_per_run": peak / 1024 / n,
        "n_after": n,
    }


# --------------------------------------------------------------------------- #
# ⑤ 门禁：只断言机器无关的不变量
# --------------------------------------------------------------------------- #
def check_invariants(n: int) -> tuple[list[str], dict]:
    """返回 (问题清单, 数据)。清单为空 = 通过。"""
    problems: list[str] = []
    data: dict = {}

    mem = bench_memory(max(50, n))
    data["memory"] = mem
    if mem["rss_delta_mb"] > 64:
        problems.append(
            f"内存：{mem['n']} 次 run 后 RSS 涨了 {mem['rss_delta_mb']:.1f}MB"
            "（上限 64MB）—— 每次运行都可能留下了对象，压测几小时后会表现为 RSS 单调上涨")

    from src import observability
    from tests.test_agent_concurrency import _RecordingSink

    saved = observability.get_sink()
    rec = _RecordingSink()
    observability.set_sink(rec)
    try:
        AgentStats, TaskContext, run_agent, ScriptedModel, say, ENTRY_AGENT = _repo()

        async def _burst() -> list[str]:
            async def _one(i: int) -> str:
                m = ScriptedModel([say(f"答{i}")])
                out = await run_agent(ENTRY_AGENT, prompt=f"问题 {i}",
                                      context=_ctx(TaskContext, AgentStats), model=m)
                return out.answer

            sem = asyncio.Semaphore(16)

            async def _guarded(i: int) -> str:
                async with sem:
                    return await _one(i)

            return await asyncio.gather(*(_guarded(i) for i in range(64)))

        answers = asyncio.run(_burst())
    finally:
        observability.set_sink(saved)

    data["concurrent_answers_ok"] = len(set(answers)) == 64
    calls = rec.values("agent_model_calls")
    data["concurrent_model_calls"] = calls
    if len(set(answers)) != 64:
        problems.append("并发：64 次 run 的答案有重复 —— 上下文被共享了")
    if len(calls) != 64 or set(calls) != {1.0}:
        problems.append(
            f"并发：每次 run 应播报 1 次模型调用，实际 {sorted(set(calls))}"
            f"（样本 {len(calls)} 条）—— 读数在 run 之间串了")

    scan = bench_guard_scan(20, size_kb=64)
    data["guard_scan_64kb_us"] = scan["us_per_op"]
    if scan["us_per_op"] > 1_000_000:
        problems.append(
            f"注入扫描：64KB 文本单次 {scan['us_per_op'] / 1000:.1f}ms"
            "（上限 1000ms）—— 疑似正则回溯爆炸，一段被投毒的长上下文即可钉住 CPU")
    return problems, data


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _print_table(rows: list[tuple]) -> None:
    widths = [max(len(str(r[i])) for r in rows) for i in range(len(rows[0]))]
    for i, r in enumerate(rows):
        line = "  ".join(str(c).ljust(w) for c, w in zip(r, widths))
        print(line)
        if i == 0:
            print("  ".join("-" * w for w in widths))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--n", type=int, default=200, help="串行样本量（默认 200）")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    ap.add_argument("--check", action="store_true", help="只跑不变量门禁")
    args = ap.parse_args(argv)

    # Windows 控制台默认 cp936，中文表格会变成乱码（读报告的人会以为脚本坏了）。
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001  老 Python / 被重定向到不支持 reconfigure 的对象
        pass

    if args.check:
        problems, data = check_invariants(args.n)
        if args.json:
            print(json.dumps({"ok": not problems, "problems": problems, "data": data},
                             ensure_ascii=False, indent=2))
        elif problems:
            print("不变量未通过：")
            for p in problems:
                print(f"  - {p}")
        else:
            print("不变量通过：内存不增长、并发读数不串、扫描不会回溯爆炸")
        return 1 if problems else 0

    n = args.n
    t0 = time.perf_counter()
    seq = bench_agent_run(n)
    conc = [bench_agent_concurrent(n, c) for c in (1, 4, 16) if c <= max(1, n)]
    http_n = max(20, min(n, 200))
    http = [
        bench_http(http_n, "/health/live"),
        bench_http(http_n, "/metrics"),
        bench_http(http_n, "/v1/chat", method="POST",
                   payload={"thread_id": "bench-thread", "message": "你好"}),
        bench_http(http_n, "/health/live", concurrency=16),
    ]
    scan4 = bench_guard_scan(200, size_kb=4)
    scan64 = bench_guard_scan(20, size_kb=64)
    wrap = bench_guard_wrap(500)
    proj = bench_projection(2000)
    tok = bench_token_count(500)
    mem = bench_memory(max(50, n))
    elapsed = time.perf_counter() - t0

    result = {
        "env": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "cpus": os.cpu_count(),
        },
        "bench": {
            "agent_run": seq,
            "agent_concurrent": {f"c{c['concurrency']}": c for c in conc},
            "http": {f"{h['path']}|c{h['concurrency']}": h for h in http},
            "guard_scan_4kb": scan4,
            "guard_scan_64kb": scan64,
            "guard_wrap_5chunks": wrap,
            "history_projection_400": proj,
            "token_count_8kb": tok,
            "memory": mem,
        },
        "elapsed_s": elapsed,
    }

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print(f"环境：Python {result['env']['python']} / {result['env']['platform']} / "
          f"{result['env']['cpus']} 核")
    print(f"样本：串行 {n} 次；并发 1/4/16 各 {n} 次；扫描 4KB×200、64KB×20；"
          f"投影 400 条×2000；token 8KB×500；内存 {mem['n']} 次\n")

    rows = [("基准", "单次", "吞吐", "P50", "P95", "P99")]
    rows.append(("agent run（串行，模型零延迟）",
                 f"{seq['us_per_op']:.0f} μs", f"{seq['ops_per_s']:.0f}/s",
                 f"{seq['p50_ms']:.2f} ms", f"{seq['p95_ms']:.2f} ms",
                 f"{seq['p99_ms']:.2f} ms"))
    for c in conc:
        rows.append((f"agent run（并发 {c['concurrency']}）",
                     f"{c['us_per_op']:.0f} μs", f"{c['ops_per_s']:.0f}/s",
                     f"{c['p50_ms']:.2f} ms", f"{c['p95_ms']:.2f} ms",
                     f"{c['p99_ms']:.2f} ms"))
    rows.append(("注入扫描（4KB 正常文本）", f"{scan4['us_per_op']:.0f} μs",
                 f"{scan4['ops_per_s']:.0f}/s", "", "", ""))
    rows.append(("注入扫描（64KB 正常文本）", f"{scan64['us_per_op']:.0f} μs",
                 f"{scan64['ops_per_s']:.0f}/s", "", "", ""))
    rows.append(("wrap_context（5 段检索）", f"{wrap['us_per_op']:.0f} μs",
                 f"{wrap['ops_per_s']:.0f}/s", "", "", ""))
    rows.append(("历史投影（400 条）", f"{proj['us_per_op']:.0f} μs",
                 f"{proj['ops_per_s']:.0f}/s", "", "", ""))
    rows.append(("token 估算（8KB）", f"{tok['us_per_op']:.0f} μs",
                 f"{tok['ops_per_s']:.0f}/s", "", "", ""))
    _print_table(rows)

    print()
    http_rows = [("HTTP 端点（同进程 ASGI）", "单次", "吞吐", "P50", "P95", "P99")]
    for h in http:
        http_rows.append((f"{h['path']}（并发 {h['concurrency']}）",
                          f"{h['us_per_op']:.0f} μs", f"{h['ops_per_s']:.0f}/s",
                          f"{h['p50_ms']:.2f} ms", f"{h['p95_ms']:.2f} ms",
                          f"{h['p99_ms']:.2f} ms"))
    _print_table(http_rows)
    print("  状态码：" + "；".join(f"{h['path']} → {h['status_codes']}" for h in http))

    print(f"\n内存：{mem['n']} 次 run 后 RSS {mem['rss_before_mb']:.1f}MB → "
          f"{mem['rss_after_mb']:.1f}MB（Δ {mem['rss_delta_mb']:+.1f}MB），"
          f"单次 run 的 tracemalloc 峰值 {mem['peak_kb_per_run']:.0f}KB")
    print(f"总耗时 {elapsed:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())