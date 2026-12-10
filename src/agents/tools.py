"""普通 function tools —— **确定性能力不做成 agent**。

判据（官方 ``research_bot`` 就是这么写的）：**需要模型"拿主意"的才配 agent，
其余都是函数。**

* ``kb_search``：模型要决定"查什么、查几次" ⇒ 它是**工具**（不是「检索 agent」）。
  真正的检索动作是确定性的，工具就够了；让它变成 agent 只会多一跳。
* ``render_deck``：没有任何模型需要"决定要不要渲染" ⇒ 它是**普通函数**，
  连工具都不该暴露（暴露了只是给模型多一个可以忘掉的选项）。

与示例版的差别（生产化必须的）
------------------------------
1. **检索接真实知识库**：走 ``TaskContext.retriever_factory``（按租户懒加载的检索器），
   而不是内置的小词表。检索失败 / 空召回 / 耗时全部上报（见 `src/observability.py`）。
2. **注入防护复用 RAG 链路的 ``guard``**：工具返回值直接进模型上下文，是注入的
   真实入口。这里用与 ``graph.generate`` **同一套** ``wrap_context``，两条链路
   的防护口径一致。
3. **引用编号全局唯一**：多次检索的编号要连续累加，否则出口护栏（引用可追溯）
   会把第二条检索的第 [1] 条误判成"没检索过"。
"""

from __future__ import annotations

import ast
import asyncio
import functools
import hashlib
import inspect
import json
import logging
import math
import operator
import re
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agents import RunContextWrapper, function_tool

from .. import observability
from ..envutil import env_int, env_str
from ..rag import guard
from ..rag.retrieval import build_citations
from . import (
    approval,
    assetquery,
    chat_data,
    claims,
    memory,
    memory_digest,
    plan,
    planreview,
    policy,
    tablequery,
    workspace,
)
from .context import TaskContext
from .steps import ToolContractError, check_plan_attempt, plan_step_key, steps_enabled, tool_error_handler
from .delivery_check import grouped_result, requested_sources, required_quarter, scoped_total, source_path
from .toolpool import result_max_chars, run_tool_step

__all__ = [
    "calculate",
    "deliver",
    "finish_step",
    "forget",
    "generate_image",
    "get_current_time",
    "kb_search",
    "list_assets",
    "read_asset",
    "read_history",
    "recall_memory",
    "remember",
    "render_deck",
    "render_slide_deck",
    "save_text_asset",
    "update_plan",
]

DEFAULT_TOP_K = env_int("AGENT_KB_TOP_K", 3, lo=1)
"""单次检索返回的片段数上限。与 ``graph.TOP_K`` 同量级：agent 链路可以多查几轮，
单轮不必更大。"""

_SLUG_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff_-]+")
_DATA_OUTPUT_LOCK = threading.RLock()


def _safe_name(name: str, fallback: str) -> str:
    """把任意字符串变成一个安全的文件名主干（防目录穿越 / 非法字符）。"""
    cleaned = _SLUG_RE.sub("_", (name or "").strip())[:60].strip("_")
    return cleaned or fallback


def _ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


_CONTEXT_PARAMS = frozenset({"ctx", "context"})
"""上下文注入参数的名字 —— 只用于**文案**（不把它们列给模型看）。

⚠️ 判"多给了什么字段"时**不需要**排除它们：那里的判据是
``给的键 - 形参名``，而模型不会给 ``ctx``（schema 里没有它）。把 ``ctx`` 留在
已声明集合里只有好处 —— 万一哪天模型真给了，也不会被误判成多余字段。
"""


def _declared_names(fn: Callable[..., Any]) -> frozenset[str]:
    """工具的形参名集合（取不到签名时返回空集 ⇒ 调用方跳过检查）。

    为什么取不到就跳过：宁可漏抓一次多余字段，也不能因为"这个函数对象形状不认识"
    把一个正常的工具调用拒掉 —— 那个方向的错误会让工具整体不可用。
    """
    try:
        return frozenset(inspect.signature(fn).parameters)
    except (TypeError, ValueError):  # pragma: no cover - 内建函数 / C 扩展
        return frozenset()


def _extra_args(tool: str, fn: Callable[..., Any], ctx: Any) -> frozenset[str]:
    """模型在参数里多给了哪些**工具并不认识**的字段。

    为什么必须在包装层查、函数体里查不到
    ----------------------------------
    官方用 ``params_pydantic_model(**json_data)`` 解析参数，而那个模型**没有**
    ``extra="forbid"`` ⇒ 多给的字段被**静默丢弃**。函数体拿到的 kwargs 里压根没有
    它们，所以"模型自己编了个 ``filters``"这件事在函数体里是不可见的：
    它以为加了过滤条件，实际那一刻条件已经没了，工具照常返回一大段结果，
    没有任何报错，模型也不知道自己漏了什么。

    唯一能拿到原始参数的地方是 ``ToolContext.tool_arguments``（SDK 里那个字段的
    注释就是 "The raw arguments string of the tool call"），而工具的第一个参数正好
    收到的就是它 —— 所以这一层看得到、下面看不到。

    三种情况一律**不判**（返回空集）：拿不到原始串（非 ``ToolContext`` 形态）、
    不是合法 JSON（官方自己会报 JSON 错，这里不抢答）、解析出来不是对象。
    """
    raw = getattr(ctx, "tool_arguments", "") or ""
    if not isinstance(raw, str) or not raw.strip():
        return frozenset()
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return frozenset()
    if not isinstance(data, dict):
        return frozenset()
    declared = _declared_names(fn)
    if not declared:
        return frozenset()
    return frozenset(str(key) for key in data if key not in declared)


def _reject_extra_args(tool: str, fn: Callable[..., Any], ctx: Any) -> None:
    """多给了字段 ⇒ 抛 ``ToolContractError``（退回模型重试，且步骤清单定格为失败）。"""
    extra = _extra_args(tool, fn, ctx)
    if not extra:
        return
    observable = _declared_names(fn) - _CONTEXT_PARAMS
    observability.counter("agent_tool_unknown_args_total", tool=tool)
    logging.info(
        "工具 %s 收到 %d 个不认识的参数（%s）⇒ 退回模型重试",
        tool, len(extra), ", ".join(sorted(extra)),
    )
    raise ToolContractError(
        f"工具 {tool} 不认识这些参数：{'、'.join(sorted(extra))}。"
        f"它只接受：{'、'.join(sorted(observable)) or '（无）'}。"
        "**多给的参数会被静默丢掉**，所以你以为加上的条件其实没有生效 —— "
        "请只按工具定义里的参数名填写；有额外条件就并进已有参数（例如把筛选条件写进 query），"
        "然后重新调用。"
    )


def _check_stop(context) -> None:
    stop = getattr(context, "stop_requested", None)
    if stop and stop():
        raise asyncio.CancelledError


def _isolated(tool: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """把一个**同步**工具实现包成 async：进独立线程池跑，带单步超时。

    为什么用装饰器而不是把每个函数体改写成 ``async def`` + ``await``
    --------------------------------------------------------------
    函数体本身没有任何 IO 可等待（检索器与落盘都是同步 API）。改写只会把
    "同步实现"和"线程切换"两件事揉进同一个缩进层级里，让每个 ``return`` 都要多
    想一层。这里让实现保持同步、**执行方式**交给这一层，两件事各自可读。

    为什么必须包（而不是让官方用 ``to_thread``）
    -------------------------------------------
    官方对同步工具用 ``asyncio.to_thread`` ⇒ 事件循环的**默认线程池**，与服务层
    ``_off()`` 共用。一个卡住的工具会把限流/落库/结算的线程一起占掉（见
    ``toolpool`` 的模块说明）。包成 async 之后官方直接 await 本函数，线程由
    ``toolpool`` 的独立池提供。

    ``functools.wraps`` 是必需的：``function_tool`` 靠 ``inspect.signature`` 生成
    给模型看的参数 schema，包装层丢了签名就等于"工具没有参数"。

    另外在这里做**参数契约检查**（2026-10-22）：模型多给的字段会被官方静默丢弃，
    而那件事在函数体里不可见（见 ``_extra_args``）。检查放在进线程池之前 ——
    它不需要 IO，也不该占一个线程。
    """

    def wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        async def inner(*args: Any, **kwargs: Any) -> Any:
            context = getattr(args[0], "context", None) if args else None
            _check_stop(context)
            # 能力准入放最前面：它不需要上下文、也不占线程，而且必须在**任何**
            # 参数解析/落盘之前 —— 未登记的工具不该有机会碰到半行代码。
            policy.check(tool)
            if args:
                check_plan_attempt(getattr(args[0], "context", None), tool,
                                   getattr(args[0], "tool_call_id", ""))
            _reject_extra_args(tool, fn, args[0] if args else None)
            journal = getattr(context, "record_write", None)
            key = ""
            if (tool == "deliver" and getattr(context, "read_steering", None) and
                    any(item["seq"] > context.applied_steering.get(item["run_id"], 0)
                        for item in await context.read_steering())):
                raise ToolContractError("有新的用户补充，先重新核对任务，再提交交付。")
            if journal and tool in {"write_file", "save_text_asset", "generate_image", "remember", "forget"}:
                bound = inspect.signature(fn).bind(*args, **kwargs)
                bound.apply_defaults()
                values = dict(list(bound.arguments.items())[1:])
                key = hashlib.sha256(json.dumps([tool, values], sort_keys=True).encode()).hexdigest()
                if key in context.write_receipts:
                    receipt = context.write_receipts[key]
                    artifact = receipt.get("artifact")
                    if artifact and not _matches_artifact(receipt):
                        raise ToolContractError("原产物已变化，请重新读取核对。")
                    return receipt["result"]
                entry = {"tool": tool, **_write_evidence(tool, context, values)}
                if not await journal(key, entry):
                    raise ToolContractError("该写入已登记或当前无法记录结果，请先核对。")
            _check_stop(context)

            def invoke():
                _check_stop(context)
                return fn(*args, **kwargs)

            result = await run_tool_step(invoke, tool=tool)
            if key:
                receipt = {**entry, "result": result}
                await journal(key, receipt)
            if tool in ("query_asset", "query_tables", "read_asset") and args:
                output = _data_result(args[0], tool, result)
                context = getattr(args[0], "context", None)
                if (isinstance(context, TaskContext) and tool in ("query_asset", "query_tables")
                        and not output.startswith(_DATA_RESULT_LIMITED)):
                    params = inspect.signature(fn).bind(*args, **kwargs)
                    params.apply_defaults()
                    fields = params.arguments
                    if tool == "query_tables":
                        paths, op = fields["paths"], "sql"
                    elif fields["op"].strip().lower() in ("stats", "group", "sql"):
                        paths, op = [fields["path"]], fields["op"].strip().lower()
                    else:
                        return output
                    context.queried_sources.update(source_path(path) for path in paths)
                    if (context.required_table_group
                            and context.required_table_sources.intersection(source_path(path) for path in paths)
                            and grouped_result(context.required_table_group, op, fields, str(result))):
                        context.verified_table_group = True
                    if required_quarter(context, paths) is not None:
                        total = scoped_total(context.goal, result, op)
                        if total is not None:
                            context.scoped_totals.add(total)
                return output
            return result

        return inner

    return wrap


def _write_evidence(tool, context, args):
    if tool == "write_file" and (ws := _project_workspace()):
        rel = args["path"].strip()
        content = args["content"]
        path = ws.path(rel)
        result = f"已写入 {rel}（{len(content)} 字符，{len(content.encode('utf-8'))} 字节）。"
    elif tool == "save_text_asset":
        content = args["content"]
        path = _asset_workspace(Path(context.asset_dir)).path(f"{_safe_name(args['name'], 'asset')}.txt")
        result = str(path)
    elif tool == "generate_image":
        prompt, style = args["prompt"], args["style"]
        content = f"[placeholder image]\nprompt: {prompt}\nstyle: {style}\n"
        path = _asset_workspace(Path(context.asset_dir)).path(f"{_safe_name(prompt, 'image')}.prompt.txt")
        result = str(path)
    else:
        return {}
    return {"artifact": str(path), "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "expected_result": result}


def _matches_artifact(receipt):
    try:
        with Path(receipt["artifact"]).open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest() == receipt["sha256"]
    except OSError:
        return False


_DATA_RESULT_LIMITED = "本次任务的数据回读额度不足。请缩小选择范围或先在服务端聚合，再读取小结果。"


def _data_result(ctx, tool: str, result: str) -> str:
    from .history_budget import count_tokens

    context = ctx.context
    limit = env_int("AGENT_DATA_RESULT_TOKEN_BUDGET", 12000, lo=0)
    if not limit or not isinstance(context, TaskContext):
        return result
    arguments = getattr(ctx, "tool_arguments", "") or ""
    if arguments:
        try:
            arguments = json.dumps(json.loads(arguments), sort_keys=True, ensure_ascii=False)
        except ValueError:
            pass
    digest = hashlib.sha256(f"{tool}\0{arguments}\0{result}".encode()).hexdigest()
    reference = digest[:24]
    retain = len(result) > 700
    output = f"[数据结果 {reference}]\n{result}" if retain else result
    cost = count_tokens(output)
    with _DATA_OUTPUT_LOCK:
        if digest in context.data_results:
            note = f"需要细节可用 read_history(result_ref='{reference}')。" if reference in context.data_payloads else ""
            return "相同的查询结果已在本次任务返回；请使用前面的结果。" + note
        if context.data_result_tokens + cost > limit:
            observability.counter("agent_data_result_limited_total", tool=tool)
            return _DATA_RESULT_LIMITED
        context.data_results.add(digest)
        context.data_result_tokens += cost
        if retain:
            context.data_payloads[reference] = result
    return output


# --------------------------------------------------------------------------- #
# 确定性小工具：时间 / 算术 / 资产回读（2026-10-30 补）
#
# 为什么这四个是**工具**而不是"让模型自己算/自己记"
# ------------------------------------------------
# 判据仍然是本模块开头那条：需要模型"拿主意"的才配 agent，其余都是函数 ——
# 而"确定性的、有唯一正确答案的"动作，连让模型自由发挥都不该有：
#
# * ``get_current_time``：模型的训练数据有截止日期，**它不知道今天几号**。
#   知识库问答里"最近三个月""今年新规"这类问题全要落在具体日期上，让它猜就是
#   编一个看起来很合理的日子 —— 而且答案里没有任何线索能看出那是猜的。
# * ``calculate``：算术是模型最容易"算得像"的能力（过程对、结果错），而错了没人
#   复核。这里用 AST 白名单求值，不用 ``eval``：``eval`` 的输入是**模型生成**的
#   字符串，等于把代码执行权交给一段不可信文本。
# * ``read_asset`` / ``list_assets``：``save_text_asset`` 一直是**单向**的 ——
#   写得出去、读不回来。于是多轮对话里"把上一步的稿子改一下"只能靠模型记住全文，
#   而会话一旦被 ``history_budget`` 裁过，它就真的没有了。写入端与读取端必须成对，
#   否则"落盘"只是一次丢弃。
#
# ⚠️ 刻意**没有**做 ``fetch_url``：抓任意 URL 会同时带进 SSRF（内网地址、云元数据
# 端点）与间接注入（抓回来的正文直接进模型上下文）两个问题，而本项目已有的
# ``guard.wrap_context`` 只处理后者。要做就得先定域名白名单与出网策略 ——
# 那是独立一件事，不该混在"补常见工具"里悄悄上线。
# --------------------------------------------------------------------------- #
def _asset_base(ctx: Any) -> Path:
    """取落盘根目录。拿不到上下文时与既有工具用同一个兜底值。"""
    context = getattr(ctx, "context", None)
    base = context.asset_dir if isinstance(context, TaskContext) else Path("var/agent_assets")
    return Path(base)


@function_tool(failure_error_function=tool_error_handler("get_current_time"))
@_isolated("get_current_time")
def get_current_time(ctx: RunContextWrapper[TaskContext], timezone: str = "Asia/Shanghai") -> str:
    """返回**现在**的日期与时间（含星期与时区）。

    凡是要落到具体日期的地方都用它，不要凭记忆写"今天"是哪天：
    你的知识有截止日期，而用户问的是当下。

    Args:
        timezone: IANA 时区名，默认 ``Asia/Shanghai``（东八区）。
    """
    try:
        zone = ZoneInfo(timezone or "Asia/Shanghai")
    except (ZoneInfoNotFoundError, ValueError, TypeError) as e:
        raise ToolContractError(
            f"不认识的时区名：{timezone!r}。请用 IANA 名称（例如 Asia/Shanghai、"
            "UTC、America/New_York），不要写「北京时间」「东八区」这类说法。"
        ) from e
    now = datetime.now(zone)
    weekday = "一二三四五六日"[now.weekday()]
    return now.strftime(f"%Y-%m-%d %H:%M:%S（{zone.key}，星期{weekday}）")


#: 允许出现的运算符（**白名单**，不是黑名单）。
#:
#: 黑名单在有新语法时必然漏（例如 ``ast.MatMult``、海象表达式），而这里漏一个
#: 就等于把一整类表达式交给未知实现。白名单漏了只会"这个表达式算不了"，方向安全。
_BINOPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARYOPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_FUNCS: dict[str, Callable[..., Any]] = {
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
    "sqrt": math.sqrt,
    "log": math.log,
    "log10": math.log10,
    "exp": math.exp,
    "floor": math.floor,
    "ceil": math.ceil,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
}
_CONSTS = {"pi": math.pi, "e": math.e}

_MAX_EXPR_CHARS = 300
"""表达式长度上界。防的是"把一整段文字当表达式喂进来"那类误用，不是安全边界。"""

_DATE_LIKE = re.compile(
    r"\d{4}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}"      # 2027-01-01 / 2027/1/1 / 2027年1月1日
    r"|\d{1,2}\s*/\s*\d{1,2}\s*/\s*\d{4}"              # 01/01/2027
)
"""像日期的写法。

⚠️ 年份必须四位。第一版写成 ``\\d{1,4}-\\d{1,2}-\\d{1,2}``，结果把 ``1-2-3``
（一道合法的减法，等于 -4）也当成了日期拒掉 —— 判据宽度没对准，
就会开始拒绝用户真正想算的东西。
"""

_MAX_POW_EXPONENT = 64
"""指数的绝对值上界。``9**9**9`` 是合法的 Python 表达式，但它是**算不完**的：
求值会占满一个线程，而工具线程池是共享的（见 ``toolpool``）—— 一个表达式就能让
其它工具调用排队到超时。"""

_MAX_RESULT_DIGITS = 40
"""结果规模的第二条闸门（第一条是上面的指数上界）。"""


def _eval_node(node: ast.AST) -> Any:
    """按白名单递归求值。非白名单节点一律抛 ``ToolContractError``（不是 ``ValueError``）。"""
    if isinstance(node, ast.Expression):
        return _eval_node(node.body)
    if isinstance(node, ast.Constant):
        # ``bool`` 是 ``int`` 的子类，``True + 1`` 会被当成 2 —— 而模型写 "True"
        # 时想要的是逻辑，不是数字。静默接受它只会让一个错误答案看起来正常。
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise ToolContractError(
                f"calculate 只支持数字字面量，不支持 {node.value!r}。"
            )
        return node.value
    if isinstance(node, ast.BinOp):
        op = _BINOPS.get(type(node.op))
        if op is None:
            raise ToolContractError(
                f"calculate 不支持这个运算符：{type(node.op).__name__}。"
                "支持 + - * / // % ** 与括号。"
            )
        left, right = _eval_node(node.left), _eval_node(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > _MAX_POW_EXPONENT:
            raise ToolContractError(
                f"指数 {right} 超过上界 {_MAX_POW_EXPONENT}：这个幂算不完，已拒绝。"
                "请改用对数或直接给近似值。"
            )
        return op(left, right)
    if isinstance(node, ast.UnaryOp):
        op = _UNARYOPS.get(type(node.op))
        if op is None:
            raise ToolContractError(
                f"calculate 不支持这个一元运算符：{type(node.op).__name__}。"
            )
        return op(_eval_node(node.operand))
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCS:
            # 用 ``ast.unparse`` 回显被拒的那段调用形态：模型写的是
            # ``(1).bit_length()`` 这种属性调用时，只报"不支持"它不知道自己错在哪，
            # 换个写法会继续撞同一堵墙。
            shown = ast.unparse(node.func) if hasattr(ast, "unparse") else "?"
            raise ToolContractError(
                f"calculate 不支持这个函数：{shown}。"
                f"可用的：{'、'.join(sorted(_FUNCS))}。"
                "也只能调用它们，不能调用对象上的方法。"
            )
        if node.keywords:
            raise ToolContractError("calculate 的函数不接受关键字参数，请按位置传。")
        return _FUNCS[node.func.id](*[_eval_node(a) for a in node.args])
    if isinstance(node, ast.Name):
        if node.id in _CONSTS:
            return _CONSTS[node.id]
        raise ToolContractError(
            f"calculate 不认识名字 {node.id!r}。常量只有 pi 和 e；"
            "要算的东西必须是字面量或上面列出的函数。"
        )
    raise ToolContractError(
        f"calculate 不支持这种写法（{type(node).__name__}）。"
        "请只写算术表达式，例如 (1200-350)*0.8/sqrt(2)。"
    )


def _format_number(value: Any) -> str:
    """把结果写成**给人看的**形式，并把"太大 / 不是有限数"拦在这里。"""
    if isinstance(value, complex):
        raise ToolContractError(
            "计算结果落到了复数范围（例如对负数开方）。请确认输入是否符合实际含义。"
        )
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ToolContractError(
                "计算结果不是有限数（溢出或除以零）。请检查数量级后重新计算。"
            )
        if value.is_integer() and abs(value) < 1e16:
            return str(int(value))
        return f"{value:.10g}"
    if isinstance(value, int):
        if len(str(abs(value))) > _MAX_RESULT_DIGITS:
            raise ToolContractError(
                f"结果有 {len(str(abs(value)))} 位，超过上界 {_MAX_RESULT_DIGITS} 位，已拒绝。"
            )
        return str(value)
    raise ToolContractError(f"计算结果类型不支持：{type(value).__name__}。")


@function_tool(failure_error_function=tool_error_handler("calculate"))
@_isolated("calculate")
def calculate(ctx: RunContextWrapper[TaskContext], expression: str) -> str:
    """计算一个算术表达式，返回精确结果。

    凡是要给出的数字结论（合计、占比、增长率、换算）都用它算一遍，
    不要心算 —— 心算错了从结果上看不出来。

    ⚠️ **只算数值，不支持日期**。``2027-01-01 - 2026-10-31`` 这类写法会被当成
    三个数字相减（甚至直接报语法错），不要这样用；要算两个日期差几天，先用
    ``get_current_time`` 确认起点，再把天数拆成整月 + 零头自己相加。

    Args:
        expression: 算术表达式，例如 ``(1200-350)*0.8``。
            支持 ``+ - * / // % **``、括号，以及 abs/round/min/max/sqrt/log/log10/exp/
            floor/ceil/sin/cos/tan 与常量 pi、e。
    """
    text = (expression or "").strip()
    if not text:
        raise ToolContractError("calculate 的 expression 是空的：没有表达式可算，已拒绝。")
    if len(text) > _MAX_EXPR_CHARS:
        raise ToolContractError(
            f"表达式有 {len(text)} 字符，超过上界 {_MAX_EXPR_CHARS}："
            "这看起来不是一道算式。请只传算式本身。"
        )
    # ★ 日期写法要在**解析之前**拦，并且单独给一句人话。
    # 实测（2026-10-31 三次评测、每次一条）：模型问"离元旦还有多少天"时会写
    # ``2027-01-01 - 今天``，两种错误文案都出现过 ——
    #   ``不支持这种写法（Attribute）``（它写成 datetime(...)）与
    #   ``leading zeros in decimal integer literals…``（``01`` 被当八进制）。
    # 后者是 Python 解析器的英文内部错误，对模型零可操作性，它只能盲改。
    if _DATE_LIKE.search(text):
        raise ToolContractError(
            "calculate 只算数值，不支持日期（像 2027-01-01 这样的写法会被当成减法）。"
            "要算两个日期相差几天：先用 get_current_time 确认起点，"
            "再按整月天数 + 零头天数相加，最后用本工具做一次纯数字加法。"
        )
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as e:
        raise ToolContractError(
            f"这不是一个合法的算术表达式：{e.msg}。请检查括号与运算符。"
            "（若写的是日期，本工具不支持日期运算。）"
        ) from e
    try:
        value = _eval_node(tree)
    except ZeroDivisionError as e:
        raise ToolContractError("除数是零：这道算式没有结果，请检查输入。") from e
    except (OverflowError, ValueError) as e:
        raise ToolContractError(f"计算失败：{e}。请检查输入的数量级或取值范围。") from e
    return f"{text} = {_format_number(value)}"


@function_tool(failure_error_function=tool_error_handler("list_assets"))
@_isolated("list_assets")
def list_assets(ctx: RunContextWrapper[TaskContext]) -> str:
    """列出本次任务已经落盘的文件（名称、大小、修改时间）。

    想确认"手上到底有哪些文件"时用它 —— 不要凭记忆猜文件名：
    文件名是由 ``save_text_asset`` 的参数规范化后生成的，与你写的不一定一致。
    """
    base = _asset_base(ctx)
    if not base.is_dir():
        return "本次任务还没有落盘任何文件。"
    entries = sorted(
        (p for p in base.iterdir() if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not entries:
        return "本次任务还没有落盘任何文件。"
    lines = [f"共 {len(entries)} 个文件（按修改时间倒序，最多列 50 个）："]
    for path in entries[:50]:
        stat = path.stat()
        stamp = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        lines.append(f"- {path.name}（{stat.st_size} 字节，{stamp}）")
    if len(entries) > 50:
        lines.append(f"…其余 {len(entries) - 50} 个未列出。")
    return "\n".join(lines)


@function_tool(failure_error_function=tool_error_handler("read_asset"))
@_isolated("read_asset")
def read_asset(ctx: RunContextWrapper[TaskContext], name: str) -> str:
    """读回本次任务已经落盘的文件正文。

    改稿、续写、核对上一步写了什么时用它，而不是靠对话历史回忆 ——
    历史可能已经被裁剪过，而文件是一直在的。

    Args:
        name: 文件名（``list_assets`` 返回的那个名字，含扩展名）。
    """
    wanted = (name or "").strip()
    if not wanted:
        raise ToolContractError(
            "read_asset 的 name 是空的：不知道要读哪个文件，已拒绝。"
            "先调用 list_assets 看有哪些文件。"
        )
    base = _asset_base(ctx).resolve()
    target = (base / wanted).resolve()
    # ⚠️ 必须先 resolve 再比前缀：``../secret.txt`` 这种写法在字符串层面看不出来，
    # 只有解析成真实路径之后才知道它有没有跑出目录。这一步是**唯一**的边界检查，
    # 不要因为"name 来自模型、看起来不像路径"就省掉 —— 模型完全可能写出 ../。
    if not target.is_relative_to(base):
        raise ToolContractError(
            f"read_asset 只能读本次任务的落盘目录，{wanted!r} 指到了目录外面（已拒绝）。"
            "请只传 list_assets 返回的文件名。"
        )
    if not target.is_file():
        available = sorted(p.name for p in base.iterdir() if p.is_file())[:20] if base.is_dir() else []
        hint = "、".join(available) if available else "（目录里还没有文件）"
        return f"没有这个文件：{wanted}。当前可读的：{hint}。"
    try:
        limit = max(1, (result_max_chars() or 8000) - 90)
        with target.open(encoding="utf-8") as source:
            preview = source.read(limit + 1)
        if len(preview) > limit:
            return preview[:limit] + f"\n（仅展示前 {limit} 字符，正文仍保存在文件中。）"
        return preview
    except UnicodeDecodeError:
        return f"{wanted} 不是 UTF-8 文本（可能是图片或二进制文件），无法当正文读取。"
    except OSError as e:
        return f"读取 {wanted} 失败：{e}"


# --------------------------------------------------------------------------- #
# 项目空间读写（默认关闭：``AGENT_WORKSPACE_DIR`` 为空时**不暴露**这两个工具）
#
# 为什么默认关闭、而不是"默认允许但限制路径"
# ------------------------------------------
# 给模型一项"能改项目文件"的能力，哪怕围栏再密，也等于把"改写代码/配置"放进
# 它的动作空间 —— 而注入载荷恰恰能左右"调什么、传什么"。默认关闭让**现有行为
# 逐字节不变**（工具不出现在模型面前，评测与缓存都不受影响），要用的人显式打开。
#
# 打开之后的四条保证都在 ``workspace.Workspace`` 里（牢房 / 先读后改 / 原子写 /
# 可回退），这里只做三件事：把"是否启用"读出来、把读过的正文记进
# ``TaskContext.observed``、把覆盖前的比对做掉。
#
# ⚠️ 为什么不用 ``AGENT_ASSET_DIR``：资产目录是**产出**（可随手覆盖、可外发），
# 项目空间是**源码**（覆盖要留备份、要和别人协作）。两者混在一起的后果是
# "删掉草稿"与"删掉源码"用同一条权限。
# --------------------------------------------------------------------------- #
_FILE_RETURN_LIMIT = 20000
"""单次 ``read_file`` 回给模型的字符上限。

超出的部分不截断磁盘内容，只截断**模型看到的那一份**：截断后不能拿去当覆盖
凭据（``workspace.write(observed=...)`` 会因原文不一致而拒绝），所以看长文件时
模型只能分段读 / 局部改 —— 这正是想要的。
"""


#: 查询结果缓存：同一份文件、同一条查询在**一个进程内**只算一次。
#: 键里带 ``mtime_ns`` 与文件大小 —— 文件一改，键就变，旧结果自然失效；
#: 不设 TTL 是因为没有"同一路径、同一大小、同一修改时间但内容不同"的正常情况。
_QUERY_CACHE: dict[tuple, str] = {}
_QUERY_CACHE_MAX = 32
_QUERY_CACHE_LOCK = threading.Lock()


def _project_workspace() -> workspace.Workspace | None:
    """本次运行的项目工作区；未配置时返回 ``None``（= 工具不暴露）。"""
    root = env_str("AGENT_WORKSPACE_DIR", "")
    if not root:
        return None
    return workspace.Workspace(
        Path(root).expanduser(),
        max_bytes=env_int("AGENT_WORKSPACE_MAX_BYTES", 1_000_000, lo=0) or None,
    )


def workspace_tools() -> list[Any]:
    """启用项目空间读写时返回工具；未启用返回空列表。

    前台独立启用其中的只读查询入口。
    """
    return (
        [list_data, read_file, write_file, query_asset]
        if _project_workspace() is not None
        else []
    )


def _workspace_query_enabled(_ctx: Any, _agent: Any) -> bool:
    return bool(env_str("AGENT_WORKSPACE_DIR", ""))


def _read_query_source(ws, rel, extension, sheet):
    if extension in (".xlsx", ".xlsm"):
        raw = ws.read_bytes(rel, limit=assetquery.MAX_FILE_BYTES)
        text, sheet_name, rows, cols = assetquery.xlsx_to_text(raw, sheet=sheet)
        label = f"至少 {rows}" if rows > assetquery.MAX_ROWS else str(rows)
        return text, rows, f"（Excel 工作表 {sheet_name!r}：{label} 行 × {cols} 列，首行当表头）\n"
    return ws.read(rel, limit=assetquery.MAX_FILE_BYTES), None, ""


@functools.lru_cache(maxsize=2)
def _read_cached_source(root, rel, extension, sheet, version):
    return _read_query_source(workspace.Workspace(root), rel, extension, sheet)


@function_tool(failure_error_function=tool_error_handler("list_data"),
               is_enabled=_workspace_query_enabled)
@_isolated("list_data")
def list_data(ctx: RunContextWrapper[TaskContext], prefix: str = "") -> str:
    """列出项目空间里有哪些文件（路径、字节数、修改时间）。

    先看清单再决定查哪个文件 —— 不知道有什么，就只能猜文件名，而猜错一次
    就浪费一轮。它是一个目录视图，不读文件内容，几行就能回完。

    列出来的都是**这里真的能打开**的文件：凭据类文件、密钥、``.backup`` 不出现。

    Args:
        prefix: 只看某个子目录（相对路径，可留空看全部）。
    """
    ws = _project_workspace()
    if ws is None:
        raise ToolContractError(
            "项目空间读写没有启用（AGENT_WORKSPACE_DIR 为空）：list_data 不可用。"
        )
    entries = ws.list(prefix, limit=200)
    if not entries:
        where = f"{prefix} 下" if (prefix or "").strip() else "工作区里"
        return f"{where}没有文件。"
    lines = ["路径\t字节\t修改时间"]
    for rel, size, mtime in entries:
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime))
        lines.append(f"{rel}\t{size}\t{stamp}")
    if len(entries) >= 200:
        lines.append("…（只列了前 200 个；用 prefix 缩小范围。）")
    lines.append("（表格类文件（csv/xlsx/json）可用 query_asset describe/head 查看结构和样例。）")
    return "\n".join(lines)


@function_tool(failure_error_function=tool_error_handler("read_file"))
@_isolated("read_file")
def read_file(ctx: RunContextWrapper[TaskContext], path: str) -> str:
    """读取项目空间内的一个 UTF-8 文本文件。

    改某个文件之前**先用它读一遍**：覆盖已有文件时服务端会比对"你读到的正文"
    与磁盘现状，没读过就会被拒绝。这不是多余的确认 —— 凭记忆整段重写会把别人
    这几轮改的内容一起覆盖掉，而且覆盖后没有任何地方能看出丢过东西。

    Args:
        path: 项目空间内的**相对**路径（例如 ``src/agents/tools.py``）。
            不接受绝对路径与 ``..``。
    """
    ws = _project_workspace()
    if ws is None:
        raise ToolContractError(
            "项目空间读写没有启用（AGENT_WORKSPACE_DIR 为空）：read_file 不可用。"
            "需要读取项目内文件时，请让使用者先配置工作区目录。"
        )
    rel = (path or "").strip()
    text = ws.read(rel)
    ctx.context.observed[rel] = text
    if len(text) > _FILE_RETURN_LIMIT:
        return (
            text[:_FILE_RETURN_LIMIT]
            + f"\n…（全文共 {len(text)} 字符，这里只显示前 {_FILE_RETURN_LIMIT} 字符；"
            "要改它请只改你能确认的部分，服务端会以全文做覆盖校验。"
            "如果只是想从里面取出某些值/行，改用 query_asset —— 它把原文留在服务端，"
            "只回结果，不会让后面每一轮都背着这份全文。）"
        )
    return text


@function_tool(failure_error_function=tool_error_handler("write_file"))
@_isolated("write_file")
def write_file(ctx: RunContextWrapper[TaskContext], path: str, content: str) -> str:
    """在项目空间内新建或整份改写一个文本文件。

    新建：直接写。
    改写：**必须先在本轮用 ``read_file`` 读过它**，且读完之后文件没被别人改过；
    否则拒绝。写入是原子的（不会留下半截文件），覆盖前会在
    ``<工作区>/.backup/`` 留一份旧内容。

    它只能写工作区里的相对路径：绝对路径、``..``、符号链接逃逸、``.env`` /
    私钥 / 证书 / ``.git`` 一律拒绝。删除文件不在本工具范围内。

    Args:
        path: 项目空间内的相对路径。
        content: 文件的**完整**新正文（整份替换，不是追加）。
    """
    ws = _project_workspace()
    if ws is None:
        raise ToolContractError(
            "项目空间读写没有启用（AGENT_WORKSPACE_DIR 为空）：write_file 不可用。"
        )
    rel = (path or "").strip()
    state = ctx.context
    if ws.classify(rel) == "overwrite":
        seen = state.observed.get(rel)
        if seen is None:
            raise ToolContractError(
                f"{rel} 已经存在。改已有文件前必须先用 read_file 读一遍（本轮内）—— "
                "凭记忆整段重写会把别人这几轮的修改一起覆盖掉。"
            )
        current = ws.read(rel)
        if current != seen:
            raise ToolContractError(
                f"{rel} 在你读取之后被改过：请重新 read_file，再基于最新内容改写。"
            )
        ws.write(rel, content, require_observed=True, observed=seen,
                 before_commit=lambda: _check_stop(state))
    else:
        ws.write(rel, content, before_commit=lambda: _check_stop(state))
    state.observed[rel] = content
    return f"已写入 {rel}（{len(content)} 字符，{len(content.encode('utf-8'))} 字节）。"


@function_tool(failure_error_function=tool_error_handler("query_asset"),
               is_enabled=_workspace_query_enabled)
@_isolated("query_asset")
def query_asset(
    ctx: RunContextWrapper[TaskContext],
    path: str,
    op: str = "head",
    sheet: str = "",
    column: str = "",
    by: str = "",
    agg: str = "",
    value: str = "",
    pattern: str = "",
    sql: str = "",
    limit: int = 20,
    offset: int = 0,
) -> str:
    """在**不把原文放进上下文**的前提下，查询项目空间里的大文件。

    为什么需要它：工具返回会进对话历史，而历史每一轮都要重新送进模型 ——
    读一份 10 万行的 CSV 不是花一次钱，而是**之后每一次调用都花一次**。用这个工具
    让数据在进程里算完，只把"答案"送回来（合计、分组表、命中的几行）。

    支持的数据：CSV/TSV（自动识别分隔符与表头）、Excel（``.xlsx``/``.xlsm``，首行
    当表头）、JSON 对象数组、纯文本（按行）。不确定结构就先 ``describe``。

    操作：
      · ``describe`` —— 列名 / 类型 / 非空率 / 示例（**第一次碰一个文件先看它**）
      · ``head`` —— 前 N 行（先看一眼结构时用）
      · ``slice`` —— 第 ``offset`` 行起 N 行
      · ``stats`` —— 某一列的 合计 / 均值 / 最小 / 最大（要 ``column``）
      · ``group`` —— 按 ``by`` 分组后对 ``column`` 做 ``agg``（count/sum/mean/min/max）
      · ``filter`` —— ``column`` 等于 ``value`` 的行
      · ``grep`` —— 纯文本里正则命中 ``pattern`` 的行
      · ``sql`` —— 在这个文件上跑一条**只读** SQL（``sql`` 参数）。数据被装成一张叫
        ``data`` 的表，列名就是表头。任意分组/窗口/自定义条件都走这条；只允许
        SELECT / WITH，能读别的文件、改数据、读元数据的语句一律拒绝，超过 2 秒中止

    什么时候别用它：不确定文件长什么样时先用它 ``describe``/``head``，**不要**先用
    ``read_file`` 把整份读进来 —— 那次读入会把后面每一轮的上下文都撑大。

    要算的东西用固定算子表达不了（交集、环比、窗口、多列条件）时用 ``sql``：它同样
    只回结果，但逻辑由你写。写完先 ``limit`` 小一点看一眼，别一上来就 ``select *``。

    同一个文件、同一条查询在一次进程里会直接复用上次结果（键含文件大小与修改时间，
    文件一变就失效），重复问不会重复计算。

    Args:
        path: 项目空间内的**相对**路径。
        op: 操作名，默认 ``head``。
        sheet: 只对 Excel 有效：工作表名（留空取第一个）。
        column: 要统计/聚合/过滤的列名（大小写不敏感）。
        by: ``group`` 的分组列名。
        agg: ``group`` 的聚合方式，默认 ``count``。
        value: ``filter`` 要匹配的值。
        pattern: ``grep`` 的正则。
        sql: ``op="sql"`` 时要跑的查询（表名 ``data``，列名即表头）。
        limit: 最多返回多少行/组（1~200，默认 20）。
        offset: ``slice`` 的起始行（从 0 开始）。
    """
    ws = _project_workspace()
    if ws is None:
        raise ToolContractError(
            "项目空间读写没有启用（AGENT_WORKSPACE_DIR 为空）：query_asset 不可用。"
        )
    rel = (path or "").strip()
    chosen = (op or "head").strip().lower()
    quarter = required_quarter(ctx.context, [rel]) if isinstance(ctx.context, TaskContext) else None
    target = ws.path(rel)
    try:
        stat = target.stat()
    except OSError:
        stat = None

    key: tuple | None = None
    if stat is not None:
        key = (
            target,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
            stat.st_size,
            chosen,
            sheet,
            column,
            by,
            agg,
            value,
            pattern,
            sql,
            limit,
            offset,
            quarter,
        )
        with _QUERY_CACHE_LOCK:
            cached = _QUERY_CACHE.get(key)
        if cached is not None:
            observability.counter("agent_asset_query_cache_hits_total")
            if isinstance(ctx.context, TaskContext) and scoped_total(ctx.context.goal, cached, chosen) is not None:
                ctx.context.table_source_versions[source_path(rel)] = list(key[1:4])
            return cached

    started = time.monotonic()
    extension = target.suffix.lower()
    if stat is not None:
        text, excel_rows, note = _read_cached_source(
            ws.root, rel, extension, sheet,
            (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, assetquery.MAX_ROWS),
        )
    else:
        text, excel_rows, note = _read_query_source(ws, rel, extension, sheet)
    observability.histogram("agent_asset_query_seconds", time.monotonic() - started, stage="read_source")
    if len(text) > assetquery.MAX_FILE_BYTES:
        raise ToolContractError(
            f"{rel} 太大（{len(text)} 字符 > {assetquery.MAX_FILE_BYTES}）："
            "这不是查询该解决的问题。先确认是不是拿错了文件，或让使用者先切分。"
        )
    try:
        out = assetquery.run(
            text,
            op=chosen,
            column=column,
            by=by,
            agg=agg,
            value=value,
            pattern=pattern,
            sql=sql,
            limit=limit,
            offset=offset,
            excel_rows=excel_rows,
            format_hint={".csv": "csv", ".tsv": "csv", ".json": "json"}.get(extension, ""),
            **({"quarter": quarter} if quarter is not None else {}),
        )
    except assetquery.QueryError:
        observability.counter("agent_asset_query_total", op=chosen, result="rejected")
        raise
    saved = max(0, len(text) - len(out))
    observability.counter("agent_asset_query_total", op=chosen, result="ok")
    if saved:
        observability.counter("agent_asset_query_chars_saved_total", amount=saved)
    source_label = "读取的工作表文本" if excel_rows is not None else "原文"
    result = (
        f"{note}{out}\n"
        f"（{source_label} {len(text)} 字符没有进上下文，本次只返回 {len(out)} 字符。）"
    )
    if key is not None:
        if isinstance(ctx.context, TaskContext) and scoped_total(ctx.context.goal, result, chosen) is not None:
            ctx.context.table_source_versions[source_path(rel)] = list(key[1:4])
        with _QUERY_CACHE_LOCK:
            if key not in _QUERY_CACHE and len(_QUERY_CACHE) >= _QUERY_CACHE_MAX:
                _QUERY_CACHE.pop(next(iter(_QUERY_CACHE)))
            _QUERY_CACHE[key] = result
    return result


@function_tool(failure_error_function=tool_error_handler("query_chat_data"))
async def query_chat_data(ctx: RunContextWrapper[TaskContext], reference: str,
                          op: str = "describe", limit: int = 20, offset: int = 0,
                          sql: str = "", pattern: str = "", step_number: int = 0) -> str:
    """按当前会话提供的数据引用预览或查询大段原文。

    Args:
        reference: 用户消息里的会话数据编号。
        op: describe 看结构，head/slice 预览，grep 搜索，sql 执行只读 SQL。raw 按 offset 读原信，最多 4000 字符。
        limit: 返回行数。
        offset: slice 的起始行，从 0 开始。
        sql: 查询语句，表名为 data。
        pattern: grep 的搜索模式。
        step_number: 对执行记录引用，按编号读取指定动作。普通会话数据不使用。
    """
    policy.check("query_chat_data")
    check_plan_attempt(ctx.context, "query_chat_data", getattr(ctx, "tool_call_id", ""))
    body = await chat_data.read(reference, ctx.context)
    if body is None:
        raise ToolContractError("当前会话找不到该数据引用。")
    if step_number:
        try:
            entry = json.loads(body)
        except ValueError:
            entry = None
        if (not isinstance(entry, dict) or entry.get("kind") != "step_history"
                or not isinstance(entry.get("steps"), list)):
            raise ToolContractError("该引用不是执行记录。")
        step = next((step for step in entry["steps"]
                     if isinstance(step, dict) and step.get("number") == step_number), None)
        if step is None:
            raise ToolContractError("执行记录中没有该步骤编号。")
        return _data_result(ctx, "query_chat_data", guard.wrap_context(json.dumps(step, ensure_ascii=False)))
    if op == "raw":
        begin = max(0, offset)
        end = min(len(body), begin + 4000)
        note = f"（原文字符 {begin}–{end}，总长 {len(body)}。"
        note += f"继续用 offset={end}。）" if end < len(body) else "已到末尾。）"
        return _data_result(ctx, "query_chat_data", note + "\n" + guard.wrap_context(body[begin:end]))
    source, format_hint = chat_data.payload(body)
    result = await run_tool_step(assetquery.run, source, tool="query_chat_data",
                                 format_hint=format_hint, op=op, limit=limit,
                                 offset=offset, sql=sql, pattern=pattern)
    return _data_result(ctx, "query_chat_data", guard.wrap_context(result))


@function_tool(failure_error_function=tool_error_handler("query_tables"),
               is_enabled=_workspace_query_enabled)
@_isolated("query_tables")
def query_tables(ctx: RunContextWrapper[TaskContext], paths: list[str], sql: str,
                 sheets: list[str] | None = None, limit: int = 20) -> str:
    """完整扫描一到四张工作区源表，再用只读 SQL 做全量聚合或关联。

    Args:
        paths: 工作区相对路径。按顺序命名为 data、data2、data3、data4。
        sql: 单条 SELECT 或 WITH。源列保留文本，数值比较请显式 CAST。
        sheets: 与 paths 同序的 Excel 工作表名。空字符串选择首个工作表。
        limit: 只限制返回行数，源数据仍完整扫描。
    """
    ws = _project_workspace()
    if ws is None:
        raise ToolContractError("未配置 AGENT_WORKSPACE_DIR。")
    if not 1 <= len(paths) <= 4 or (sheets is not None and len(sheets) != len(paths)):
        raise ToolContractError("请选择一到四张源表；sheets 必须与 paths 同长度。")
    sources = [(ws.path(path), sheet) for path, sheet in zip(paths, sheets or [""] * len(paths))]
    quarter = required_quarter(ctx.context, paths) if isinstance(ctx.context, TaskContext) else None
    return guard.wrap_context(tablequery.run(sources, sql, limit, quarter=quarter))


# --------------------------------------------------------------------------- #
# 检索：真实知识库（按租户分片的检索器由上下文注入）
# --------------------------------------------------------------------------- #
@function_tool(failure_error_function=tool_error_handler("kb_search"))
@_isolated("kb_search")
def kb_search(ctx: RunContextWrapper[TaskContext], query: str, top_k: int = DEFAULT_TOP_K) -> str:
    """在知识库里检索与 query 相关的原文片段，返回带出处编号（形如 [1]）的条目。

    这是**唯一**获取事实的途径：凡是要写进结论的数字、配置项、接口路径，
    都必须来自本工具的返回；检索不到就如实说检索不到。

    Args:
        query: 检索问题。关键词或自然语言都可以。
        top_k: 最多返回几条片段。
    """
    context = ctx.context
    if not isinstance(context, TaskContext) or context.retriever_factory is None:
        observability.counter("rag_hits_total", result="unavailable", via="agent")
        raise RuntimeError("检索不可用：本实例未配置知识库（DOCS_DIR 为空或检索器装配失败）。")

    limit = max(1, min(int(top_k or DEFAULT_TOP_K), 10))
    context.stats.retrieval_calls += 1
    started = time.perf_counter()
    try:
        hits = context.retriever_factory().search(query, top_k=limit)
    except Exception as e:  # noqa: BLE001  检索失败不该把整条 agent 链路带崩
        observability.counter("rag_hits_total", result="error", via="agent")
        observability.counter("rag_retrieval_degraded_total", stage="agent_search")
        logging.warning("agent 链路检索失败：%s", type(e).__name__)
        raise RuntimeError("检索失败（知识库暂时不可用），无法提供带出处的结论。") from None
    finally:
        observability.histogram(
            "rag_retrieval_duration_seconds", time.perf_counter() - started, via="agent"
        )

    if not hits:
        observability.counter("rag_hits_total", result="empty", via="agent")
        context.stats.empty_retrievals += 1
        logging.info("agent 链路检索空召回（query=%.60s）", query)
        return "检索不到与这个问题相关的片段。"

    observability.counter("rag_hits_total", result="hit", via="agent")
    context.stats.retrieved_chunks += len(hits)

    fresh = build_citations(hits)
    # 契约检查：**「检索到了」不等于「拿到了能用的东西」**。索引损坏 / 解析退化时，
    # 片段会带着出处却没有正文 —— 那种结果拼进上下文就是一堆空条目，而模型会把它
    # 当成"查过了、没有结论"继续往下写，最终交出一份没有依据的答复。
    # 按"检索失败"处理比按"空召回"更准：空召回是知识库里真没有，这是有但没有内容。
    usable = [c for c in fresh if str(c.get("snippet") or "").strip()]
    if not usable:
        observability.counter("rag_hits_total", result="unparsable", via="agent")
        observability.counter("rag_retrieval_degraded_total", stage="agent_empty_snippet")
        logging.warning(
            "agent 链路检索到 %d 条片段但正文全为空（索引可能损坏），按检索失败处理", len(hits)
        )
        raise RuntimeError("检索到的片段没有正文（索引可能损坏），无法提供带出处的结论。")

    # 引用编号**全局唯一**：多次检索时按已有条数偏移。不偏移的话，每轮检索都从
    # [1] 重新编号，出口护栏会把第二次检索的 [1] 当成"重复编号"或漏判。
    def key(cite):
        return (cite.get("source_path") or cite.get("source"), cite.get("chunk_id"),
                cite.get("page"), cite.get("snippet"))

    with _DATA_OUTPUT_LOCK:
        seen = {key(cite): cite["n"] for cite in context.citations}
        pending = []
        lines = []
        for cite in usable:
            identity = key(cite)
            if identity in seen:
                lines.append(f"[{seen[identity]}] 已返回的同一片段。")
                continue
            cite["n"] = len(context.citations) + len(pending) + 1
            seen[identity] = cite["n"]
            pending.append(cite)
            page_label = f"（第 {cite['page']} 页）" if cite.get("page") else ""
            lines.append(f"[{cite['n']}] {cite.get('source', '?')}{page_label}\n{cite['snippet']}")
        fenced = guard.wrap_context("\n\n".join(lines))
        result = _data_result(ctx, "kb_search", fenced)
        if result.endswith(fenced):
            context.citations.extend(pending)
        return result


# --------------------------------------------------------------------------- #
# 任务计划：开局把步骤摊开，每一步绑定一个可核对的结果（2026-12-05）
#
# 为什么要有它
# ------------
# 在这之前，"进度"只存在于两个地方：模型自己写在正文里的清单（压缩会吃掉，也没法
# 核对），以及 StepLog 的动作流水（只有"调了什么"，没有"要做出什么"）。于是出现两种
# 假象：① 假完成 —— 说"三步都做完了"，实际只调了一次检索；② 跑偏 —— 做到一半换成
# 别的目标，用户直到交付才发现。
#
# 这里把"要做出什么"变成数据：每一步带 ``expect``（可核对物），完成时报 ``result``
# （同一把尺子），由 ``plan`` 模块做结构性校验 —— 不判断内容对不对（那做不到），只
# 拒绝"没有任何可核对物"和"零动作的完成声明"。
#
# 为什么不做强制拦截：短任务本来不必规划（用户口径 2026-12-05），让模型自己判断；
# 计划没做完也不挡交付，只提醒一次并放行 —— 挡住交付只会让用户拿到更少的东西。
# --------------------------------------------------------------------------- #
def _ok_actions_this_run(context: TaskContext) -> int:
    """本轮已经成功的非计划类动作总数，用于整份计划的完成度检查。"""
    return sum(
        1
        for step in getattr(getattr(context, "steps", None), "steps", ()) or ()
        if getattr(step, "status", "") == "ok"
        and getattr(step, "tool", "") not in (*plan.PLAN_TOOLS, "discover_task_tools")
    )


@function_tool(failure_error_function=tool_error_handler("update_plan"))
@_isolated("update_plan")
def update_plan(
    ctx: RunContextWrapper[TaskContext],
    steps: list[plan.PlanStepInput],
    reason: str = "",
) -> str:
    """为这次任务写下**显式计划**：2~6 步，每一步绑定一个可核对的结果。

    什么时候用：这次要做的事需要多步、多个工具配合、中途可能偏离目标时（例如"查资料
    → 算清楚 → 写成文档 → 交付"）。**一开始就调用**，不要做到一半才补计划。

    计划要覆盖**从开局到最后交付**的整条路：最后一步通常就是"把结果交付出去"。
    中途发现路走不通或该拆得更细：可以再调一次本工具改计划 —— 已经标过 done/blocked
    的步骤必须按原样保留（标题与预期都不变），只改还没做的部分。删掉已收尾的步骤、
    改它的预期、或调整它们的先后顺序，都会被拒绝。

    什么时候不用：一句话能答完、单次检索就能回答、纯闲聊 —— 这些不需要计划，
    调用本工具只会多绕一圈。

    Args:
        steps: 按执行顺序排列的步骤，通常 2~6 步（最多 12 步）。每一步都要给：
            - title：这一步要做什么，一句话说清（≥6 字）；
            - expect：**预期结果**，必须含可核对物 —— 数字、文件路径、引用的原文片段、
              带扩展名的文件名。写"完成调研"这种没有核对物的不算。
              例：「3 条结论，每条带 [n] 出处」「var/agent_assets/report.md 写出 2KB 以上」
              「算出 2025 年同比增幅，保留两位小数」。
        reason: **只在改已有计划时必填**：为什么改，至少 8 字，并引用一件已经发生的
            事（某步 blocked / 某工具连续失败 / 材料里没有那份数据）。首次写计划不用。
            评审会拿它和工具流水对照 —— 说不清依据的改路会被要求先提供依据。

    Returns:
        计划已记录时的下一步提示；被拒时 ToolContractError 会带着"缺什么"回给你。
    """
    context = ctx.context
    if not isinstance(context, TaskContext):
        raise ToolContractError("update_plan 需要任务上下文：这次无法记录计划。")
    existing = context.plan
    try:
        # 有旧计划就"改还没做的那部分"：已经 done/blocked 的步骤必须原样留下，
        # 其余随便改（理由见 plan.revise 的 docstring）。计划不是开头写死的一句话，
        # 它要从头到尾都对得上实际做法。
        fresh = plan.build(steps) if existing is None else plan.revise(existing, steps)
        if existing is None and requested_sources(context.goal):
            first = fresh.steps[0].title
            if ("知识库" in first or "网页搜索" in first) and not re.search(
                r"知识库|网页|政策|法规|外部", context.goal,
            ):
                raise plan.PlanRejected("已指定统计源表，请先读取表结构或查询原表。", "wrong_source")
    except plan.PlanRejected as rejected:
        observability.counter("agent_plan_rejected_total", reason=rejected.reason)
        raise
    if existing is not None:
        # 修订要过审批闸：``plan.revise`` 只守机械形状，看不出"新路已经把目标改小了"。
        # 顺序固定 —— 先确定性预检（不调模型），再送审，最后才应用。前两步任何一步
        # 不过，``context.plan`` 都保持原样（逐字节不变，见 ``planreview`` 的说明）。
        if not planreview.material(existing, fresh):
            return (
                "计划没有变化（未完成部分的标题与预期都没变），不记修订。\n"
                + existing.render()
            )
        book = planreview.state(context)
        if book.revisions >= planreview.MAX_REVISIONS:
            observability.counter("agent_plan_rejected_total", reason="too_many_revisions")
            raise plan.PlanRejected(
                f"这一轮已经修订过 {book.revisions} 次计划（上限 "
                f"{planreview.MAX_REVISIONS} 次）。请回到当前计划继续做；"
                "确实做不下去的步骤用 finish_step 标成 blocked 并写清卡在哪"
                "（标 blocked 不需要审批），再决定怎么收尾。",
                "too_many_revisions",
            )
        note = " ".join(str(reason or "").split())
        if len(note) < planreview.MIN_REASON_CHARS:
            observability.counter("agent_plan_rejected_total", reason="no_reason")
            raise plan.PlanRejected(
                "改计划必须说明**为什么**要改（reason 至少 "
                f"{planreview.MIN_REASON_CHARS} 字，并引用一件已经发生的事）。"
                "例如「第 2 步 blocked：知识库里没有 2026 年的条款」。"
                "没有依据的改路，评审无从判断新路还通不通向原目标。",
                "no_reason",
            )
        decision = planreview.decide(context, fresh, reason=note)
        if not decision.allow:
            raise plan.PlanRejected(
                f"计划修订被拒（{decision.problem}）：{decision.reason}\n"
                "计划保持原样。两条出路：① 按现在的计划继续做；"
                "② 把确实做不下去的那一步用 finish_step 标成 blocked 并写清卡在哪"
                "（标 blocked 不需要审批），再决定怎么收尾。",
                "review_denied",
            )
        book.revisions += 1
        book.denied = 0
        observability.counter("agent_plan_revision_total", decision=decision.status)
    action = "revised" if existing is not None else "declared"
    context.plan = fresh
    observability.counter("agent_plan_total", action=action)
    kept = "" if existing is None else (
        f"（已收尾的 {existing.counts()['done'] + existing.counts()['blocked']} 步原样保留，"
        "其余换成了新写法）"
    )
    nxt = next((s for s in fresh.steps if s.status in ("pending", "doing")), None)
    return (
        f"计划已记录（{len(fresh.steps)} 步，编号 {fresh.steps[0].id}~{fresh.steps[-1].id}）"
        f"{kept}：\n"
        + fresh.render()
        + (
            f"\n下一步做第 {nxt.id} 步。每做完一步就用 finish_step 标 done，并把这一步"
            "**产出的具体结果**（数字 / 文件路径 / 引用片段）写进 result。"
            if nxt is not None
            else "\n计划已经全部收尾，可以交付了。"
        )
    )


@function_tool(failure_error_function=tool_error_handler("finish_step"))
@_isolated("finish_step")
def finish_step(
    ctx: RunContextWrapper[TaskContext],
    step_id: str,
    status: str = "done",
    result: str = "",
) -> str:
    """更新计划里某一步的进度 —— **每做完一步就调用一次**，别等全部做完再补。

    Args:
        step_id: update_plan 返回的步骤编号（"1"、"2"……）。
        status: done = 做完了；blocked = 做不下去/不需要了（必须写清卡在哪）；
            doing = 正在做。
        result: 这一步的结果。done 时写**产出了什么**，blocked 时写**卡在哪**
            （缺什么、谁才能解、下一步怎么办）。必须含可核对物：数字、文件路径、
            引用的原文片段 —— 只写"已完成""已处理"会被拒，因为读完仍然看不出
            这一步到底成没成。

    Returns:
        最新的完成度与剩余步骤；被拒时 ToolContractError 会说明缺什么。
    """
    context = ctx.context
    if not isinstance(context, TaskContext):
        raise ToolContractError("finish_step 需要任务上下文：这次无法更新计划。")
    current = context.plan
    if current is None:
        raise plan.PlanRejected(
            "还没有计划：先用 update_plan 写下这次要做哪几步，再用本工具更新进度。",
            "no_plan",
        )
    try:
        target = current.get(step_id)
        if target is not None and (status.strip().lower() or "done") == "done":
            evidence = [
                action.seq for action in context.steps.steps
                if action.status == "ok" and action.settled
                and action.seq > target.evidence_after
                and action.call_id not in context.reflection.revoked
                and action.plan_key == plan_step_key(target)
                and action.tool not in (*plan.PLAN_TOOLS, "deliver", "get_current_time", "discover_task_tools")
            ]
            if not evidence:
                raise plan.PlanRejected(
                    f"第 {target.id} 步需要本步骤的成功工具动作作为证据。请先执行并记录结果。",
                    "unsupported",
                )
        else:
            evidence = []
        step = plan.mark(
            current,
            step_id,
            status,
            result,
            ok_actions=_ok_actions_this_run(context),
        )
        if evidence:
            step.evidence_actions = evidence
    except plan.PlanRejected as rejected:
        observability.counter("agent_plan_rejected_total", reason=rejected.reason)
        raise
    observability.counter("agent_plan_step_total", status=step.status)
    counts = current.counts()
    if current.closed():
        # 计划走到头了：done 全绿是"做完"，混着 blocked 是"做完了能做的"。
        # 两种都算收尾，但要分开数 —— 否则"计划完成率"会把卡住的任务算成成功。
        outcome = "blocked" if counts["blocked"] else "done"
        observability.counter("agent_plan_closed_total", outcome=outcome)
    head = (
        f"第 {step.id} 步已标成 {step.status}"
        f"（{counts['done']}/{len(current.steps)} 已完成）。"
    )
    left = current.unfinished()
    if not left:
        return head + " 计划已全部收尾，可以交付了。"
    return head + "还没收尾：" + "；".join(f"{s.id}. {s.title}" for s in left[:5]) + "。"


# --------------------------------------------------------------------------- #
# 落盘：确定性步骤
#
# ⚠️ 两个落盘工具都挂了 ``needs_approval``（加固阶段三）—— 它们**撤销不了**
# （退回白名单里没有它们：删掉对话里那一步，磁盘上的文件不会消失），而且现有的人工
# 审核审的是**最终草稿**，等审到时文件早落盘了。所以事前必须有人点头。
#
# 回调读的是总开关 ``AGENT_TOOL_APPROVAL``（**默认关**）：关着时这两个工具的行为与
# 改造前逐字节一致。开与关的差别、以及"停下来"之后要配套什么，见 ``approval`` 模块。
# --------------------------------------------------------------------------- #
def _asset_workspace(base: Path) -> workspace.Workspace:
    """资产目录的写入口：单文件上限由 ``AGENT_ASSET_MAX_BYTES`` 控制（0 = 不限）。"""
    limit = env_int("AGENT_ASSET_MAX_BYTES", 8_000_000, lo=0)
    return workspace.Workspace(base, max_bytes=limit or None)


@function_tool(
    failure_error_function=tool_error_handler("save_text_asset"),
    needs_approval=approval.needs_approval_callback,
)
@_isolated("save_text_asset")
def save_text_asset(ctx: RunContextWrapper[TaskContext], name: str, content: str) -> str:
    """把一段文本落盘成资产文件，返回资产路径。

    ⚠️ 这是**会留下东西**的动作：文件一旦写出就撤不回（它不在退回白名单里）。
    所以开启审批时，调用本工具前会先停下来请示用户。

    Args:
        name: 文件名主干（不含扩展名）。
        content: 文本正文。
    """
    context = ctx.context
    # 契约检查：空内容会写出去一个**空文件**，而返回值仍然是"已保存"的路径 ——
    # 失败要到用户打开文件时才发现。抛出去才是当场定格成失败（见 ``ToolContractError``）。
    if not (content or "").strip():
        raise ToolContractError(
            "save_text_asset 的 content 是空的：这只会写出一个空文件，已拒绝落盘。"
            "请把要保存的正文整理好放进去再调一次；如果这一步本来就没有内容要写，"
            "就不要调用本工具。"
        )
    base = context.asset_dir if isinstance(context, TaskContext) else Path("var/agent_assets")
    # 落盘走 workspace：原子写（临时文件 + os.replace）—— 写到一半被杀只会留下临时
    # 文件，不会留下半截正文；半截正文最坏的地方是下一轮 read_asset 会把那半截当成
    # "上一版稿子"继续改，而错误已经沉淀进文件里了。覆盖前另有备份与单文件上限。
    path = _asset_workspace(_ensure_dir(Path(base))).write(
        f"{_safe_name(name, 'asset')}.txt", content, before_commit=lambda: _check_stop(context)
    )
    if isinstance(context, TaskContext):
        context.assets.append(str(path))
        context.written_text_assets.add(path)
        context.stats.assets += 1
    observability.counter("agent_assets_total", kind="text")
    return str(path)


@function_tool(
    failure_error_function=tool_error_handler("generate_image"),
    needs_approval=approval.needs_approval_callback,
)
@_isolated("generate_image")
def generate_image(ctx: RunContextWrapper[TaskContext], prompt: str, style: str = "flat") -> str:
    """按画面描述生成一张插图，返回资产路径。

    ⚠️ 这也是**会留下东西**的动作（同 ``save_text_asset``）：生成物落盘就撤不回，
    开启审批时会先停下来请示用户。

    ⚠️ 当前是**占位实现**：只把生成参数写成一份 sidecar 文件（``*.prompt.txt``），
    不调用任何外部图像服务。接入真实图像生成能力时，替换本函数体即可 ——
    契约（入参 prompt/style，出参资产路径，并登记到 ``TaskContext.assets``）不变。
    真实服务一旦接入，"停下来等人点头"会更有价值（生成要花钱、且可能不合规）。

    Args:
        prompt: 画面描述（主体 / 构图 / 光线）。
        style: 风格关键词。
    """
    context = ctx.context
    # 同 ``save_text_asset``：空描述生成出来的东西必然没人能用，而返回值仍是"已生成"。
    if not (prompt or "").strip():
        raise ToolContractError(
            "generate_image 的 prompt 是空的：没有画面描述就生成不出可用的图，已拒绝。"
            "请把主体 / 构图 / 光线写清楚再调一次。"
        )
    base = context.asset_dir if isinstance(context, TaskContext) else Path("var/agent_assets")
    path = _asset_workspace(_ensure_dir(Path(base))).write(
        f"{_safe_name(prompt, 'image')}.prompt.txt",
        f"[placeholder image]\nprompt: {prompt}\nstyle: {style}\n",
        before_commit=lambda: _check_stop(context),
    )
    if isinstance(context, TaskContext):
        context.assets.append(str(path))
        context.stats.assets += 1
    observability.counter("agent_assets_total", kind="image_placeholder")
    return str(path)


# --------------------------------------------------------------------------- #
# 交付：这一次要发给用户的正文（顺带承载"要不要人先过目"这个声明）
#
# 为什么交付要变成一个工具调用，而不是"最终输出就是交付物"（2026-10-20）
# --------------------------------------------------------------------
# 交付前的人审原本挂在图里一个独立节点上（``graph.human_review`` + ``interrupt``）。
# 2026-10-20 把"停下来"搬到官方 ``RunState``（现场存 ``agent_run_state``），
# 那两代实现都随图删掉了。
# 而"按内容决定这一次要不要人看"这件事，官方机制里只有**工具审批**能做
# （模型请求一个需要批准的工具 ⇒ 运行就地停下）。
#
# 于是交付本身必须是一次工具调用：只有"正在交付的那个人"知道这次交的是什么、
# 该不该让人先看。判定时刻也就从"运行结束后的判定表"前移到"交付那一刻"——
# 这两个时刻原本对不上，是这道闸迁过来时唯一真正的约束（见 ``approval`` 模块
# ``delivery_needs_approval`` 的说明）。
#
# ⚠️ 调用它不是强制的：模型不调，``runner`` 照旧用 ``final_output`` 作为答复，
# 行为与改造前逐字节一致。所以"模型忘了调"的后果是**少了一道自选的审核**，
# 不是"用户收不到东西"。
#
# 数字结论的核算提醒（2026-12-05）
# ------------------------------
# "JSON 拼对了、工具也调了，但用的工具不对"最常见的落点是**数字**：正文写「同比增长
# 23.5%」，而这一轮从没调过 ``calculate`` —— 读起来像算出来的，实际没人算过。
# 处理放在交付**之后**，且只提醒不阻断（判据是正则，假阳性必然有；挡住交付会让用户
# 拿到的东西变少，理由见 ``claims`` 模块 docstring）。开关 ``AGENT_DELIVERY_VERIFY_NUMBERS``
# 默认 off，与其它"会改变模型所见"的能力同一条惯例。
# --------------------------------------------------------------------------- #
def _calculated_this_run(context: TaskContext) -> bool | None:
    """本轮算过没有：``True`` / ``False`` / ``None``（看不出来）。

    ``None`` 只在**步骤记录整个关掉**时出现（``AGENT_TOOL_STEPS=0``）：那时清单为空是
    "没记录"而不是"没调用"，据此提醒等于凭空指控，所以直接放弃这一次判断。
    """
    if not steps_enabled():
        return None
    for step in getattr(getattr(context, "steps", None), "steps", ()) or ():
        if getattr(step, "tool", "") == "calculate" and getattr(step, "status", "") != "failed":
            return True
    return False


@function_tool(
    failure_error_function=tool_error_handler("deliver"),
    needs_approval=approval.delivery_needs_approval,
)
@_isolated("deliver")
def deliver(ctx: RunContextWrapper[TaskContext], content: str, needs_review: bool = False) -> str:
    """把这一次要给用户的正文交付出去。

    正式产出（说明文、大纲、作品、以及任何你要作为最终答复的正文）都用它交付，
    把**要给用户看的正文本身**放进 ``content``。闲聊、打招呼、追问上下文不用调它，
    直接回答即可。

    Args:
        content: 要给用户看的正文本身（不要放"已完成"这类过程说明）。
        needs_review: 这次产出要不要先让人过目再发出去。题材敏感、结论影响面大、
            或者你自己拿不准质量时设为 True；普通答复保持 False。
            设为 True 时整个运行会**停在这里**等人工处理，人同意后继续，人打回时
            你会收到他写的修改意见，改完再交一次即可。
    """
    context = ctx.context
    text = (content or "").strip()
    if not isinstance(context, TaskContext):
        return "交付失败：缺少任务上下文，这次未交付。"
    # 空交付**必须抛**，不能返回一句"失败"：返回文本在步骤清单里算 ``ok``，
    # ``fallback._accomplished`` 会把它列成"做成了这一步"，而用户实际什么都没收到。
    # 这是"隐形失败"里代价最高的一种 —— 看板上这一轮是成功的。
    if not text:
        raise ToolContractError(
            "deliver 的 content 是空的：用户会收到一片空白，已拒绝交付。"
            "请把**要给用户看的正文本身**放进去再交一次（不要放「已完成」这类过程说明；"
            "如果确实没有正文要交，就不要调用本工具）。"
        )
    context.delivered["delivery"] = text
    context.delivered["delivery_reviewed"] = bool(needs_review)
    observability.counter(
        "agent_delivery_total", reviewed="true" if needs_review else "false"
    )
    # ★ 交付**已经发生**（用户能拿到这份正文了，见 runner 里"交付物优先取
    #   context.delivered"那段）。下面只是给模型一句可执行的补充，不是把这次交付作废。
    #
    # 计划没做完：同样只提醒、不阻断（用户口径 2026-12-05：提醒一次并放行）。
    # 注意顺序 —— 这里排在数字核算之前：完成度对不上比"数字没算过"更严重。
    if context.plan is not None:
        left = plan.notice_unfinished(context.plan)
        if left:
            observability.counter("agent_plan_unfinished_delivery_total")
            return left
    if claims.mode() == "nudge" and _calculated_this_run(context) is False:
        found = claims.claims_in(text)
        if found:
            claims.report_claims(found)
            observability.counter("agent_delivery_nudge_total")
            return claims.reminder(found)
    return "已交付（人工已过目）。" if needs_review else "已交付。"


# --------------------------------------------------------------------------- #
# 长期记忆：跨会话的"这个人是谁、定过什么规矩"（2026-11-02）
#
# 为什么是**工具**而不是"跑完自动提炼"：官方原语只有 ``FunctionTool``；而且用户说
# "以后都这样"时，当轮写进去才叫"记住了"，下一轮才生效的那种更像"它后来自己想到的"。
# 代价是模型可能不调 —— 用指标 ``agent_memory_writes_total`` 盯着，不靠感觉。
#
# 为什么两个工具都**不挂审批**：它们只写本项目自己的一张表，撤得回来（标失效即可），
# 也不落外部资产。审批该落在"撤不回来"的动作上。
# --------------------------------------------------------------------------- #
@function_tool(failure_error_function=tool_error_handler("remember"))
@_isolated("remember")
def remember(ctx: RunContextWrapper[TaskContext], content: str, kind: str = "project",
             supersedes: str = "") -> str:
    """记住一条关于用户的长期事实或规矩，**跨会话有效**。

    什么时候用：用户明确说"记住…/以后都…"，或者他给出了一条以后每轮都该遵守的偏好、
    一条项目级的事实（技术栈、截止日期、环境限制）、一条明确否定过的做法。
    **不要**用它记：一次性的对话内容、临时变量、密码/令牌、你自己的推测。

    写法要求：``content`` 必须是**一句自足的话** —— 离开这段对话也读得懂、
    照着它就能直接做对。要带条件、范围、例外。

    ⚠️ 超过约 200 字（``AGENT_MEMORY_DIGEST_ABOVE``）会先被**提炼**成一句再入库：
    提炼会丢掉过程描述、只留结论，路径/命令/数值/日期逐字保留。所以不必为了
    "怕丢细节"把整段原文塞进来 —— 但也别故意写长，长文过一遍提炼有丢信息风险。

    Args:
        content: 记忆正文。例如「回答先给结论，正文不超过 5 条，不要列目录」。
            路径、命令、报错原文、数值、日期**逐字照抄**，不要改写成概括。
        kind: 类别之一 —— persona（这个人是谁）/ preference（怎么答）/
            project（项目事实与结论）/ feedback（他纠正过的做法+原因）/ reference（索引）。
        supersedes: 若这条是在**修正**某条旧记忆，填旧记忆的编号或旧内容里的一段，
            旧的那条会被标成失效（不删，留痕）。不是修正就留空。
    """
    context = ctx.context
    if not isinstance(context, TaskContext):
        return "未记住：缺少任务上下文。"
    owner = (context.owner_key or "").strip()
    if not owner:
        return "未记住：当前会话没有可归属的用户（匿名或机器调用），记忆无处存放。"
    raw = (content or "").strip()
    limit = memory_digest.digest_above()
    digested = ""
    if limit and len(raw) > limit:
        # 放大之前先压：这一步是有意的额外开销（用户 2026-11-02 拍的口径）——
        # 一条长记忆会吃掉注入预算里七八条的位置，而它读起来还像在照抄对话。
        digested = memory_digest.digest(
            raw, kind, stats=getattr(context, "stats", None))
    result = memory.remember_memory(
        owner_key=owner, content=digested or raw, kind=kind,
        tenant=context.tenant, source_thread=context.thread_id,
        supersedes=supersedes,
        # 提炼成功才留原话：短记忆本来就没被压过，留一份同样的文本是纯浪费。
        # 原话**不注入**，只在用户要追溯"这条原来是哪段话"时看。
        raw_content=raw if digested else "",
    )
    if not result.get("ok"):
        reason = result.get("reason") or "unknown"
        if reason == "empty":
            return "未记住：content 是空的。"
        if reason == "disabled":
            return "未记住：长期记忆功能未开启。"
        return f"未记住：写入失败（{reason}），下一轮不会带上这条。"
    # 提炼发生了就如实告诉模型：它下次才知道"写长不是问题，但会被压"。
    if digested:
        note = f"原文 {len(raw)} 字，已提炼成 {len(digested)} 字再保存。"
    elif limit and len(raw) > limit:
        note = f"这条 {len(raw)} 字，本次未能提炼，已按原样保存。"
    else:
        note = ""
    if result.get("action") == "refreshed":
        return "这条已经记过，已更新使用记录（不会重复保存）。"
    replaced = result.get("superseded") or []
    context.memory_snapshot = ""
    tail = f"，同时作废了 {len(replaced)} 条旧记忆" if replaced else ""
    return f"已记住（编号 {result.get('id')}{tail}）。这条从下一轮起每轮都会带上。{note}"


@function_tool(failure_error_function=tool_error_handler("forget"))
@_isolated("forget")
def forget(ctx: RunContextWrapper[TaskContext], memory_id: str = "",
           content: str = "") -> str:
    """作废一条长期记忆（**标失效，不物理删**）。

    用户说"那个不用管了""以后不用这样了"时用它。作废之后那条不再进上下文，
    但库里留着 —— 以后要回答"他之前是怎么要求的"还查得到。
    不到编号时先 ``recall_memory`` 查一次，它能给出编号。

    Args:
        memory_id: 记忆编号（``remember`` 返回过，或 ``recall_memory`` 列出来的）。
        content: 记不住编号时填那段内容里的一小段，按包含匹配。
    """
    context = ctx.context
    if not isinstance(context, TaskContext):
        return "未作废：缺少任务上下文。"
    owner = (context.owner_key or "").strip()
    if not owner:
        return "未作废：当前会话没有可归属的用户。"
    if not memory_id and not content:
        return "未作废：memory_id 与 content 至少给一个。"
    n = memory.forget_memory(owner_key=owner, memory_id=memory_id, content=content)
    if not n:
        return "没找到匹配的记忆（可能编号不对，或它已经失效了）。"
    context.memory_snapshot = ""
    return f"已作废 {n} 条。"


@function_tool(failure_error_function=tool_error_handler("read_history"))
async def read_history(ctx: RunContextWrapper[TaskContext], start: int = 0, limit: int = 8,
                       char_offset: int = 0, query: str = "", result_ref: str = "") -> str:
    """回读当前会话的历史原文，用于查找摘要里省略的具体细节。

    Args:
        start: 原文条目编号，从 1 开始。0 从最近一页已摘要的原文开始。
        limit: 要读取的原始条目数，最多 10。系统条目不会展示。
        char_offset: 条目内字符起点。继续读长条目时搭配 limit=1。
        query: 按关键词查当前会话原文；返回命中处与原文编号。
        result_ref: 当前运行中已返回的数据结果编号，使用 char_offset 分页回读。
    """
    from .compaction import _item_text
    from .session import _op_timeout, session_for

    policy.check("read_history")
    if result_ref:
        result = ctx.context.data_payloads.get(result_ref)
        if result is None or char_offset < 0:
            raise ToolContractError("当前任务找不到该数据结果，或 char_offset 为负数。")
        end = char_offset + 500
        hint = f"（还有原文，继续用 char_offset={end}。）" if len(result) > end else ""
        return _data_result(ctx, "read_history", guard.wrap_context(result[char_offset:end]) + hint)
    session = session_for(ctx.context.thread_id)
    read_page = getattr(session, "read_raw_page", None)
    if read_page is None:
        raise ToolContractError("当前会话的原文暂时无法读取。")
    query = query.strip()
    if not 0 <= start <= 2_147_483_647 or char_offset < 0 or len(query) > 150:
        raise ToolContractError("start 超出历史编号范围、char_offset 为负数，或关键词超过 150 字符。")
    count = max(1, min(limit, 10))
    try:
        async with asyncio.timeout(_op_timeout()):
            if query:
                matches = await session.search_history(query, count)
                items = [item for _, item in matches]
            else:
                first, items = await read_page(start, count)
                matches = list(enumerate(items, first))
    except TimeoutError as exc:
        raise ToolContractError("回读历史超时，请缩小范围后重试。") from exc
    lines = []
    for number, item in matches:
        if (item.get("role") not in ("user", "assistant")
                and item.get("type") != "function_call_output"):
            continue
        body = _item_text(item)
        begin = max(0, body.lower().find(query.lower()) - 100) if query else char_offset
        end = begin + 500
        excerpt = body[begin:end]
        suffix = f"（续读：start={number}, limit=1, char_offset={end}）" if len(body) > end else ""
        lines.append(f"[历史 {number}] {excerpt}{suffix}")
    if not items:
        return "没有命中的历史条目。" if query else "这一页没有历史条目。"
    if query:
        return _data_result(ctx, "read_history",
                            f"当前会话命中 {len(items)} 条。\n" + guard.wrap_context("\n\n".join(lines)))
    header = f"当前会话历史条目 {first}–{first + len(items) - 1}。"
    if len(items) == count:
        header += f"下一页 start={first + len(items)}。"
    return _data_result(ctx, "read_history", header + "\n" + guard.wrap_context("\n\n".join(lines)))


@function_tool(failure_error_function=tool_error_handler("recall_memory"))
@_isolated("recall_memory")
def recall_memory(ctx: RunContextWrapper[TaskContext], query: str = "",
                  limit: int = 20) -> str:
    """按一段话去翻这个用户的长期记忆，取回相关的若干条（**按需查询**）。

    什么时候用 —— 这是"上下文里已经有一份，但可能不够"的那个补充入口：

    * 每轮开头会自动带上**一份记忆摘要**（排序后的前若干条）。它回答"这个人一贯
      怎么要求"，回答不了"上次那个路径/命令/结论具体是什么"。
    * 所以当你要找**具体细节**，而当前上下文里没有时，用它。典型信号：用户说
      "上次我们定的那个""之前你提过""按以前的方式"，或者你要引用一条只听过一次
      的约定、路径、数值、决定。
    * 不确定有没有时也可以查 —— 查一次很便宜；猜一条记忆并照着做，代价是错的。

    **不要**用它做这些：确认"有没有记住某件事"（查不到不代表没记，可能措辞不同）、
    每轮无脑调用一次（那等于把自动注入重做一遍，还多一次往返）、以及代替
    ``kb_search``（那个查的是文档语料，这个查的是关于用户的记忆）。

    Args:
        query: 要找什么。用**描述性的说法**，不要只给一个词 —— 检索是按语义比相似度，
            「上次说的部署脚本路径」比「部署」更容易命中。留空则按价值排序返回前几条。
        limit: 最多返回几条（默认 20，上限 40）。
    """
    context = ctx.context
    if not isinstance(context, TaskContext):
        return "查不到：缺少任务上下文。"
    owner = (context.owner_key or "").strip()
    if not owner:
        return "查不到：当前会话没有可归属的用户（匿名或机器调用），长期记忆不可用。"
    result = memory.recall(owner_key=owner, query=query, limit=limit)
    if not result.get("ok"):
        reason = result.get("reason") or "unknown"
        if reason == "disabled":
            return "查不到：长期记忆功能未开启。"
        # 明确区分"没查到"与"查不了"：后者如果说成"没有相关记忆"，模型会
        # 据此下结论"用户没定过这件事"，而实际上只是库没连上。
        return f"查询失败（{reason}），这不代表没有相关记忆，只是这次没查到。"
    items = result.get("items") or []
    if not items:
        return ("没查到相关记忆。这不等于用户没说过 —— 可能是措辞不同，"
                "换一种说法再查一次，或直接问用户。")
    lines = [f"查到 {len(items)} 条相关记忆（编号可给 forget 用）："]
    for item in items:
        mark = "★" if item.get("pinned") else " "
        lines.append(f"{mark}[{item.get('kind')}] ({item.get('id')}) "
                     f"{item.get('content')}")
    return "\n".join(lines)


def render_slide_deck(deck_json: str, asset_dir: Path | str, *, before_commit=None) -> str:
    """把结构化大纲渲染成 Markdown 文件（确定性步骤）。

    deck_json: ``SlideDeck`` 的 JSON 串（``model_dump_json()``）。
    asset_dir: 落盘目录。

    刻意**不做成 ``@function_tool``**：没有任何模型需要"决定要不要渲染"。
    暴露成工具只会给模型多一个可以忘掉的选项 —— 那正是"交付物缺失"这类
    偶发失败的来源。
    """
    deck = json.loads(deck_json)
    lines = [f"# {deck.get('title', '')}", ""]
    if deck.get("subtitle"):
        lines += [f"_{deck['subtitle']}_", ""]
    for index, slide in enumerate(deck.get("slides", []), start=1):
        lines.append(f"## {index}. {slide.get('title', '')}")
        lines += [f"- {item}" for item in slide.get("bullets", [])]
        if slide.get("speaker_notes"):
            lines.append(f"  > 备注：{slide['speaker_notes']}")
        lines.append("")
    path = _ensure_dir(Path(asset_dir)) / "deck.md"
    workspace.Workspace._atomic_write(path, "\n".join(lines).encode("utf-8"), before_commit=before_commit)
    observability.counter("agent_assets_total", kind="deck")
    return str(path)


#: 兼容别名：示例与文档里用的是 ``render_slide_deck`` 这个名字。
render_deck = render_slide_deck
