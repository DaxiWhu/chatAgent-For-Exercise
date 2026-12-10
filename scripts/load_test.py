"""并发压测 + **断连止损验证**。

它能回答两个问题
--------------
1. 这个实例在并发下能扛多少？（吞吐、P95/P99、错误率）
2. 客户端中途断开时，服务端是否真的停止生成？（**省钱**的直接验证）

第 2 点是本脚本相对普通压测工具的价值所在：普通压测只会报"我这边断了"，
而这里会在压测前后各拉一次 `/metrics`，比对 `client_disconnected_total` 与
`llm_tokens_total` 的增量，**由服务端指标证实**止损真的发生了。

⚠️ 压测前必读
------------
- **默认打 `/health/live`**：不花钱、不触发检索，用来量连接与框架开销。
- 打 `/v1/chat` 必须显式加 `--endpoint chat --yes-spend` —— 它会真的调用大模型
  并产生费用。
- 应用层有按 IP 的限流（默认 120/分钟）。压测**必然**会撞上它，所以：
      RATE_LIMIT_ENABLED=0 python -m app.serve      # 压测期间关掉
  否则你量到的是限流器，不是服务能力。脚本会把 429 单独统计出来提醒你。

用法
----
    # 凭证：从环境变量取（推荐）—— 账号密码换 JWT，见 scripts/script_auth.py
    export AGENT_SCRIPT_USER=svc-loadtest AGENT_SCRIPT_PASSWORD='...'

    # 轻量：连接与框架开销（不花钱）
    python scripts/load_test.py --requests 500 --concurrency 20

    # 真实对话：注意费用
    python scripts/load_test.py --endpoint chat --requests 20 --concurrency 4 --yes-spend

    # 断连止损验证：每个请求收到 3 个 token 就断开
    python scripts/load_test.py --endpoint chat --requests 10 --concurrency 2 \
        --disconnect-after 3 --yes-spend

⚠️ `--api-key` 已**整体删除**（2026-10-05）：那条路径分不出身份、撤不掉、
   租户由请求头自报，三条缺陷都是结构性的。现在**只有**账号密码换 JWT 一条路，
   传 `--api-key` 会被 argparse 直接拒掉（见 `scripts/script_auth.py` 文件头）。
"""

import argparse
import asyncio
import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4
import sys
import time

try:
    import httpx
except ImportError:  # pragma: no cover
    raise SystemExit("需要 httpx：pip install httpx") from None

# 兼容"python scripts/load_test.py"与"python -m scripts.load_test"两种跑法
try:
    import scripts.script_auth as script_auth
    from scripts.eval_business import matches
    from scripts.net import trust_env_for
except ImportError:  # pragma: no cover
    import script_auth
    from eval_business import matches
    from net import trust_env_for


def _pct(values, p):
    """取分位数（无数据返回 0）。用最近邻法，样本少时不会算出奇怪的值。"""
    if not values:
        return 0.0
    s = sorted(values)
    return s[max(0, math.ceil(p / 100 * len(s)) - 1)]


async def _fetch_metrics(client, base, headers) -> dict:
    """拉一次 /metrics，解析出 `指标名 -> 值`（只取单行无标签的样本）。

    失败返回空 dict（不影响压测本身）—— 指标是"证据"，缺了不该让压测跑不下去。
    """
    try:
        r = await client.get(base + "/metrics", headers=headers, timeout=10)
        if r.status_code != 200:
            return {}
        out = {}
        for line in r.text.splitlines():
            if not line or line.startswith("#") or "{" in line:
                continue
            parts = line.rsplit(" ", 1)
            if len(parts) == 2:
                try:
                    out[parts[0]] = float(parts[1])
                except ValueError:
                    pass
        return out
    except Exception:  # noqa: BLE001
        return {}


async def _hit_health(client, base, headers):
    """打一次存活探针，返回 (ok, 耗时, 状态码)。"""
    t0 = time.perf_counter()
    try:
        r = await client.get(base + "/health/live", timeout=15, headers=headers or None)
        return (200 <= r.status_code < 300, time.perf_counter() - t0, r.status_code)
    except Exception:  # noqa: BLE001
        return (False, time.perf_counter() - t0, 0)


@dataclass
class ChatResult:
    status: str
    seconds: float
    first_text: float | None
    chunks: int
    mode: str


async def _hit_chat(client, base, headers, thread_id, disconnect_after=None, turn=None):
    """Measure client-visible text and require a complete SSE terminal frame."""
    turn = turn or {"message": "请用一句话介绍你自己"}
    payload = {"thread_id": thread_id, "message": turn["message"]}
    started = time.perf_counter()
    first = None
    chunks = 0
    mode = "unknown"
    parts = []

    def result(status):
        return ChatResult(status, time.perf_counter() - started, first, chunks, mode)

    try:
        async with asyncio.timeout(120), client.stream(
            "POST", base + "/v1/chat", json=payload,
            headers={**headers, "X-Report-Delivery-Mode": "1"}, timeout=120,
        ) as response:
            if response.status_code != 200:
                return result(f"http_{response.status_code}")
            event = ""
            data = []
            failure = ""
            terminal = None
            async for line in response.aiter_lines():
                if line.startswith("event:"):
                    event = line[6:].lstrip(" ")
                elif line.startswith("data:"):
                    value = line[5:]
                    data.append(value.removeprefix(" "))
                elif line == "":
                    body = "\n".join(data)
                    if terminal is not None and event:
                        return result("invalid_event")
                    if event == "token" and body:
                        chunks += 1
                        parts.append(body)
                        if first is None and body.strip():
                            first = time.perf_counter() - started
                        if disconnect_after and chunks >= disconnect_after:
                            return result("disconnected")
                    elif event == "delivery_mode" and body in {"stream", "buffered"}:
                        mode = body
                    elif event in {"timeout", "error", "need_review", "stopped",
                                   "budget_exceeded", "guardrail_blocked"}:
                        failure = failure or event
                    elif event == "task_outcome":
                        outcome = json.loads(body)["outcome"]
                        if outcome in {"partial", "manual", "failed"}:
                            failure = failure or outcome
                        elif outcome != "delivered":
                            failure = failure or "unknown_outcome"
                    elif event == "done":
                        if failure:
                            terminal = result(failure)
                        elif first is None:
                            terminal = result("empty")
                        else:
                            answer = "".join(parts).strip()
                            if "expected_json" in turn:
                                accepted = matches(answer, turn["expected_json"])
                                terminal = result("verified" if accepted else "wrong_answer")
                            elif "expected" in turn:
                                accepted = re.fullmatch(turn["expected"], answer)
                                terminal = result("verified" if accepted else "wrong_answer")
                            else:
                                terminal = result("delivered")
                    event, data = "", []
            # Read through EOF so server settlement is not interrupted by the load client.
            return result(failure) if failure else terminal or result("missing_terminal")
    except (TimeoutError, httpx.TimeoutException):
        return result("client_timeout")
    except httpx.HTTPError:
        return result("transport_error")
    except (ValueError, KeyError, TypeError):
        return result("invalid_event")


def _resolve_headers(base: str, args) -> dict:
    """决定所有请求用的请求头：**登录换令牌**（唯一路径）。

    ⚠️ 2026-10-05：`--api-key` 与 `X-API-Key` 已整体删除（共享密钥路径不复存在）。
    现在只有一种拿凭证的方式 —— 服务账号 + 密码换 JWT。它顺带解决了压测的一个
    老问题：租户来自**令牌载荷**，所以压测跑的是该账号真实所属的租户，
    不会因为漏传 `--tenant` 而把流量打到错误的租户桶里。
    """
    user, password = script_auth.require_credentials(args.user)
    data = script_auth.login(base, user, password)
    token = str(data.get("access_token") or "")
    if not token:
        raise SystemExit(f"登录响应里没有 access_token：{data}")
    print(f"已用服务账号 {data.get('user') or user} 登录换令牌"
          f"（tenant={data.get('tenant') or '（无）'}，租户来自令牌载荷而非自报）。")
    return {"Authorization": f"Bearer {token}"}


async def run(args) -> int:
    """并发跑完所有请求并打印报告；返回进程退出码（0 = 无失败）。"""
    base = args.target.rstrip("/")
    headers = _resolve_headers(base, args)
    latencies, failures, rate_limited, total_tokens, disconnects = [], 0, 0, 0, 0
    run_id = uuid4().hex
    tasks = []
    scenarios = getattr(args, "scenarios", None) or {"chat": [None]}

    limits = httpx.Limits(max_connections=args.concurrency * 2,
                          max_keepalive_connections=args.concurrency)
    # 本地目标必须绕过系统代理，否则请求会被送到 HTTP_PROXY 去，
    # 结果要么 502（像"服务没起来"，其实请求根本没到服务），要么数字是"经代理的吞吐"
    # ——压测口径错了比直接失败更危险。远端目标仍让代理生效（企业网可能需要）。
    trust = trust_env_for(base)
    if not trust:
        print(f"目标 {base} 判定为本机地址：已禁用环境代理，直连测量。")
    async with httpx.AsyncClient(limits=limits, http2=False, trust_env=trust) as client:
        # ---- 压测前的指标基线：用来证明"断连止损真的发生了" ----
        before = await _fetch_metrics(client, base, headers)
        if not before:
            print("提示：拉不到 /metrics（可能未启用或不可达），断连止损将无法由服务端证实。")

        counter = {"n": 0}
        lock = asyncio.Lock()
        sem = asyncio.Semaphore(args.concurrency)

        async def worker(idx):
            nonlocal failures, rate_limited, total_tokens, disconnects
            while True:
                async with lock:
                    if counter["n"] >= args.requests:
                        return
                    counter["n"] += 1
                    n = counter["n"]
                async with sem:
                    if args.endpoint == "health":
                        ok, dt, code = await _hit_health(client, base, headers)
                        limited = code == 429
                        tokens, disc = 0, False
                    else:
                        name = list(scenarios)[(n - 1) % len(scenarios)]
                        task_start = time.perf_counter()
                        turns = []
                        for turn in scenarios[name]:
                            row = await _hit_chat(
                                client, base, headers, f"load-{run_id}-{n}",
                                disconnect_after=args.disconnect_after, turn=turn)
                            turns.append(row)
                            if row.status not in {"delivered", "verified"}:
                                break
                        status = turns[-1].status
                        if status == "verified" and any(row.status != "verified" for row in turns):
                            status = "delivered"
                        ok = status in {"delivered", "verified", "disconnected"}
                        limited = status == "http_429"
                        disc = status == "disconnected"
                        tokens = sum(row.chunks for row in turns)
                        dt = time.perf_counter() - task_start
                        tasks.append({"scenario": name, "attempt": n, "status": status,
                                      "seconds": dt, "turns": [asdict(row) for row in turns]})
                async with lock:
                    latencies.append(dt)
                    if limited:
                        rate_limited += 1
                    elif not ok:
                        failures += 1
                    total_tokens += tokens
                    if disc:
                        disconnects += 1

        t0 = time.perf_counter()
        await asyncio.gather(*[worker(i) for i in range(args.concurrency)])
        wall = time.perf_counter() - t0

        after = await _fetch_metrics(client, base, headers)

    # ---- 报告 ----
    done = len(latencies)
    print()
    print(f"目标      : {base}  端点={args.endpoint}  并发={args.concurrency}")
    print(f"请求总数  : {done}   墙钟={wall:.2f}s   吞吐={done / wall:.1f} req/s")
    print(f"成功      : {done - failures - rate_limited}   失败={failures}   被限流(429)={rate_limited}")
    print(f"延迟      : P50={_pct(latencies, 50) * 1000:.0f}ms  "
          f"P95={_pct(latencies, 95) * 1000:.0f}ms  "
          f"P99={_pct(latencies, 99) * 1000:.0f}ms  "
          f"max={max(latencies) * 1000:.0f}ms" if latencies else "延迟: 无数据")
    if args.endpoint == "chat":
        counts = Counter(task["status"] for task in tasks)
        requests = sum(len(task["turns"]) for task in tasks)
        print(f"HTTP 请求 : {requests}，{requests / wall:.2f} 请求/s")
        print(f"任务结局  : {dict(counts)}")
        if getattr(args, "scenarios", None):
            print(f"正确交付  : {counts['verified']}/{done}，{counts['verified'] / wall:.2f} 任务/s")
        print(f"正文分块  : 共 {total_tokens} 个 SSE 事件")
        by_mode = defaultdict(list)
        for task in tasks:
            for row in task["turns"]:
                by_mode[task["scenario"], row["mode"]].append(row)
        for (name, mode), rows in sorted(by_mode.items()):
            first = [row["first_text"] for row in rows if row["first_text"] is not None]
            complete = [row["seconds"] for row in rows
                        if row["status"] in {"verified", "delivered", "wrong_answer"}]
            for label, values in (("首段正文", first), ("完整响应", complete)):
                dist = "/".join(f"{_pct(values, p) * 1000:.0f}" for p in (50, 95, 99))
                print(f"{name}/{mode} {label} {len(values)}/{len(rows)}，P50/P95/P99 ms "
                      f"{dist if values else '无样本'}")
        first_within_five = sum(row["first_text"] is not None and row["first_text"] <= 5
                                for rows in by_mode.values() for row in rows)
        print(f"5 秒内可见正文（含无正文请求）: {first_within_five}/{requests}")
        if getattr(args, "output", None):
            args.output.write_text(json.dumps({
                "requests": requests, "seconds": wall,
                "concurrency": args.concurrency, "statuses": dict(counts),
                "tasks": sorted(tasks, key=lambda task: task["attempt"]),
            }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if rate_limited:
        print()
        print(f"⚠️ 有 {rate_limited} 个请求被限流（429）。本次量到的是**限流器**而不是服务能力。")
        print("   压测请先 `RATE_LIMIT_ENABLED=0 python -m app.serve` 再跑。")

    # ---- 断连止损的服务端证据 ----
    exit_code = 0 if failures == 0 and (args.endpoint != "chat" or not rate_limited) else 1
    if args.endpoint == "chat" and args.disconnect_after and before and after:
        d_disc = after.get("client_disconnected_total", 0) - before.get("client_disconnected_total", 0)
        d_tok = after.get("llm_tokens_total", 0) - before.get("llm_tokens_total", 0)
        print()
        print("断连止损核验（服务端指标增量）：")
        print(f"  client_disconnected_total  +{d_disc:.0f}   （客户端侧主动断开 {disconnects} 次）")
        print(f"  llm_tokens_total           +{d_tok:.0f}")
        if d_disc >= 1:
            print("  ⇒ ✓ 服务端确实观测到了断连（说明 is_disconnected 检测生效，不会继续白烧 token）")
        else:
            print("  ⇒ ✗ 服务端**没有**观测到断连：请检查请求是否真的提前关闭连接，"
                  "以及服务是否是旧版本（该能力 2026-09-28 才加入）")
            exit_code = 1
    return exit_code


def main(argv=None) -> int:
    """命令行入口。"""
    p = argparse.ArgumentParser(
        prog="python scripts/load_test.py",
        description="chatAgent 并发压测与断连止损验证",
    )
    p.add_argument("--target", default="http://localhost:8000", help="服务地址")
    p.add_argument("--endpoint", choices=("health", "chat"), default="health",
                   help="health（默认，不花钱）| chat（**会消耗模型额度**）")
    p.add_argument("--requests", type=int, default=200, help="总请求数")
    p.add_argument("--concurrency", type=int, default=10, help="并发数")
    p.add_argument("--user", default="",
                   help="脚本服务账号的用户名（默认取 AGENT_SCRIPT_USER；"
                        "密码只从 AGENT_SCRIPT_PASSWORD 读，避免进 shell history）")
    p.add_argument("--disconnect-after", type=int, default=None,
                   help="chat 场景：收到 N 个 token 后主动断开，用于验证止损")
    p.add_argument("--yes-spend", action="store_true",
                   help="打 chat 端点必须带此确认（会真的调用模型并产生费用）")
    p.add_argument("--scenarios", type=Path, help="JSON 对象，场景名对应若干轮 message/expected")
    p.add_argument("--output", type=Path, help="保存每次聊天尝试和原始计时")
    args = p.parse_args(argv)
    if args.scenarios:
        if args.endpoint != "chat" or args.disconnect_after:
            p.error("--scenarios 仅用于完整聊天压测")
        try:
            args.scenarios = json.loads(args.scenarios.read_text(encoding="utf-8"))
            if not isinstance(args.scenarios, dict) or not args.scenarios:
                raise ValueError("至少提供一个命名场景")
            for turns in args.scenarios.values():
                if not isinstance(turns, list) or not turns:
                    raise ValueError("每个场景至少一轮")
                for turn in turns:
                    if not isinstance(turn["message"], str) or not turn["message"].strip():
                        raise ValueError("message 不能为空")
                    if "expected_json" in turn:
                        if not isinstance(turn["expected_json"], dict):
                            raise ValueError("expected_json 应为对象")
                    else:
                        re.compile(turn["expected"])
        except (OSError, ValueError, TypeError, KeyError, re.error) as exc:
            p.error(f"场景文件无效：{exc}")

    if args.endpoint == "chat" and not args.yes_spend:
        raise SystemExit(
            "打 /v1/chat 会真实调用大模型并产生费用。确认请加 --yes-spend。\n"
            "（先用 --endpoint health 量连接层开销是不花钱的替代方案）"
        )
    if args.requests <= 0 or args.concurrency <= 0:
        raise SystemExit("--requests 与 --concurrency 必须为正数")

    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
