"""异常收尾之后写一句复盘 —— 让"这轮是怎么撞墙的"下次还能被想起。

要治的形态
---------
熔断/超限的一次运行，代价最高的信息不是"失败了"（指标上有），而是**它是怎么失败的**：
在哪个工具上连撞三次、同一个动作重复了多少遍。这条信息现在随运行一起蒸发，于是下一轮
（哪怕只隔几分钟）会从零开始把同一条弯路再走一遍。心得.md 的「记忆」一节把这件事写成
"任务结束加复盘，把弯路存成记忆"，这一条就是它的落地。

为什么是**确定性模板**、不是再调一次模型
------------------------------------
1. 熔断时刻通常已经在烧钱（撞了 token 预算 / 墙钟），再起一次模型调用是最不该做的事；
2. 模板产出的是一句**可核对**的话（工具名、次数都是日志里的事实），而模型复盘容易写出
   "下次要更仔细"这种没有回收价值的句子；
3. 可测：给定同一份 StepLog，产出的句子逐字节相同（见 tests）。

为什么默认关
-----------
它**会改变模型下一轮看到的东西**（写进长期记忆 ⇒ 注入）⇒ 按项目惯例默认 ``off``，
与 ``AGENT_MULTISTEP_GUARD`` / ``AGENT_TOOL_SELECT`` 同一条。打开它只需要
``AGENT_RETRO_MEMORY=on``（PRODUCTION_CONFIG.md 里给了推荐值）。

写失败怎么办：**只 warning**。复盘是"额外的礼物"，它不能反过来把一次已经收尾的运行
弄成异常 —— 熔断路径上再抛异常，用户会收到一条错误报告，比不写复盘糟得多。
"""

from __future__ import annotations

import logging

from .. import observability
from ..envutil import env_str
from . import memory

__all__ = ["EXIT_REASONS", "compose", "enabled", "note"]

#: 只有这几种收尾值得复盘：它们都是"没按预期收敛"，而且都不正常。
#: 刻意**不含** ``error``（那是 bug，该进告警而不是进记忆）与 ``awaiting_approval``
#: （那是在等人，不是失败）。
EXIT_REASONS = ("guard_stop", "token_budget", "run_timeout", "max_turns")

_ENDING = {
    "guard_stop": "被多步闸门判成跑偏并停掉",
    "token_budget": "撞到本轮 token 预算上限被迫停",
    "run_timeout": "超过本轮墙钟上限被迫停",
    "max_turns": "轮次烧完仍未收敛",
}

#: 一句记忆的硬上限。记忆是**每轮都要注入**的东西，长一句就是每轮多付一次。
_MAX_CHARS = 200
#: 目标最多留这么长：记忆要能"认得出来是哪件事"，不需要复述整段需求。
_MAX_GOAL_CHARS = 80
#: 同一动作重复到这个次数才算"弯路"（与 ``steps`` 里判重复的口径同量级）。
_REPEAT_NOISE = 3


def enabled() -> bool:
    """``AGENT_RETRO_MEMORY``：``off``（默认）/ ``on``。"""
    raw = (env_str("AGENT_RETRO_MEMORY", "off") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _clip(text: str, limit: int) -> str:
    body = " ".join((text or "").split())
    return body if len(body) <= limit else body[: max(0, limit - 1)] + "…"


def _goal(context) -> str:
    """这一轮的目标（``context.goal`` 由 runner 在运行开始时定格）。

    为空就放弃写复盘：一句"上次做「」时…"的记忆既认不出是哪件事，也没法在下次
    注入时判断该不该参考它 —— 垃圾记忆比没有记忆更贵（它每轮都要注入一次）。
    """
    return _clip(str(getattr(context, "goal", "") or ""), _MAX_GOAL_CHARS)


def _stuck(steps) -> tuple[str, int]:
    """失败最多的工具（工具名, 次数）。没有失败 ⇒ ``("", 0)``。"""
    counts: dict[str, int] = {}
    for step in getattr(steps, "steps", ()) or ():
        if getattr(step, "status", "") == "failed":
            name = str(getattr(step, "tool", "") or "")
            if name:
                counts[name] = counts.get(name, 0) + 1
    if not counts:
        return "", 0
    name = max(counts, key=lambda key: (counts[key], key))
    return name, counts[name]


def compose(*, goal: str, exit_reason: str, stuck_tool: str = "", stuck_times: int = 0,
            max_repeat: int = 0, tool_calls: int = 0, problem: str = "", detailed: bool = True) -> str:
    """把"哪件事 + 怎么停的 + 卡在哪"写成一句自足的话（确定性，可测）。

    "自足"是硬要求：记忆会在**很久以后**、**另一个话题**下被注入，那时上下文里没有
    这一轮的痕迹。所以句子必须自带目标，不能写"刚才那个任务"。
    """
    ending = _ENDING.get(exit_reason, "没能正常收敛")
    if exit_reason == "guard_stop" and problem:
        ending = {"loop": "因重复动作而停止", "stuck": "因连续无进展而停止",
                  "off_track": "因执行偏离任务目标而停止"}.get(problem, "因继续执行风险而停止")
    goal = _clip(goal, _MAX_GOAL_CHARS)
    if stuck_tool and stuck_times:
        detail = f"主要卡在 `{stuck_tool}`" + (f"（失败 {stuck_times} 次）" if detailed else "")
        advice = f"下次先确认 `{stuck_tool}` 的参数与前置条件，再决定要不要用它"
    elif max_repeat >= _REPEAT_NOISE:
        detail = f"同一个动作重复了 {max_repeat} 次" if detailed else "多次重复同一个动作"
        advice = "下次换个做法，而不是把同一个动作再试一遍"
    else:
        detail = (f"整轮调用了 {tool_calls} 次工具仍没收口" if detailed else "调用工具后仍未收口"
                  ) if tool_calls else "没有留下任何动作痕迹"
        advice = "下次先把目标拆成有验收标准的几步再动手"
    text = f"上次做「{goal}」时，{ending}：{detail}。{advice}。"
    return _clip(text, _MAX_CHARS)


def note(context, *, exit_reason: str) -> str:
    """运行收尾时调用一次。返回写入的记忆 id；没写返回空串（原因进指标）。"""
    if exit_reason not in EXIT_REASONS:
        observability.counter("agent_retro_skipped_total", reason="normal")
        return ""
    if not enabled():
        observability.counter("agent_retro_skipped_total", reason="disabled")
        return ""
    owner = str(getattr(context, "owner_key", "") or "").strip()
    if not owner:
        # 不能归属到人的记忆没有意义：它会在下一次注入时找不到"该给谁看"。
        observability.counter("agent_retro_skipped_total", reason="no_owner")
        return ""
    goal = _goal(context)
    if not goal:
        observability.counter("agent_retro_skipped_total", reason="no_goal")
        return ""
    steps = getattr(context, "steps", None)
    failed = [step for step in getattr(steps, "steps", ()) if getattr(step, "status", "") == "failed"]
    if (exit_reason in ("guard_stop", "max_turns") and failed
            and all(getattr(step, "reason", "") == "bad_args" for step in failed)):
        observability.counter("agent_retro_skipped_total", reason="parameter_errors")
        return ""
    stuck_tool, stuck_times = _stuck(steps)
    try:
        max_repeat = int(getattr(steps, "max_repeat", lambda: 0)() or 0)
    except Exception:  # noqa: BLE001 —— 复盘不该因为"算不出重复次数"而失败
        max_repeat = 0
    text = compose(
        goal=goal,
        exit_reason=exit_reason,
        stuck_tool=stuck_tool,
        stuck_times=stuck_times,
        max_repeat=max_repeat,
        tool_calls=int(getattr(getattr(context, "stats", None), "tool_calls", 0) or 0),
        problem=str(getattr(getattr(context, "reflection", None), "last_problem", "") or ""),
        detailed=False,
    )
    try:
        result = memory.remember_memory(
            owner_key=owner,
            content=text,
            kind="feedback",
            tenant=str(getattr(context, "tenant", "") or ""),
            source_thread=str(getattr(context, "thread_id", "") or ""),
            source="retro",
        )
    except Exception as e:  # noqa: BLE001 —— 熔断路径上再抛异常，用户会收到错误报告
        logging.warning("复盘记忆写入失败（已忽略）：%s", e)
        observability.counter("agent_retro_skipped_total", reason="error")
        return ""
    if not result.get("ok"):
        observability.counter("agent_retro_skipped_total",
                              reason=str(result.get("reason") or "unknown"))
        return ""
    observability.counter("agent_retro_written_total", exit_reason=exit_reason)
    logging.info("已写入复盘记忆（%s）：%s", exit_reason, text)
    return str(result.get("id") or "")
