"""三道长任务闸门到底落没落闸 —— 把"只在日志里说一句"变成"看板能看见"。

为什么需要它
-----------
``AGENT_MULTISTEP_GUARD`` / ``AGENT_RUN_TOKEN_BUDGET`` / ``AGENT_RUN_TIMEOUT_SECONDS``
这三项都是**默认关**的（本仓库老规矩：会改变模型看到的东西、会掐断任务的，默认不动）。
于是有一个很具体的风险：**代码上线了、文档也写了，但一道闸门都没开** —— 运维看到的是
"配置项都在"，实际行为与三个月前完全一致，长任务只受 ``AGENT_MAX_TURNS`` 一道圈数上界。

``app/main.py`` 里已经有一条启动告警（``_warn_about_disabled_guards``）把这三项列出来，
但**日志只解决了"看得见"的一半**：它需要有人在启动那一刻正好在读日志，而且不能算比率、
不能跨重启保留、不能按环境对比。所以这里把同一份判断做成两件东西：

1. ``disabled()`` —— 纯函数，回答"谁没落闸"（跟环境变量文本形态有关，见下）；
2. ``report(production=True)`` —— 每项播一条 ``agent_guard_unset_total{switch=...}``。

⚠️ 为什么是 counter 而不是 gauge：这条事实在**整个进程生命周期里是常量**（环境变量不会
在运行中变），counter 只在启动时加一次，看板上的 ``sum by (switch)`` 恒为 0/1；gauge
需要有人在每次抓取时重新求值，也就需要把这份判断挂进请求路径 —— 那才是真正的负担。

⚠️ 为什么只在生产环境播：开发机、单测里这三项本来就该关着（关着才能跑得快）。全环境
都播的话，所有环境的告警同时变红，这条告警就退化成"噪音"，值班的人三天就把它静音了。

⚠️ "写了但是 0" 也算没落闸。这与 ``app.main._env_zero`` 的口径一致，也刻意**不复用**
``src/envutil.env_int``：``env_int`` 会把"没写"和"写了 0"归一成同一个值，而这里要的正是
"运维到底有没有给过值"这个文本层面的事实。``AGENT_MULTISTEP_GUARD=0`` 与不写等价 ——
对模型行为来说就是这样，告警不该因为多写了一行 ``=0`` 就闭嘴。
"""

from __future__ import annotations

import os

from .. import observability

__all__ = ["SWITCHES", "disabled", "explain", "report"]

#: ``(环境变量名, 指标标签, 中文说明, 判据)``。
#: 判据两种：``"flag"`` = 不是 1/true/yes/on 就算关；``"zero"`` = 缺失或 <=0 就算关。
SWITCHES: tuple[tuple[str, str, str, str], ...] = (
    (
        "AGENT_MULTISTEP_GUARD",
        "multistep_guard",
        "反思闸门（提醒 / 撤回 / 停止三级全不生效）",
        "flag",
    ),
    (
        "AGENT_RUN_TOKEN_BUDGET",
        "token_budget",
        "一次运行没有 token 上限",
        "zero",
    ),
    (
        "AGENT_RUN_TIMEOUT_SECONDS",
        "run_timeout",
        "一次运行没有墙钟上限",
        "zero",
    ),
)

_TRUTHY = ("1", "true", "True", "yes", "on")


def _off(name: str, kind: str) -> bool:
    """这一项是不是"没落闸"（按环境变量的**文本**判断，不看默认值）。"""
    raw = (os.getenv(name) or "").strip()
    if kind == "flag":
        return raw not in _TRUTHY
    try:
        return float(raw or "0") <= 0
    except ValueError:
        # 写了但不是数字 ⇒ 下游会当默认值处理（即关）。这种"看着配了其实没配"
        # 恰恰是最该点名的一种，所以算关。
        return True


def disabled() -> list[tuple[str, str, str]]:
    """没落闸的项：``[(环境变量名, 指标标签, 中文说明)]``，顺序同 ``SWITCHES``。"""
    return [(name, label, why) for name, label, why, kind in SWITCHES if _off(name, kind)]


def explain() -> list[str]:
    """给人读的条目（``AGENT_MULTISTEP_GUARD（反思闸门…）``），直接拼进告警文案。"""
    return [f"{name}（{why}）" for name, _label, why in disabled()]


def report(*, production: bool) -> list[str]:
    """播指标并返回给人读的条目。

    ``production=False`` 时**只算不播**：开发机的关是刻意的，播出去只会制造噪音。
    返回值两种情况都给（调用方可以据此决定是否打日志），这样"生产"这个开关只影响
    指标、不影响判断，测试也就能直接验判断本身。
    """
    items = disabled()
    if production:
        for _name, label, _why in items:
            observability.counter("agent_guard_unset_total", switch=label)
    return [f"{name}（{why}）" for name, _label, why in items]