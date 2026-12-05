"""把**过长的记忆**压成一句自足的话 —— 写入前的最后一道加工。

为什么需要它
------------
``remember`` 的入参是模型自己写的 ``content``。工具说明里已经要求"必须是一句自足的
话"，但模型经常不照做：把用户原话整段抄进来、或者把三件不相关的事写成一段。
一条 800 字的记忆会吃掉注入预算（``memory_store.MAX_INJECT_CHARS`` 2000 字）的一大半，
而那段预算本该放七八条真正的偏好 —— 表现为"记了很多，但回答时该用的那条没出现"。

为什么只在**超过长度线**时才调模型
--------------------------------
每次提炼都是一次额外的出站请求，直接压在用户等待上。而短记忆（默认 200 字以内）
本身就已经是一句话，再压一遍只会丢细节、加延迟，收益为负。所以门槛刻意放在
"明显在照抄原文"的那一档，而不是"每条都过一遍"。

降级方向：**宁长勿丢**
----------------------
提炼失败（没配 Key / 网关抖动 / 返回空）⇒ **原样存**，不截断、不丢弃。
理由：用户明确要求"记住"的内容，宁可它长，也不能悄悄少半句 —— 而注入侧已经有
总长度上限兜底（``render`` 到 2000 字就停并注明"其余未列出"）。
反过来，按"提炼失败就不记"处理是错的：那等于让一次网关抖动变成"用户说过的话丢了"。

与 ``compaction._client_or_none`` 的关系：**刻意不复用那个单例**
--------------------------------------------------------------
那个 client 的失败是**粘性**的（建不起来就永久返回 ``None``）。共用会让"压缩侧建
client 失败一次"连带把提炼永久废掉，而两者的降级语义本来就不同（压缩失败 = 不压；
提炼失败 = 原样存）。**配置变量共享（都用 ``LLM_*``），client 对象不共享。**
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

from .. import observability
from ..model_env import agent_model_config
from .memory_store import MAX_CONTENT_CHARS

__all__ = ["digest_above", "digest", "hard_cap", "reset_digest_state"]

#: 超过这个字数才提炼。默认 200（约一小段）—— 正常的一句自足陈述撞不到它。
_ABOVE_DEFAULT = 200

#: 传给提炼模型的原文上限。一条两万字的记忆不该让这次调用跟着线性变长；
#: 开头那一段几乎总是最要紧的（结论/要求通常先说）。
_MAX_INPUT_CHARS = 8000

#: 提示词里要求的**目标**长度。刻意比硬上限再低一档：模型对"控制在 N 字以内"
#: 普遍会略微超出，留出这条余量之后，超出来的部分仍然落不进存储层的截断区。
_TARGET_CHARS = max(120, MAX_CONTENT_CHARS - 40)

#: 硬上限 —— 超过就**按句子边界**收一次。必须**不大于**存储层的截断线
#: （``MAX_CONTENT_CHARS``），否则会出现"提炼成功了，然后被腰斩"：
#: ``normalize_content`` 是 ``s[:300] + "…"``，一条路径 ``D:\...\python.exe``
#: 正好可能被切成两半，而它看起来仍然像一条正常记忆。
#:
#: 2026-11-03 实测：原值 400 是**自己拍的、比存储上限还大**，真模型当场交出
#: 298 字（离 300 只差 2 字）。现在从 ``MAX_CONTENT_CHARS`` 推导，两处不会再漂。
_MAX_OUTPUT_CHARS = MAX_CONTENT_CHARS

#: 句子边界。超长时优先在这些字符之后收尾，避免把一句话断成两截。
_SENTENCE_ENDS = "。；！？;!?"

_client: Any = None
_client_failed = False
_failure_logged = False

#: 模型常见的几种"多余包装"：```text 围栏、``- `` 列表符、引号、编号。
_FENCE_RE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")
_BULLET_RE = re.compile(r"^(?:[-*•]|\d+[.、])\s*")
_QUOTES = ("\"", "'", "“", "”", "‘", "’", "「", "」")

_KIND_HINT = {
    "persona": "这个人是谁（身份、职责、背景）",
    "preference": "他怎么要求回答（格式、语气、篇幅、先后顺序）",
    "project": "项目级的事实与结论（技术栈、约定、环境、截止时间）",
    "feedback": "他纠正过的做法，以及为什么",
    "reference": "一个索引：到哪去找什么东西",
}


def reset_digest_state() -> None:
    """测试用：清掉 client 单例与"失败已记过"的标记（与 reflection 同一手法）。

    生产路径不调它。``_client_failed`` 是**粘性**的，跨用例不清会让第二个用例
    拿到"上次建失败"的结论，表现为"单独跑绿、整组跑红"。
    """
    global _client, _client_failed, _failure_logged
    _client = None
    _client_failed = False
    _failure_logged = False


def digest_above() -> int:
    """超过多少字就提炼（``AGENT_MEMORY_DIGEST_ABOVE``，默认 200）。

    配 ``0`` 表示**关闭提炼**（永远原样存）；配负数按 0 处理 —— 两者等价，
    都是"这条线关掉"，不需要第二个开关。
    """
    raw = (os.getenv("AGENT_MEMORY_DIGEST_ABOVE", "") or "").strip()
    if not raw:
        return _ABOVE_DEFAULT
    try:
        return max(0, int(raw))
    except ValueError:
        return _ABOVE_DEFAULT


def hard_cap() -> int:
    """提炼结果的字符上限。**恒不大于**存储层的截断线（从它推导）。"""
    return _MAX_OUTPUT_CHARS


def _timeout() -> float:
    raw = (os.getenv("AGENT_MEMORY_DIGEST_TIMEOUT", "") or "").strip()
    try:
        return max(1.0, float(raw)) if raw else 20.0
    except ValueError:
        return 20.0


def _model_config() -> tuple[str, str, str]:
    """(model, api_key, base_url) —— agent 侧**生效**的模型配置。

    走 ``src/model_env.py`` 的同一份优先级（``AGENT_LLM_*`` 逐项覆盖 ``LLM_*``）。
    提炼与主线共用模型，是为了让"记忆的措辞"与"回答的措辞"保持一致；换网关时
    也必须一起换，否则提炼会在旧网关上静默失败（只落一条 warning，记忆只是不被
    压缩，看起来像"没触发"）。
    """
    model, key, base = agent_model_config()
    return model or "deepseek-chat", key, base


def _client_or_none() -> Any:
    global _client, _client_failed
    if _client is not None:
        return _client
    if _client_failed:
        return None
    _, key, base = _model_config()
    if not key:
        # 没配 Key ⇒ 没有提炼能力。**不是错误**：调用方按"原样存"降级。
        return None
    try:
        from openai import OpenAI

        kwargs: dict[str, Any] = {
            "api_key": key, "timeout": _timeout(), "max_retries": 1,
        }
        if base:
            kwargs["base_url"] = base
        _client = OpenAI(**kwargs)
    except Exception as e:  # noqa: BLE001  没装 openai / client 建不起来
        _client_failed = True
        logging.warning("提炼记忆用的模型客户端建不起来 ⇒ 长记忆将原样保存：%s", e)
        return None
    return _client


def _system_prompt(kind: str) -> str:
    hint = _KIND_HINT.get(kind, _KIND_HINT["project"])
    return (
        "你把一段过长的内容压成**一句**可以长期保存的记忆。\n"
        f"这条记忆要记的是：{hint}。\n"
        "硬性要求：\n"
        "1. 只输出那一句话本身。不要编号、不要解释、不要加引号、不要写\"记忆：\"之类的前缀。\n"
        "2. 必须是陈述句，脱离这段对话也读得懂：用\"用户\"或具体的项目名/文件名做主语，"
        "不要出现\"这样\"\"那个\"\"上面说的\"这类指代。\n"
        "3. 保留条件、范围、例外。路径、命令、数值、日期、报错原文**逐字保留**，"
        "不要改写成概括。\n"
        "4. 丢掉一次性的过程（\"他先试了 X，后来改成 Y\"），只留最终结论。\n"
        "5. 如果原文其实是几件互不相关的事，只留最要紧的一件，其余一律丢弃。\n"
        f"6. 长度控制在 {_TARGET_CHARS} 字以内。**宁可短**：记不住全部时，先保住"
        "路径、命令、数值这些逐字信息，再砍修饰语和过程描述。"
    )


def _clean(text: str) -> str:
    """剥掉模型爱加的那几层包装，取第一行有效内容；超长时按句子边界收。"""
    out = _FENCE_RE.sub("", str(text or "")).strip()
    if not out:
        return ""
    for line in out.splitlines():
        line = _BULLET_RE.sub("", line.strip()).strip()
        line = line.strip("".join(_QUOTES)).strip()
        if line:
            return _fit(line)
    return ""


def _fit(text: str) -> str:
    """把提炼结果收进上限之内（**按句子边界**，不是硬切）。

    为什么不直接 ``text[:n]``：硬切会把 "…\\langchain1.2\\python.exe" 或一个日期
    切成两半，而切完的那条读起来仍然像正常记忆 —— 用户与模型都不知道它坏在哪。
    优先在最后一个句末标点处结束；一句都没有（长句）才退回硬切。
    """
    if len(text) <= _MAX_OUTPUT_CHARS:
        return text
    head = text[:_MAX_OUTPUT_CHARS]
    cut = max(head.rfind(ch) for ch in _SENTENCE_ENDS)
    # 句子边界太靠前（不到三成）就不值得为它丢掉大半内容，退回硬切。
    if cut >= int(_MAX_OUTPUT_CHARS * 0.3):
        return head[:cut + 1]
    return head


def digest(content: str, kind: str = "project", *, stats: Any = None) -> str:
    """把一条长记忆压成一句自足的话（**同步**）。压不了就返回空串。

    返回空串的语义是**这次没压成**，调用方必须原样存 —— 不是"这条不要了"。

    ``stats``：传了就把这次调用的 usage 记进旁路（``budget.note_bypass``）。
    理由与压缩、反思一致：它是主链路之外多出来的一次出站请求，不记账的话
    账单里会有一段谁也解释不了的量。
    """
    body = str(content or "").strip()
    if not body:
        return ""
    client = _client_or_none()
    if client is None:
        observability.counter("agent_memory_digest_total", result="no_client")
        return ""
    model, _, _ = _model_config()
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": _system_prompt(kind)},
                {"role": "user", "content": body[:_MAX_INPUT_CHARS]},
            ],
        )
    except Exception as e:  # noqa: BLE001  上游抖动 / 网关不认 / 超时
        _note_failure(e)
        observability.counter("agent_memory_digest_total", result="error")
        return ""
    # 记账放在取值之前：这次出站调用已经花掉了，不管结果能不能用。
    if stats is not None:
        try:
            from . import budget

            budget.note_bypass(stats, "memory_digest", getattr(resp, "usage", None))
        except Exception as e:  # noqa: BLE001  记账失败不该让写入失败
            logging.debug("提炼用量记账失败（已忽略）：%s", e)
    cleaned = _clean(resp.choices[0].message.content or "")
    if not cleaned:
        logging.warning("提炼记忆返回了空内容 ⇒ 这条按原样保存")
        observability.counter("agent_memory_digest_total", result="empty")
        return ""
    observability.counter("agent_memory_digest_total", result="ok")
    return cleaned


def _note_failure(exc: BaseException) -> None:
    """只打第一条完整日志（防日志放大，与 ``compaction._note_failure`` 同一理由）。"""
    global _failure_logged
    observability.counter("agent_memory_digest_total", result="failed")
    if _failure_logged:
        logging.debug("提炼记忆仍失败：%s", exc)
        return
    _failure_logged = True
    logging.warning(
        "提炼长记忆失败 ⇒ 这条按**原样**保存（不截断、不丢弃）。"
        "后果只是记忆偏长、占注入预算。原因：%s", exc,
    )
