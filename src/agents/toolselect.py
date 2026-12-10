"""按本轮目标裁剪工具清单 —— 检索式动态加载（不是"全量注册，全量暴露"）。

为什么需要它
-----------
``frontline`` 的工具清单是**编译期常量**：13 个（三个 ``as_tool`` 专家 + 确定性的时间 /
算术 / 资产工具 + 记忆 + 交付），配了 ``AGENT_WORKSPACE_DIR`` 还会再加 2 个。每个工具
都要在 system 侧占一份 schema（名称 + 描述 + 参数 JSON Schema），而一轮里**大部分不会被
选**。工具越多，两件事同时变差：每轮固定成本上升；模型在"看起来都相关"的清单里选错的
概率上升。

为什么不是"把工具都换成检索"
--------------------------
本项目的专家是 ``as_tool``（不是独立服务），工具清单就是**能力边界**：少挂一个，模型
是真的没有这个能力，而不是"检索不到、换个说法再查"。所以裁剪必须带两条保守底线：

* ``keep`` 里的工具**永不裁掉**（交付、时间、算术、落盘、资产回读、记忆）——
  这些是"随时可能用到、且裁掉之后无法替代"的；
* 可选工具一个都没命中 ⇒ **原样暴露全部**，并计 ``agent_tool_select_fallback_total``。
  宁可这一轮多花几百 token，也不要让"目标描述里没提到"变成"这一轮什么都不能用"。

为什么默认关
-----------
它会改变模型看到的东西（与 ``AGENT_MULTISTEP_GUARD`` 同类）⇒ 按项目老规矩默认 ``off``。
打开后省的是**每轮固定成本**，代价是"目标里没提到的能力"真的消失 —— 这个权衡必须由
部署方拍板（见 PRODUCTION_CONFIG.md 的推荐值），不能让代码替他决定。

⚠️ MCP 工具**不在本层裁剪范围**：SDK 只能按**服务器**挂载（``Agent(mcp_servers=[...])``），
没有"按工具裁剪"的开关（``mcp_bridge.attach`` 只设了 ``include_server_in_tool_names`` /
``convert_schemas_to_strict`` / ``failure_error_function``）。要裁到工具级只能自建代理
``FunctionTool``，属另一项工程 ⇒ MCP 的裁剪单元是 ``AGENT_MCP_SERVERS``。

打分口径（确定性、零模型调用）
--------------------------
查询与工具名/描述都切成 token：ASCII 词（≥2 字符）+ 中文二元组。命中**工具名**记 3 分、
命中**描述**记 1 分；分数相同按原顺序 ⇒ 同一目标选出的清单逐字节可复现（可缓存、可写测试）。
"""

from __future__ import annotations

import copy
import json
import logging
import re
from typing import Any, Collection, Sequence

from .. import observability
from ..envutil import env_int, env_str

__all__ = ["SCORED_MODES", "keep", "limit", "mode", "narrow", "score", "select", "tokens"]

#: 允许的取值。写错 ⇒ 按 ``off`` 处理并 warning 一次（不能静默当成某种"聪明模式"：
#: 那会让"配了没效果"变成一个只有读代码才能发现的谜）。
SCORED_MODES = ("off", "keyword")

_WARNED: set[str] = set()

_ASCII = re.compile(r"[a-z0-9]+")
_CJK = re.compile(r"[\u4e00-\u9fff]+")

#: 默认常驻（永不裁）的工具名。交付、时间、算术、落盘、资产回读、记忆、工作区读写 ——
#: 裁掉其中任何一个都会让某类请求**直接做不到**，而不是"多花一次调用"。
_DEFAULT_KEEP = (
    "deliver",
    "get_current_time",
    "calculate",
    "save_text_asset",
    "list_assets",
    "read_asset",
    "remember",
    "recall_memory",
    "read_history",
    "forget",
    "read_file",
    "write_file",
    # 查询口与读写口同进退：裁掉它而留下 read_file，模型就只能把大文件整份读进来 ——
    # 那正是这条注释下面"上下文管理"要避免的形态。
    "query_asset",
    "query_chat_data",
    "query_tables",
    # 清单是查询的入口：模型不知道有什么文件时，先列一遍再决定查哪个。
    "list_data",
    # 计划工具必须永远在场：如果被裁掉，模型会"照着计划做事"却没有更新进度的手段，
    # 交付时还反过来被提醒"计划没收尾" —— 裁它等于制造一个无法满足的约束。
    "update_plan",
    "finish_step",
)


def mode() -> str:
    """``AGENT_TOOL_SELECT``：``off``（默认，行为与改造前逐字节相同）/ ``keyword``。"""
    raw = (env_str("AGENT_TOOL_SELECT", "off") or "").strip().lower()
    if raw not in SCORED_MODES:
        if raw not in _WARNED:
            _WARNED.add(raw)
            logging.warning(
                "AGENT_TOOL_SELECT 的取值 %r 不认识（只支持 %s），按 off 处理 —— 工具清单"
                "原样暴露。写成别的值不会报错，只会让这个开关看起来「配了但没用」。",
                raw,
                "/".join(SCORED_MODES),
            )
        return "off"
    return raw


def limit() -> int:
    """``AGENT_TOOL_SELECT_MAX``：一次最多再挂几个**可选**工具（默认 2，至少 1）。

    ⚠️ 它是"可选工具的上限"，不是"工具总数上限"：``keep`` 那批不占额度。这样加一个
    工作区工具不会挤掉专家 —— 按总数算的话，``AGENT_TOOL_SELECT_MAX`` 会随工具增多
    悄悄失效，而那正是"配了没效果"最难受的形态。
    """
    return env_int("AGENT_TOOL_SELECT_MAX", 2, lo=1)


def keep() -> frozenset[str]:
    """``AGENT_TOOL_SELECT_KEEP``：永不裁剪的工具名（逗号分隔，空取值 = 用默认那批）。"""
    raw = (env_str("AGENT_TOOL_SELECT_KEEP", "") or "").strip()
    if not raw:
        return frozenset(_DEFAULT_KEEP)
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def tokens(text: str) -> set[str]:
    """切成可比对的 token：ASCII 词 + 中文二元组。

    中文没有空格，按**二元组**切是最省事又够用的近似：``写一篇小说`` ⇒
    ``写一 / 一篇 / 篇小 / 小说``。单字段落（标题式输入）保留原字，否则一个字的查询
    永远得零分。
    """
    low = (text or "").lower()
    # 下划线要**切开**（``build_slide_deck`` ⇒ build / slide / deck），否则用户说 "slide"
    # 与工具名永远对不上 —— 而工具名是这里最强的信号。
    out = {w for w in _ASCII.findall(low) if len(w) > 1}
    for run in _CJK.findall(low):
        if len(run) == 1:
            out.add(run)
        else:
            out.update(run[i : i + 2] for i in range(len(run) - 1))
    return out


def _name_of(tool: Any) -> str:
    """工具名。⚠️ 必须走 ``getattr``：``FunctionTool.name`` 是**实例**属性，
    在类上 ``dir()`` 看不到它（实测），按类属性探测会得到空串。"""
    return str(getattr(tool, "name", "") or "")


def _description_of(tool: Any) -> str:
    return str(getattr(tool, "description", "") or "")


def _chars_of(tool: Any) -> int:
    """这个工具的定义在**每一次模型调用**里要占多少字符。

    名字 + 描述 + 参数 schema 三者都会随请求一起发给模型。按字符估而不是按 token：
    token 数取决于模型的分词表（这里没有），字符数对"裁掉了多少"这个用途足够，
    而且算得比 tokenizer 便宜。
    """
    schema = getattr(tool, "params_json_schema", None)
    try:
        size = len(json.dumps(schema, ensure_ascii=False, sort_keys=True)) if schema else 0
    except (TypeError, ValueError):
        size = 0
    return len(_name_of(tool)) + len(_description_of(tool)) + size


def score(goal: str, tool: Any) -> int:
    """这个工具与本轮目标的相关度（名字命中 3 分 / 描述命中 1 分）。"""
    query = tokens(goal)
    if not query:
        return 0
    name_hits = len(query & tokens(_name_of(tool)))
    desc_hits = len(query & tokens(_description_of(tool)))
    return name_hits * 3 + desc_hits


def select(
    goal: str,
    tools: Sequence[Any],
    *,
    keep: Collection[str],
    limit: int,
) -> list[Any]:
    """挑出这次要暴露的工具（**保持原顺序**，便于逐字节对比与缓存）。

    ``limit`` = 可选工具的上限（见 :func:`limit`）。三种结局：
    ``all``（可选的不超过上限）、``narrowed``（真的裁了）、``fallback``（无可选命中，
    退回全部 —— 保守底线）。
    """
    everything = list(tools)
    optional = [t for t in everything if _name_of(t) not in keep]
    if len(optional) <= limit:
        observability.counter("agent_tool_select_total", result="all")
        return everything

    scored = [(score(goal, t), index, t) for index, t in enumerate(optional)]
    hits = [item for item in scored if item[0] > 0]
    if not hits:
        # 一个都没提到 ⇒ 不能靠"猜"裁：那等于把这一轮的能力面交给一次失败的检索。
        observability.counter("agent_tool_select_total", result="fallback")
        observability.counter("agent_tool_select_fallback_total")
        logging.info(
            "工具裁剪未命中任何可选工具（目标里没有可用线索），原样暴露 %d 个",
            len(everything),
        )
        return everything

    # 分数降序、同分按原顺序 ⇒ 结果稳定可复现（不依赖 set/dict 的迭代顺序）。
    hits.sort(key=lambda item: (-item[0], item[1]))
    winners = {index for _score, index, _tool in hits[:limit]}
    chosen = [t for index, t in enumerate(optional) if index in winners]
    observability.counter("agent_tool_select_total", result="narrowed")
    observability.counter("agent_tool_select_dropped_total", amount=len(optional) - len(chosen))
    saved = sum(_chars_of(t) for t in optional if t not in chosen)
    if saved:
        # 每次调用都会重新送一遍工具定义 ⇒ 省下的是"每次模型调用"的量，不是一次性的。
        observability.counter("agent_tool_select_chars_saved_total", amount=saved)
    logging.info(
        "工具裁剪：目标命中 %d 个可选工具，按上限 %d 暴露 %s，裁掉 %s",
        len(hits),
        limit,
        [_name_of(t) for t in chosen],
        [_name_of(t) for t in optional if t not in chosen],
    )
    chosen_names = {_name_of(t) for t in chosen}
    return [t for t in everything if _name_of(t) in keep or _name_of(t) in chosen_names]


def narrow(agent: Any, goal: str, *, expandable: bool = False) -> Any:
    """返回"这次运行该用的 agent"：模式为 ``off`` 或没裁掉任何东西时**原对象**。

    ⚠️ 返回的是 ``copy.copy(agent)`` 的**副本**，不是原地改：``frontline_agent`` 是模块级
    单例，原地改 ``.tools`` 会让"这一次裁剪"泄漏到进程里的下一轮（而且再也还原不回去）。
    副本只换 ``.tools``，其余字段（instructions / hooks / handoffs / guardrails）共享原值。
    """
    if mode() != "keyword":
        return agent
    tools = list(getattr(agent, "tools", []) or [])
    if not tools:
        return agent
    chosen = select(goal, tools, keep=keep(), limit=limit())
    if len(chosen) == len(tools):
        return agent
    clone = copy.copy(agent)
    try:
        clone.tools = chosen
    except Exception as e:  # noqa: BLE001  （SDK 若把 Agent 改成 frozen，退化成不裁）
        logging.warning("工具裁剪无法应用（Agent 不可写，已忽略）：%s", e)
        return agent
    if expandable:
        from agents import function_tool

        remaining = [tool for tool in tools if tool not in chosen]

        @function_tool
        async def discover_task_tools(query: str) -> str:
            """遇到当前工具无法完成的明确步骤时，按能力描述补充最多两个已授权工具。"""
            if discover_task_tools not in clone.tools:
                return "本轮已经补充过可用工具。"
            ranked = sorted(((score(query, tool), tool) for tool in remaining),
                            key=lambda item: item[0], reverse=True)
            extra = [tool for relevance, tool in ranked[:2] if relevance > 0]
            if not extra:
                return "没有新增匹配工具。请基于已提供的工具继续，或说明当前限制。"
            clone.tools.remove(discover_task_tools)
            clone.tools.extend(extra)
            observability.counter("agent_tool_select_total", result="expanded")
            return "下一次模型调用可使用：" + "、".join(_name_of(tool) for tool in extra)

        clone.tools.append(discover_task_tools)
    return clone
