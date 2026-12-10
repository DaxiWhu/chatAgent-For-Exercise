"""任务计划：开局把步骤摊开，每一步绑定一个**可核对**的结果。

为什么要有它
------------
"多步任务跑偏"与"假完成"是同一件事的两面：模型把"我做了"写成"做成了"，
而服务端没有任何参照能戳穿它。纪律（提示词里写"每步要有验收标准"）挡不住，
因为它**不可核对** —— 谁来判断"这一步算不算完成"？

所以计划必须是**数据**，不是一个说法：

* 写计划时就地为每一步声明 ``expect``（完成时长什么样：几个条目、哪个文件、
  哪个数值、引用哪段原文）。它同时是给模型的路标和给服务端的判据。
* 标完成时必须给出 ``result``，且**必须含可核对物**（数字 / 路径 / 引用原文）。
  "已完成""处理好了"这类话在这里一律拒绝 —— 它们读起来像完成，实际什么都没说。
* 更硬的一条：**完成数不能超过本轮的真实动作数**。计划里有 3 步标成 done，
  本轮就必须至少有 3 次非计划类的工具调用真的成功过。这条不判内容对不对，
  只拒绝"零动作声称完成"—— 而后者恰恰是最常见的一种假完成。

为什么不做成强制（"不规划不许用工具"）
------------------------------------
用户 2026-12-05 定的口径：写在工具描述里，说明**长任务**才需要显式规划，
一句话问答不必 —— 让模型自己判断。强制会逼着短任务走一遍形式，规划变成
盖章，反而更假。

为什么四态、上限 12 步
----------------------
``pending / doing / done / blocked`` 是最小可判定集合：``blocked`` 让"做不了"
成为**合法结局**（否则模型只有"假完成"与"卡死"两条路）。上限 12 步防的是
"把一份计划写成一篇文档"—— 步数一多，每一格的 ``result`` 就会退化成一句话。

⚠️ 本模块只做纯数据与判定，不碰上下文、不播指标（播报在 ``tools`` 的调用点，
见 ``report_*``）；这样每条判据都能被单测直接钉住。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .steps import ToolContractError

__all__ = [
    "MAX_STEPS",
    "PLAN_TOOLS",
    "STATES",
    "Plan",
    "PlanRejected",
    "restore",
    "PlanStepInput",
    "Step",
    "build",
    "mark",
    "notice_unfinished",
    "revise",
]

STATES = ("pending", "doing", "done", "blocked")

MAX_STEPS = 12
"""一份计划最多几步。"""

MIN_CHARS = 6
"""``title``/``expect``/``result`` 的最短长度（去掉空白后）。

6 是刻意取小的：它挡不住有意的糊弄，只挡"空着""ok""做了"这种显然没写。
真正的判据是下面的**可核对物**，长度只是第一道粗筛。
"""

MIN_BLOCKED_CHARS = 12
"""blocked 原因的下限字数。比 ``MIN_CHARS`` 高：原因在描述一件**别人要做的事**，
三五个字写不清谁该做什么；而这一句正是下一次接手的人唯一的线索。"""

_CONCRETE = re.compile(
    r"\d"                                     # 数字：3 条 / 20% / 2026-12
    r"|[/\\]"                                 # 路径分隔符
    r"|[「『\"“]"                              # 引用的原文
    r"|\.(?:md|py|json|txt|csv|xlsx|pptx|png|jpe?g|html|pdf|sh|ya?ml)\b",
    re.IGNORECASE,
)
"""**可核对物**的判据：数字、路径、引号里的原文、或带扩展名的文件名。

为什么是这四类而不是"语义上算不算具体"：服务端不做语义判断 —— 那要么再调一次
模型（成本、延迟、且判错时无法解释），要么写一堆越来越复杂的规则。这四类东西
有一个共同点：**能被人当场复核**。写"3 条结论"可以数；写 `var/report.md` 可以打开；
引一段原文可以比对。写"整理清楚"就没有任何东西可以对照。

代价是必然有假阳性（"把结构理顺"这种真需要判断的步骤会被要求补一个可核对物）。
这个代价是**有意接受的**：补一句"给出 5 个章节标题"对模型几乎无成本，而放过一次
"我完成了"的代价是用户拿到一份没做完的东西却以为做完了。
"""

PLAN_TOOLS = ("update_plan", "finish_step")
"""计划类工具名：它们**不改世界的状态**，因此不算"动作支撑"，也不参与打转判定。"""


@dataclass
class PlanStepInput:
    """写计划时模型给的一步（``function_tool`` 用它生成参数 schema）。"""

    title: str
    expect: str


@dataclass
class Step:
    """计划里的一步。"""

    id: str
    title: str
    expect: str
    status: str = "pending"
    result: str = ""
    evidence_actions: list[int] = field(default_factory=list)
    evidence_after: int = 0
    invalidated: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "expect": self.expect,
            "status": self.status,
            "result": self.result,
            **({"evidence_actions": list(self.evidence_actions)} if self.evidence_actions else {}),
            **({"evidence_after": self.evidence_after, "invalidated": list(self.invalidated)}
               if self.invalidated else {}),
        }

    def line(self) -> str:
        """一行给人看的形式（进模型上下文与 SSE 都用它，免得两处口径漂）。"""
        mark = {"pending": " ", "doing": "→", "done": "✓", "blocked": "!"}[self.status]
        text = f"{mark} {self.id}. {self.title}（预期：{self.expect}）"
        if self.result:
            text += f" —— 结果：{self.result}"
        return text


@dataclass
class Plan:
    """一次运行的计划。"""

    steps: list[Step] = field(default_factory=list)
    revision: int = 1

    # -- 查询 --
    def get(self, step_id: str) -> Step | None:
        for step in self.steps:
            if step.id == str(step_id or "").strip():
                return step
        return None

    def counts(self) -> dict[str, int]:
        out = {state: 0 for state in STATES}
        for step in self.steps:
            out[step.status] = out.get(step.status, 0) + 1
        return out

    def unfinished(self) -> list[Step]:
        """还没收尾的步骤（``pending`` / ``doing``）。"""
        return [s for s in self.steps if s.status in ("pending", "doing")]

    def closed(self) -> bool:
        """整份计划是不是已经走到头（每一步不是 done 就是 blocked）。"""
        return bool(self.steps) and not self.unfinished()

    def render(self) -> str:
        return "\n".join(step.line() for step in self.steps)

    def as_dict(self) -> dict:
        return {
            "revision": self.revision,
            "steps": [step.as_dict() for step in self.steps],
            "counts": self.counts(),
            "closed": self.closed(),
        }

    def invalidate(self, actions: set[int], *, after: int, reason: str) -> None:
        for step in self.steps:
            stale = step.status == "done" and actions.intersection(step.evidence_actions)
            if stale:
                step.invalidated.append({
                    "reason": reason, "result": step.result, "actions": list(step.evidence_actions),
                })
                step.status, step.result, step.evidence_after = "pending", "", after
                step.evidence_actions.clear()
                self.revision += 1


class PlanRejected(ToolContractError):
    """计划被拒（计划本身保持原样）。

    为什么带 ``reason``：拒绝要能被统计（``agent_plan_rejected_total{reason}``）——
    "模型老是被拒"与"模型从来不写计划"是两种完全不同的病，指标上必须分得开。
    """

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


def _clean(text: str) -> str:
    return " ".join(str(text or "").split())


def _concrete(text: str) -> bool:
    return bool(_CONCRETE.search(text))


def _require_concrete(value: str, *, what: str, extra: str, reason: str) -> str:
    """校验一段文本是"能复核的具体结果"，否则抛 ``PlanRejected``（带可操作的说法）。"""
    text = _clean(value)
    if len(text) < MIN_CHARS:
        raise PlanRejected(
            f"{what} 太短（{len(text)} 字，至少 {MIN_CHARS} 字）：{text!r} 说明不了任何东西。"
            + extra,
            reason,
        )
    if not _concrete(text):
        raise PlanRejected(
            f"{what} 里没有**可核对物**：要写清具体的数字、文件路径、或引用的原文片段，"
            f"现在写的是 {text!r} —— 读完仍然无法判断这一步到底成没成。"
            + extra,
            reason,
        )
    return text


def build(raw_steps: list[PlanStepInput] | list[dict]) -> Plan:
    """把模型给的步骤列表规范化成 ``Plan``（编号 1..N，全部 ``pending``）。

    校验的是**计划本身的形状**，不是内容对不对：步数、非空、``expect`` 可核对。
    """
    items = list(raw_steps or [])
    if not items:
        raise PlanRejected(
            "update_plan 的 steps 是空的：没有步骤的计划等于没有计划。"
            "请把这次要做的 2~6 步写清楚再调一次；如果这件事根本不需要规划，就不要调用本工具。",
            "empty",
        )
    if len(items) > MAX_STEPS:
        raise PlanRejected(
            f"计划有 {len(items)} 步，超过上限 {MAX_STEPS} 步：步数一多，每一步的"
            "「结果」就会退化成一句话。请合并相邻步骤，只保留能各自验收的环节。",
            "too_many",
        )
    steps: list[Step] = []
    titles: set[str] = set()
    for index, item in enumerate(items, start=1):
        if isinstance(item, dict):
            title, expect = item.get("title", ""), item.get("expect", "")
        else:
            title, expect = getattr(item, "title", ""), getattr(item, "expect", "")
        title = _clean(title)
        if len(title) < MIN_CHARS:
            raise PlanRejected(
                f"第 {index} 步的 title 太短（至少 {MIN_CHARS} 字）：{title!r}。"
                "请写成一句能独立看懂的话，例如「按 README 的接口约定实现 /v1/agent 的 plan 事件」。",
                "title",
            )
        title_key = _key(title)
        if title_key in titles:
            raise PlanRejected(f"新计划里有两步都叫「{title}」，请分别写清各步的目标。", "duplicate_title")
        titles.add(title_key)
        steps.append(Step(
            id=str(index),
            title=title,
            expect=_require_concrete(
                expect,
                what=f"第 {index} 步的 expect（预期结果）",
                extra="例如「3 条结论，每条带 [n] 出处」「var/agent_assets/report.md 写出 2KB 以上」。",
                reason="expect",
            ),
        ))
    return Plan(steps=steps)


def _key(text: str) -> str:
    """比较标题时用的键：去空白、大小写不敏感。"""
    return _clean(text).casefold()


def revise(existing: Plan, raw_steps: list[PlanStepInput] | list[dict]) -> Plan:
    """在已有计划上改**还没做的那部分**：已经 done/blocked 的步骤必须原样留下。

    为什么允许改计划：计划是"从头到尾"的，不是开头写死的一句话。做到第 3 步
    才发现前两步应该并成一步、或者多出一条支线，这是正常情况；不允许改，模型
    就只能假装计划没变，或者硬着头皮走一条自己已经不认可的路线。

    为什么必须保留已收尾的步骤：允许整体重写，等于允许把"做成了什么、卡在哪"
    一起抹掉 —— 那正是最该防的那种"把过程改写成看起来更好的样子"。所以规则
    是：**已经发生的必须留下**（标题与 expect 都不许改），剩下的随便改。

    判据（全部确定性，不看语义）：
    * 新计划里找不到某个已收尾步骤的标题 → ``dropped_settled``；
    * 找到了但 ``expect`` 变了 → ``changed_settled``（改预期 = 改判据，等于重判旧账）；
    * 已收尾步骤在新列表里的相对顺序变了 → ``reordered``。
    """
    fresh = build(raw_steps)
    settled = [s for s in existing.steps if s.status in ("done", "blocked") or s.invalidated]
    if not settled:
        # 一步都还没收尾：整份换掉是无害的，历史里没有任何东西可抹。
        # 版本号仍然要递增 —— 它是给前端看的"计划变过几次"，不是"改过几次判据"。
        fresh.revision = existing.revision + 1
        return fresh

    by_title: dict[str, Step] = {}
    for step in fresh.steps:
        key = _key(step.title)
        if key in by_title:
            # 标题是"把已收尾的步骤原样带过去"的匹配键；两步同名就匹配不唯一，
            # 轻则把完成状态错挂到别的步骤上，重则一份计划里出现两条同样的历史。
            raise PlanRejected(
                f"新计划里有两步都叫「{step.title}」：标题是把已收尾步骤带过去的匹配键，"
                "重名会让'哪一步做过了'变得无法判断。请把其中一个改得具体一点。",
                "duplicate_title",
            )
        by_title[key] = step
    for old in existing.steps:
        new = by_title.get(_key(old.title))
        if new is not None and old.invalidated:
            new.invalidated = list(old.invalidated)
            new.evidence_after = old.evidence_after
    order: dict[int, int] = {id(step): index for index, step in enumerate(fresh.steps)}
    carried: list[Step] = []
    for old in settled:
        new = by_title.get(_key(old.title))
        if new is None:
            raise PlanRejected(
                f"新计划里没有第 {old.id} 步「{old.title}」—— 这一步已经"
                f"{'完成' if old.status == 'done' else '留下过执行记录'}"
                f"（{old.result[:40]!r}）。已经发生过的步骤不能从计划里删掉："
                "删掉它等于把「做过什么 / 卡在哪」一起抹掉。请把它按原样留在新计划里，"
                "只改还没做的部分；确实要改它的措辞，那就当作新的一步加在后面。",
                "dropped_settled",
            )
        if _clean(new.expect) != _clean(old.expect):
            raise PlanRejected(
                f"第 {old.id} 步「{old.title}」已经收尾了，它的 expect 不能改："
                f"原来是 {old.expect!r}，新计划写的是 {new.expect!r}。"
                "改预期等于换一把尺子去量已经量过的东西。要换判据，就把它当作新的一步。",
                "changed_settled",
            )
        new.status = old.status
        new.result = old.result
        new.evidence_actions = list(old.evidence_actions)
        carried.append(new)

    positions = [order[id(step)] for step in carried]
    if positions != sorted(positions):
        raise PlanRejected(
            "已经收尾的步骤在新计划里的相对顺序变了 —— 顺序本身记录着先后因果关系，"
            "不能为了好看重排。请按原来的先后把它们排回去。",
            "reordered",
        )

    fresh.revision = existing.revision + 1
    return fresh


def mark(
    plan: Plan,
    step_id: str,
    status: str,
    result: str = "",
    *,
    ok_actions: int = 0,
) -> Step:
    """把某一步推到新状态；不合规就抛 ``PlanRejected``（计划保持原样）。

    ok_actions: 本轮**已经成功**的非计划类工具动作数（调用点算，这里只用来比）。
        为什么在 ``done`` 上比这个：计划是模型自己写的，它可以一步不动就把每步都
        标成完成 —— 唯一能在这里挡住它的，是"本轮真的发生过动作"这个客观事实。
        这不是在判断内容对不对（那做不到），只是拒绝**零动作的完成声明**。
    """
    step = plan.get(step_id)
    if step is None:
        known = "、".join(s.id for s in plan.steps) or "（空）"
        raise PlanRejected(
            f"计划里没有第 {step_id!r} 步。当前计划共 {len(plan.steps)} 步，编号：{known}。"
            "请按 update_plan 里给出的编号调用。",
            "unknown_step",
        )
    state = _clean(status).lower() or "done"
    if state not in STATES:
        raise PlanRejected(
            f"status 只能是 {' / '.join(STATES)}，收到的是 {status!r}。"
            "做完了用 done，做不下去用 blocked，正在做用 doing。",
            "status",
        )

    text = _clean(result)
    if step.status == "done":
        if state == "done" and text == step.result:
            return step
        raise PlanRejected(
            f"第 {step.id} 步已有已验收证据。只有证据被撤回或用户改变口径时才能重新打开。",
            "settled_transition",
        )
    if state == "done":
        text = _require_concrete(
            text,
            what=f"第 {step.id} 步标成 done 时的 result",
            extra="（写这一步**产出了什么**：数字、文件路径、引用片段。）",
            reason="result",
        )
    elif state == "blocked":
        # blocked 不要求"可核对物"：卡住的原因天生是叙述性的（"缺 KB 权限，需要
        # 运维开账号"），硬要它带路径/数字，只会逼模型编一个出来交差 —— 那比
        # 只写一句"卡住了"更难查。这里只守一条底线：得说清**卡在哪**，不能是
        # "卡住了""做不了"这种等于没说的三个字。
        if len(text) < MIN_BLOCKED_CHARS:
            raise PlanRejected(
                f"第 {step.id} 步标成 blocked 时要说清**卡在哪**（至少 "
                f"{MIN_BLOCKED_CHARS} 字）：缺什么、谁才能解、下一步怎么办。"
                f"现在写的是 {text!r} —— 这样写等于没写，下次还是会撞同一堵墙。",
                "result",
            )
    if state == "done":
        done_after = sum(1 for s in plan.steps if s.status == "done")
        if step.status != "done":
            done_after += 1
        if ok_actions < done_after:
            raise PlanRejected(
                f"第 {step.id} 步要标成 done，但本轮成功的工具动作只有 {ok_actions} 次，"
                f"而计划里标成 done 的会有 {done_after} 步。"
                "每一步的完成都必须有**动作**撑着 —— 先用工具把这一步真正做完"
                "（检索 / 计算 / 落盘 / 读文件），再回来标 done；"
                "如果这一步不需要工具，把它合并进相邻步骤，或者写明 blocked 的原因。",
                "unsupported",
            )

    step.status = state
    step.result = text
    if state != "done":
        step.evidence_actions.clear()
    plan.revision += 1
    return step


def notice_unfinished(plan: Plan) -> str:
    """交付时计划还没收尾的那句话（提醒，不阻断 —— 用户口径 2026-12-05）。"""
    left = plan.unfinished()
    if not left:
        return ""
    shown = "；".join(f"{s.id}. {s.title}" for s in left[:5])
    more = f"（另有 {len(left) - 5} 步）" if len(left) > 5 else ""
    counts = plan.counts()
    return (
        f"计划里还有 {len(left)} 步没收尾（{counts['done']}/{len(plan.steps)} 已完成）："
        f"{shown}{more}。"
        "正文已经交付给用户了，但这份计划的完成度对不上 —— "
        "请先把能做的做完并用 finish_step 标成 done（结果写具体），"
        "确实做不下去的标成 blocked 并写清卡在哪，然后再交付一次（新正文会覆盖旧的）。"
        "如果这些步骤本来就不需要了，也请把它们标成 blocked 并写明原因。"
    )


def restore(payload: Any) -> Plan | None:
    """从审批快照里的 ``as_dict()`` 结果重建计划；看不懂就返回 ``None``。

    为什么容错到"返回 None"而不是抛：这条路径在**恢复运行**上 —— 快照可能是旧版本
    写的（那时候还没有计划），也可能被手工改坏。为一份脚手架把恢复打挂，等于让一次
    已经批准的交付彻底丢给用户重来；退化成"没有计划"只是少一条提醒。
    """
    if not isinstance(payload, dict):
        return None
    raw_steps = payload.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        return None
    steps: list[Step] = []
    for item in raw_steps:
        if not isinstance(item, dict):
            continue
        title = _clean(item.get("title", ""))
        if not title:
            continue
        status = _clean(item.get("status", "")).lower() or "pending"
        steps.append(Step(
            id=_clean(item.get("id", "")) or str(len(steps) + 1),
            title=title,
            expect=_clean(item.get("expect", "")),
            status=status if status in STATES else "pending",
            result=_clean(item.get("result", "")),
            evidence_actions=[seq for seq in (item.get("evidence_actions") or [])
                              if isinstance(seq, int) and seq > 0],
            evidence_after=item.get("evidence_after", 0)
            if isinstance(item.get("evidence_after"), int) else 0,
            invalidated=[event for event in item.get("invalidated") or [] if isinstance(event, dict)],
        ))
    if not steps:
        return None
    try:
        revision = int(payload.get("revision", 1))
    except (TypeError, ValueError):
        revision = 1
    return Plan(steps=steps, revision=max(1, revision))
