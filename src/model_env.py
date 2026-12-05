"""agent 侧模型的配置解析：``AGENT_LLM_*`` **逐项**回落到 ``LLM_*``。

为什么单独一层
--------------
agent 链路里有**四处**要建模型 client，它们必须用同一份配置：

    src/agents/runtime.py        主线（Runner 的 Model，由 app.main 装配）
    src/agents/compaction.py     跨轮历史压缩 / 窗口压缩的摘要调用
    src/agents/reflection.py     反思闸门（复用 compaction._model_config，自己建 client）
    src/agents/memory_digest.py  长记忆提炼

四处各写一遍 ``os.getenv`` 的结果是**优先级漂移**：改了三处漏一处，症状是"换网关
之后主链路正常，某类旁路调用还在打旧网关"—— 而旁路失败通常只落一条 warning、
不报错（压缩失败 = 这一轮不压，反思失败 = 什么都不做）。所以优先级只在这里实现
一次，其余调用点一律走 ``agent_model_config()``。

优先级（逐项，不是整组）
----------------------
    AGENT_LLM_MODEL    → LLM_MODEL    （再没有就由调用方取默认值，本模块不猜）
    AGENT_LLM_API_KEY  → LLM_API_KEY
    AGENT_LLM_API_BASE → LLM_API_BASE

为什么逐项：**换 Key 是合法且常见的操作**（同一网关续期、换额度），不该逼着把
model/base 一起重写一遍。代价是"只换了 base 没换 model"这种半覆盖 —— 它会让
网关回 400（不认识 deepseek-chat 这类模型名），而症状离配置很远，所以启动日志
会单独点名（见 ``app/main.py`` 的 ``_warn_half_overridden_agent_model``）。

为什么放 ``src/`` 根、而不是 ``src/agents/``
------------------------------------------
``app/config.py`` 也要读同一套优先级（启动闸门 / 启动回显 / 健康检查），而依赖
方向只能是 ``app/ → src/``（反向会让每个 CLI/脚本都拉起服务层，见
``src/observability.py`` 的说明）。放在 ``src/agents/`` 里会让"只想要配置"的
调用方顺带导入整个 agent 包；放 ``src/`` 根则只有一个 ``os`` 的依赖。

⚠️ 本模块**不缓存**：测试与本地脚本会在进程内改环境变量，缓存会把"改了没生效"
变成一个新的静默失效点。真正需要缓存的 client 由各调用点自己缓存。
"""

from __future__ import annotations

import os

__all__ = [
    "agent_model_config",
    "agent_model_overrides",
]


def _stripped(value: str | None) -> str:
    """strip 掉首尾空格（``.env`` 里很常见的尾随空格是事故源）；``None`` 当空串。"""
    return (value or "").strip()


def agent_model_config() -> tuple[str, str, str]:
    """(model, api_key, base_url)：agent 链路要用的那一份。

    逐项回落；**都没配的项返回空串** —— 默认值（``deepseek-chat`` /
    ``https://api.deepseek.com``）由调用方决定，因为各调用点的历史上限不同
    （摘要那个 client 在 base 为空时走 SDK 默认地址，主线走 DeepSeek）。
    本模块若擅自补默认值，会在"谁也没配"时把旁路调用悄悄指向另一个网关。

    ⚠️ 变量名必须写成 ``os.getenv("字面量")``，不能换成常量：
    ``tests/_envscan.py`` 只认**字面量**，而"代码里读了哪些环境变量"这份清单同时
    决定：测试进程要清理哪些变量（否则开发机 ``.env`` 会悄悄改掉测试结论）、
    文档里提到的键算不算真实存在。换成常量不会报错，只会让这三项从两份守卫里
    **静默消失** —— 典型的"守住的东西没被守住，而且没有任何症状"。
    """
    model = _stripped(os.getenv("AGENT_LLM_MODEL")) or _stripped(os.getenv("LLM_MODEL"))
    key = _stripped(os.getenv("AGENT_LLM_API_KEY")) or _stripped(os.getenv("LLM_API_KEY"))
    base = _stripped(os.getenv("AGENT_LLM_API_BASE")) or _stripped(os.getenv("LLM_API_BASE"))
    return model, key, base


def agent_model_overrides() -> tuple[str, ...]:
    """被**显式覆盖**的字段名（``"model"`` / ``"api_key"`` / ``"base_url"``）。

    只用于启动日志与配置回显：回答"线上这个实例到底走的是自定义模型还是主链路
    那份配置"。**不回显值** —— 其中一项是密钥。
    """
    fields = []
    if _stripped(os.getenv("AGENT_LLM_MODEL")):
        fields.append("model")
    if _stripped(os.getenv("AGENT_LLM_API_KEY")):
        fields.append("api_key")
    if _stripped(os.getenv("AGENT_LLM_API_BASE")):
        fields.append("base_url")
    return tuple(fields)