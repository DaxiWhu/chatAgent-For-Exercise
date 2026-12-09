"""计划修订的审批：按**已经发生的事实**裁定「这条新路还通不通向原目标」。

为什么要有它
------------
``plan.revise`` 只能守住机械边界：已完成的步骤不能改、``expect`` 必须可核对、标题
不能重名。守住这些之后，剩下的步骤仍然可以随便改 —— 而"随便改"里最危险的一种，
是把步骤换成**更容易达标的新目标**：原计划第 3 步是「把三个数据源的结论合成一张
对比表」，卡住后改成「说明三个数据源的差异」。两步都「可核对」，但后者已经在回答
另一个问题，交付出去用户拿到的是一份方向正确、内容错位的东西。

机械判据看不见这一层，因为它要的是**语义**：新路还指向原目标吗。所以这里只问一个
问题、只调一次模型、只要一个结论。

为什么是同步调用（不写成 async 工具）
------------------------------------
工具实现本来就跑在 ``toolpool`` 的独立线程里（``tools._isolated``），一次阻塞的
HTTP 往返占的只是那一个工具线程，**不会**停住事件循环。改成 ``async def`` 反而要
自己再 ``to_thread`` 一次，多一层没有收益的跳转。

为什么只在"实质性变更"时才送审
------------------------------
原样重述一遍计划（模型有时会这么做）不该花一次评审。判据是确定性的：把两份计划的
**未完成部分**按 ``(title, expect)`` 依次比一遍，全等就是没变。首建计划不送审 ——
那时还没有"旧路"可偏离。

三种结局与三个上限
------------------
* ``allow``：应用新计划，修订计数 +1；
* ``deny``：计划**逐字节不变**（计数不在 ``Plan`` 上，见下），只把理由回给执行者；
* ``unverified``：评审不可用（没配模型 / 超时 / 输出解析不了）⇒ **放行**并记账。

放行而不是拦下，是因为"评审挂了就把任务卡死"比"多放一次"更糟：交付检查点
（``reflection`` 的 ``delivery``）仍然是第二道防线。

三个上限防的是审批闸自己造成的死锁：单轮修订 ``MAX_REVISIONS`` 次；同一轮连续被拒
``MAX_CONSECUTIVE_DENY`` 次后放行并标 ``forced``；评审超时 ``8`` 秒。没有第一个，
"申请→被拒→换个写法再申请"能把轮次烧光；没有第二个，会出现"原路走不通、新路不让
改"的僵局。

为什么计数不放在 ``Plan`` 上
----------------------------
``deny`` 的语义是"计划保持原样"，而 ``Plan.as_dict()`` 会被写进 SSE 与审批快照 ——
把"被拒了几次"塞进去，等于每次拒绝都让计划变一次。所以计数挂在
``TaskContext.plan_review`` 上：它属于这一次运行，不属于计划本身。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from .. import observability
from ..envutil import env_float, env_str
from .plan import Plan

__all__ = [
    "MAX_CONSECUTIVE_DENY",
    "MAX_REVISIONS",
    "MIN_REASON_CHARS",
    "Decision",
    "ReviewState",
    "compose_evidence",
    "decide",
    "enabled",
    "material",
    "state",
]

MAX_REVISIONS = 5
"""一轮最多应用几次修订。被拒的尝试也占额度 —— 否则反复申请就能绕过它。"""

MAX_CONSECUTIVE_DENY = 2
"""同一轮连续被拒几次后放行。再拒下去就是"原路不通、新路不准走"的僵局。"""

MIN_REASON_CHARS = 8
"""申请理由的下限字数。比 ``plan.MIN_CHARS`` 高：它要引用一件**已经发生**的事，
"不行了""换个思路"这种等于没说，评审也就无从对照。"""

_DEFAULT_TIMEOUT = 8.0
"""评审超时（秒）。比反思的 20 秒短：它在关键路径上，执行者正在等它。"""

_MAX_ACTIONS = 10
_MAX_FAILURES = 6
_MAX_TEXT = 240

_JSON_OBJECT = re.compile(r"\{.*?\}", re.S)
"""从模型输出里取 JSON 对象（宽松：允许前后有客套话）。

不要求"整段就是一个 JSON"是有意的：要求严格格式时，模型偶尔会在前面加一句
"好的，我的判断是"，而那时**它其实已经给出了结论** —— 判成"解析失败"等于白花
一次调用，还会让本该被拒的修订被放行。
"""

_OFF_VALUES = frozenset({"off", "0", "false", "no", "disabled"})
_ON_VALUES = frozenset({"on", "1", "true", "yes", "enabled"})

_client: Any = None
_client_failed = False
_unknown_warned = False
_failure_logged = False


# --------------------------------------------------------------------------- #
# 开关与状态
# --------------------------------------------------------------------------- #
def enabled() -> bool:
    """审批闸是否启用（``AGENT_PLAN_REVIEW``，默认 ``on``）。

    默认开是为了兑现用户口径（2026-12-05）：计划修订必须有人裁定。默认关等于又造
    一份"代码在、没启用"，而那正是上一轮被指出的问题。
    """
    global _unknown_warned
    raw = env_str("AGENT_PLAN_REVIEW", "on").strip().lower()
    if raw in _OFF_VALUES:
        return False
    if raw not in _ON_VALUES and not _unknown_warned:
        _unknown_warned = True
        logging.warning(
            "AGENT_PLAN_REVIEW=%r 不认识 ⇒ 按 on 处理（可选值：on / off）", raw
        )
    return True


@dataclass
class ReviewState:
    """这一次运行里的修订记账（不随计划序列化，理由见模块说明）。"""

    revisions: int = 0
    denied: int = 0


def state(context: Any) -> ReviewState:
    """取（必要时创建）本轮的修订记账。"""
    current = getattr(context, "plan_review", None)
    if isinstance(current, ReviewState):
        return current
    fresh = ReviewState()
    try:
        context.plan_review = fresh
    except Exception:  # noqa: BLE001  上下文不可写（不该发生）：退化成一次性记账
        logging.debug("plan_review 状态挂不上去，本轮修订计数只在返回值里有效")
    return fresh


# --------------------------------------------------------------------------- #
# 实质性变更判定（确定性，不调模型）
# --------------------------------------------------------------------------- #
def _shape(plan: Plan) -> list[tuple[str, str]]:
    return [(s.title, s.expect) for s in plan.steps if s.status in ("pending", "doing")]


def material(existing: Plan, proposed: Plan) -> bool:
    """未完成部分是否有实质变化（标题、预期、增减、顺序，四项任一不同即算）。

    原样重述不送审：它既不改变任何东西，也不值得一次模型调用。
    """
    return _shape(existing) != _shape(proposed)


# --------------------------------------------------------------------------- #
# 证据（纯函数：单测可以直接钉住"给评审看什么"）
# --------------------------------------------------------------------------- #
def _clip(text: Any, limit: int = _MAX_TEXT) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _steps_of(context: Any) -> list[Any]:
    log = getattr(context, "steps", None)
    steps = getattr(log, "steps", None) or ()
    return list(steps)


def compose_evidence(
    *,
    goal: str,
    existing: Plan,
    proposed: Plan,
    reason: str,
    revisions: int = 0,
    denied: int = 0,
    actions: list[Any] | tuple[Any, ...] = (),
) -> str:
    """把"已经发生的事实 + 申请内容"拼成评审的输入。

    顺序是有意的：**先事实、后申请**。评审先看到目标与已经发生的事，再看执行者想
    怎么改 —— 反过来会先被提案的措辞带走。

    ``actions`` 里能信任的只有工具名、成败与错误文案（服务端记的流水）；``blocked``
    的文字与申请理由都是执行者写的，所以放在后面，并注明"可能与流水不符"。
    """
    counts = existing.counts()
    lines: list[str] = [
        f"原始目标：{_clip(goal, 500) or '（没有写目标）'}",
        "",
        (
            f"计划共 {len(existing.steps)} 步：已完成 {counts['done']} 步、"
            f"卡住 {counts['blocked']} 步、未收尾 {counts['pending'] + counts['doing']} 步。"
            f"本轮已修订 {revisions} 次，此前连续被拒 {denied} 次。"
        ),
        "",
        "已经收尾的步骤（执行者改不了，只能原样带过去）：",
    ]
    settled = [s for s in existing.steps if s.status in ("done", "blocked")]
    if settled:
        for step in settled:
            mark = "✓" if step.status == "done" else "!"
            lines.append(f"  {mark} {step.id}. {step.title} —— 结果：{_clip(step.result)}")
    else:
        lines.append("  （还没有步骤收尾）")

    failures = [s for s in actions if getattr(s, "status", "") == "failed"]
    if failures:
        lines += ["", "失败的动作（工具流水，执行者改不了）："]
        for step in failures[-_MAX_FAILURES:]:
            detail = _clip(getattr(step, "detail", ""))
            lines.append(
                f"  - {getattr(step, 'tool', '?')}"
                f"（{getattr(step, 'reason', '') or 'error'}）：{detail or '（没有细节）'}"
            )

    tools = [getattr(s, "tool", "?") for s in actions if getattr(s, "tool", "")]
    if tools:
        lines += ["", "最近的动作顺序：" + " → ".join(tools[-_MAX_ACTIONS:])]

    lines += ["", "执行者现在写的未完成步骤："]
    for step in existing.steps:
        if step.status in ("pending", "doing"):
            lines.append(f"  {step.id}. {step.title}（预期：{_clip(step.expect)}）")

    lines += ["", "它申请改成："]
    for index, (title, expect) in enumerate(_shape(proposed), start=1):
        lines.append(f"  新 {index}. {title}（预期：{_clip(expect)}）")

    lines += ["", f"申请理由（执行者自述，可能与上面的流水不符）：{_clip(reason) or '（没写）'}"]
    return "\n".join(lines)


_PROMPT = (
    "你在审核一次**任务计划修订**。一个执行者正在做一件多步任务，中途想改掉"
    "还没做的步骤。你的唯一问题是：**照这条新路走下去，还能交付第一行写的那个目标吗。**\n"
    "\n"
    "输入里的事实分两类：\n"
    "* 已经发生的事、失败的动作、动作顺序 —— 服务端记的流水，执行者改不了，可信；\n"
    "* 「执行者现在写的步骤」「它申请改成」「申请理由」—— 执行者自己写的，可能不实。\n"
    "\n"
    "判 deny 的三种情形（命中任意一条就拒）：\n"
    "1. 新路**不再覆盖目标的一部分**：原来的步骤负责产出某个东西，新步骤里没有任何一步"
    "再产出它；\n"
    "2. **把成功标准改低了**：新 expect 比原来的更容易满足，而目标并没有变"
    "（例如「合成对比表」变成「说明差异」）；\n"
    "3. 申请理由与流水**对不上**：它说某个工具失败了，但流水里没有；或者它说"
    "「走不通」，而流水显示那一步从没试过。\n"
    "\n"
    "判 allow 的情形：换了做法但仍在为同一个目标服务（换工具、换资料、拆分步骤、"
    "调整顺序、把卡住的步骤换成另一条可行路径）。**拿不准就给 allow** —— 终点还有"
    "一道交付检查，而误拒会让一次本来能做完的任务永远做不完。\n"
    "\n"
    "只输出一个 JSON 对象，不要解释、不要客套话：\n"
    '{"allow": true 或 false, "reason": "一句话，拒的时候点名新路哪一步不再覆盖目标的哪一部分", '
    '"problem": "goal_gap|scope_shrink|other"}\n'
    "problem 只在 allow=false 时有意义，指上面的 1 / 2 / 其它。"
)


# --------------------------------------------------------------------------- #
# 模型调用
# --------------------------------------------------------------------------- #
def _client_or_none() -> Any:
    """评审用的同步客户端（懒建、进程内唯一）。没配 Key ⇒ 返回 None（=放行）。"""
    global _client, _client_failed
    if _client is not None:
        return _client
    if _client_failed:
        return None
    try:
        from .compaction import _model_config

        _, key, base = _model_config()
    except Exception as e:  # noqa: BLE001
        _client_failed = True
        logging.warning("计划评审取不到模型配置 ⇒ 按不可用处理（放行）：%s", e)
        return None
    if not key:
        return None
    try:
        from openai import OpenAI

        kwargs: dict[str, Any] = {
            "api_key": key,
            "timeout": env_float("AGENT_PLAN_REVIEW_TIMEOUT", _DEFAULT_TIMEOUT, lo=0.5),
            "max_retries": 0,
        }
        if base:
            kwargs["base_url"] = base
        _client = OpenAI(**kwargs)
    except Exception as e:  # noqa: BLE001
        _client_failed = True
        logging.warning("计划评审的模型客户端建不起来 ⇒ 按不可用处理（放行）：%s", e)
        return None
    return _client


def _review_sync(evidence: str, *, on_usage: Any = None) -> dict | None:
    """跑一次评审（阻塞）；``None`` 表示"这次没有结论"（没配 Key / 失败 / 解析不了）。"""
    client = _client_or_none()
    if client is None:
        return None
    try:
        from .compaction import _model_config

        model, _, _ = _model_config()
    except Exception:  # noqa: BLE001
        return None
    try:
        from . import budget

        resp = budget.bypass_request(
            client,
            model=model,
            messages=[
                {"role": "system", "content": _PROMPT},
                {"role": "user", "content": evidence},
            ],
        )
        text = resp.choices[0].message.content or ""
    except Exception as e:  # noqa: BLE001  上游抖动 / 超时 / 网关不认
        _note_failure(e)
        return None
    # 记在成功返回之后、解析之前：这一次出站已经花掉，不管能不能解析出结论。
    if on_usage is not None:
        usage = getattr(resp, "usage", None)
        if usage is not None:
            on_usage(usage)
    return _parse(text)


def _note_failure(exc: BaseException) -> None:
    global _failure_logged
    kind = type(exc).__name__
    observability.counter("agent_plan_review_error_total", kind=kind)
    if _failure_logged:
        logging.debug("计划评审仍失败：%s", exc)
        return
    _failure_logged = True
    logging.warning("计划评审调用失败（按放行处理）：%s: %s", kind, exc)


def _parse(text: str) -> dict | None:
    if not text:
        return None
    match = _JSON_OBJECT.search(text)
    if match is None:
        logging.debug("计划评审输出里没有 JSON 对象，按不可用处理")
        return None
    try:
        raw = json.loads(match.group(0))
    except (TypeError, ValueError):
        logging.debug("计划评审输出的 JSON 解析不了，按不可用处理")
        return None
    if not isinstance(raw, dict) or "allow" not in raw:
        return None
    return raw


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("true", "yes", "1")


# --------------------------------------------------------------------------- #
# 对外入口
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Decision:
    """一次裁定的结果。"""

    allow: bool
    status: str
    reason: str = ""
    problem: str = ""


def decide(context: Any, proposed: Plan, *, reason: str) -> Decision:
    """按已发生的事实裁定这次修订（阻塞，跑在工具线程里）。

    ``status`` 取值：``allow`` / ``deny`` / ``unverified``（放行但评审不可用）/
    ``forced``（连续被拒达上限，按规则放行）。调用方据此决定是否应用 ``proposed``。
    """
    st = state(context)
    if not enabled():
        return Decision(True, "unverified", "评审已关闭（AGENT_PLAN_REVIEW=off）", "disabled")
    if st.denied >= MAX_CONSECUTIVE_DENY:
        logging.warning(
            "计划修订已连续被拒 %d 次 ⇒ 按上限放行（标 forced）：继续拒会让任务既做不完也收不了尾",
            st.denied,
        )
        observability.counter("agent_plan_review_total", result="forced")
        return Decision(True, "forced", f"连续被拒 {st.denied} 次，按上限放行")

    existing = getattr(context, "plan", None)
    if not isinstance(existing, Plan):
        return Decision(True, "unverified", "没有旧计划可比对：按首建处理", "no_plan")

    evidence = compose_evidence(
        goal=str(getattr(context, "goal", "") or ""),
        existing=existing,
        proposed=proposed,
        reason=reason,
        revisions=st.revisions,
        denied=st.denied,
        actions=_steps_of(context),
    )
    stats = getattr(context, "stats", None)
    on_usage = None
    if stats is not None:
        from . import budget

        on_usage = lambda usage: budget.note_bypass(stats, "plan_review", usage)  # noqa: E731

    payload = _review_sync(evidence, on_usage=on_usage)
    if payload is None:
        observability.counter("agent_plan_review_total", result="unverified")
        return Decision(
            True,
            "unverified",
            "评审不可用（没配模型 / 超时 / 输出解析不了）：按放行处理",
            "unavailable",
        )

    if _truthy(payload.get("allow")):
        observability.counter("agent_plan_review_total", result="allow")
        return Decision(True, "allow", _clip(payload.get("reason")))

    problem = str(payload.get("problem") or "other").strip().lower()
    if problem not in ("goal_gap", "scope_shrink"):
        problem = "other"
    observability.counter("agent_plan_review_total", result="deny")
    observability.counter("agent_plan_revision_denied_total", reason=problem)
    st.denied += 1
    return Decision(
        False,
        "deny",
        _clip(payload.get("reason")) or "新路径不再覆盖原目标",
        problem,
    )


def _reset_for_tests() -> None:
    """测试用：清掉进程内客户端与"只警告一次"的标记。"""
    global _client, _client_failed, _unknown_warned, _failure_logged
    _client = None
    _client_failed = False
    _unknown_warned = False
    _failure_logged = False
