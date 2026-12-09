"""工具调用的能力声明与准入检查 —— 边界只在一个点上实施。

为什么需要这张表
----------------
工具"能做什么"此前隐含在函数体里：调用方看到的是 ``read_asset`` 这个名字，
看不到它碰的是文件系统、还是租户知识库。而模型 **不是可信的调用方** ——
它的参数由「用户输入 + 检索资料 + MCP 返回」共同决定，任何一段不可信文本
都可能影响"调什么、传什么"。所以判断不能交给它，必须由服务端在调用点上做。

为什么放在 ``_isolated``
------------------------
``tools._isolated`` 是**所有**本地工具的唯一入口（MCP 工具走另一条链路，
不经过这里）。策略放在这一层有两个直接好处：

* 新增工具忘了登记 ⇒ 第一次调用就拒绝，而不是悄悄获得全部权限；
* 不存在"某个工具自己忘了检查"这种分支 —— 检查在装饰器里，不在函数体里。

口径
----
* 能力名是 ``资产.动作:范围`` 三段式（``fs.write:assets``），
  便于按前缀做审批与告警，不必枚举工具名；
* **默认拒绝**：表里没有的工具一律拒绝；
* 拒绝必须计数（``agent_tool_denied_total``）—— 没有计数就不知道边界拦没拦过，
  一个连续触发越界的租户在指标上应当是可见的。
"""

from __future__ import annotations

from .. import observability

__all__ = [
    "CAPABILITIES",
    "ToolDenied",
    "check",
    "declared",
    "register",
    "risk_of",
]

# 能力表：工具名 -> 它能碰到的资产。空元组表示"不碰任何资产"（纯函数）。
#
# 新增工具时必须在这里加一行，否则调用即被拒绝（默认拒绝）。
CAPABILITIES: dict[str, tuple[str, ...]] = {
    "get_current_time": (),
    "calculate": (),
    "list_assets": ("fs.read:assets",),
    "read_asset": ("fs.read:assets",),
    "save_text_asset": ("fs.write:assets",),
    "generate_image": ("fs.write:assets",),
    # 项目空间读写：只在 ``AGENT_WORKSPACE_DIR`` 非空时才会被装配进 tools。
    # 范围写成 ``:workspace`` 而不是复用 ``:assets``：资产目录是产出（可覆盖、
    # 可外发），项目空间是源码（覆盖要留备份、要和别人协作）—— 混在一起等于
    # 用同一条权限做两件风险不同的事。
    "read_file": ("fs.read:workspace",),
    "query_asset": ("fs.read:workspace",),
    "query_chat_data": ("history.read:current",),
    "query_tables": ("fs.read:workspace",),
    "list_data": ("fs.read:workspace",),
    "write_file": ("fs.write:workspace",),
    "kb_search": ("kb.read:tenant",),
    "remember": ("memory.write:tenant",),
    "forget": ("memory.delete:tenant",),
    "recall_memory": ("memory.read:tenant",),
    "read_history": ("history.read:current",),
    "deliver": ("output.deliver",),
    # 计划只写在本次运行的 TaskContext 里，不落盘、不外发 —— 所以是 write 而不是
    # external。为什么不给更细的读能力：只有自己写、自己读，拆开没有收益。
    "update_plan": ("plan.write:run",),
    "finish_step": ("plan.write:run",),
}

# 风险级：只用于文档、审计与将来的审批策略，不直接放行/拒绝。
#   read     只读（含检索），无副作用
#   write    写自有沙箱（可回退）
#   external 对外可见（交付、跨会话持久化）
#   spawn    起外部进程（MCP 专用，本地工具不该出现）
_RISK_BY_PREFIX = (
    ("fs.read:", "read"),
    ("history.read:", "read"),
    ("fs.write:", "write"),
    ("kb.read:", "read"),
    ("memory.read:", "read"),
    ("output.", "external"),
    ("memory.write:", "external"),
    ("memory.delete:", "external"),
    ("plan.write:", "write"),
    ("proc.", "spawn"),
)


class ToolDenied(RuntimeError):
    """工具调用被策略拒绝（能力未声明 / 未授予）。调用方按契约错误展示给模型。"""


def register(tool: str, capabilities: tuple[str, ...]) -> None:
    """登记一个工具的能力（供将来动态装配的工具使用）。

    MCP 工具不经过 ``_isolated``，因此不在本表的管辖范围内；这里保留入口是为了
    本地新增工具能走同一条登记路径，而不是各自在模块里埋一行 dict 修改。
    """
    CAPABILITIES[tool] = tuple(capabilities)


def declared(tool: str) -> bool:
    """工具是否已声明能力。守卫测试用它遍历注册表。"""
    return tool in CAPABILITIES


def risk_of(tool: str) -> str:
    """按能力前缀推断风险级；未声明返回 ``unknown``。"""
    if tool not in CAPABILITIES:
        return "unknown"
    caps = CAPABILITIES[tool]
    if not caps:
        return "read"
    for cap in caps:
        for prefix, risk in _RISK_BY_PREFIX:
            if cap.startswith(prefix):
                return risk
    return "unknown"


def check(tool: str) -> None:
    """准入检查：未声明的工具一律拒绝，并计数。

    这里**不做**按租户授予（当前所有工具对所有租户一致）；将来要分租户时，
    在 ``CAPABILITIES`` 之外加一张 grant 表，仍然只在这一处判断 ——
    不要把这个函数拆到各工具里去。
    """
    if declared(tool):
        return
    observability.counter("agent_tool_denied_total", tool=tool, reason="undeclared")
    raise ToolDenied(
        f"工具 {tool} 没有登记能力声明，已按默认拒绝处理。"
        "如果是新加的工具，请在 src/agents/policy.py 的 CAPABILITIES 里登记它碰到哪些资产；"
        "如果这不是你该调用的工具，请换一个已登记的工具。"
    )
