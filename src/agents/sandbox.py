"""MCP 子进程的最小沙箱：env 白名单、cwd 牢房、可选容器边界。

先说清楚**能保证什么、不能保证什么**，否则"接了沙箱"会变成心理安慰：

===  ==========================================================================
off  不加任何额外约束，与接入前逐字节一致（回退开关）。
strict  每次运行给一个独立的空工作目录，env 只留最小集合（SDK 已按白名单过滤
     一次，这里再收一次，并把 ``AGENT_MCP_ENV_ALLOW`` 里点名的加回去）。
     **不声称断网**：同一个用户下的子进程，没有跨平台的确定性禁网手段；
     Windows 上尤其没有。这一档保证的是"它拿不到仓库根的 cwd、拿不到环境里
     的密钥"，不是"它连不出去"。
container  用 docker 提供文件系统 / 网络 / 权限的硬边界：
     ``--network=none --read-only --cap-drop ALL --security-opt no-new-privileges``，
     只把该服务器的 scratch 目录挂成 ``/work``。没配 ``AGENT_MCP_IMAGE`` 时
     **降级到 strict 并 warning**，而不是假装已经隔离。
===  ==========================================================================

为什么默认 strict 而不是 container：默认值要"装了就能用"。一份没写镜像名的
配置在 container 档下会直接起不来，而 strict 至少能让服务器跑起来、同时堵住
"子进程站在仓库根、能 open('.env')"这个最现实的洞。要硬边界就显式配镜像。
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any

from ..envutil import env_int, env_str

__all__ = [
    "describe",
    "harden",
    "mode",
    "network",
    "scratch_dir",
]

_MODES = ("off", "strict", "container")

# 允许从父进程继承的环境变量：只留"没有它就跑不起来"的那些，且**不含**任何密钥。
_INHERIT = ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "NUMBER_OF_PROCESSORS")

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def mode() -> str:
    """沙箱档位：``off`` / ``strict``（默认） / ``container``。"""
    raw = (env_str("AGENT_MCP_SANDBOX", "strict") or "").strip().lower()
    if raw in _MODES:
        return raw
    logging.warning("AGENT_MCP_SANDBOX=%r 不认识（可选 off/strict/container），按 strict 处理", raw)
    return "strict"


def network() -> str:
    """容器档的网络策略：``off``（默认，``--network=none``）或 ``allow``。"""
    raw = (env_str("AGENT_MCP_NET", "off") or "").strip().lower()
    if raw not in ("off", "allow"):
        logging.warning("AGENT_MCP_NET=%r 不认识（可选 off/allow），按 off 处理", raw)
        return "off"
    return raw


def _env_allow() -> tuple[str, ...]:
    raw = env_str("AGENT_MCP_ENV_ALLOW", "") or ""
    return tuple(n.strip().upper() for n in raw.split(",") if n.strip())


def _scratch_root() -> Path:
    return Path(env_str("AGENT_MCP_SCRATCH", "var/mcp") or "var/mcp")


def scratch_dir(server: str) -> Path:
    """每个服务器一个 scratch 目录（也是它的 cwd）。名字做字符收敛，防目录穿越。"""
    safe = _SAFE_NAME.sub("_", server).strip("._") or "server"
    path = (_scratch_root() / safe).resolve()
    path.mkdir(parents=True, exist_ok=True)
    (path / "tmp").mkdir(exist_ok=True)
    return path


def _minimal_env(scratch: Path, declared: dict[str, str] | None = None) -> dict[str, str]:
    """最小环境变量表。

    ``declared`` 来自配置里该服务器的 ``env``：那是**运维显式写下的**，视作可信，
    原样保留（很多服务器就是靠它拿自己的 token）。从父进程继承的部分只走白名单，
    避免把仓库根这一层的密钥（``LLM_API_KEY``、``DB_URL``…）顺手递进去。
    """
    env: dict[str, str] = {}
    for name in _INHERIT:
        value = os.environ.get(name)
        if value:
            env[name] = value
    for name in _env_allow():
        value = os.environ.get(name)
        if value:
            env[name] = value
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("TMP", str(scratch / "tmp"))
    env.setdefault("TEMP", str(scratch / "tmp"))
    env.setdefault("HOME", str(scratch))
    env.setdefault("USERPROFILE", str(scratch))
    if declared:
        env.update({str(k): str(v) for k, v in declared.items()})
    return env


def _container_argv(
    command: str,
    args: list[str],
    *,
    scratch: Path,
    env: dict[str, str],
) -> list[str]:
    image = (env_str("AGENT_MCP_IMAGE", "") or "").strip()
    if not image:
        raise RuntimeError("AGENT_MCP_IMAGE 未配置，无法用容器档隔离 MCP 服务器")
    memory = env_int("AGENT_MCP_MEMORY_MB", 512, lo=64)
    procs = env_int("AGENT_MCP_MAX_PROCS", 128, lo=8)

    argv = [
        "docker",
        "run",
        "--rm",
        "-i",
        f"--network={'host' if network() == 'allow' else 'none'}",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        "10001:10001",
        "--workdir",
        "/work",
        "-v",
        f"{scratch}:/work",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=64m",
        f"--memory={memory}m",
        f"--pids-limit={procs}",
    ]
    for key, value in env.items():
        argv.extend(["-e", f"{key}={value}"])
    argv.extend([image, command, *args])
    return argv


def harden(params: dict[str, Any], server: str) -> dict[str, Any]:
    """把一条 stdio 参数表改成"带边界"的版本。

    输入是 ``MCPServerStdioParams`` 同形状的 dict（``command``/``args``/``env``/``cwd``），
    返回新 dict，不改入参。任何一档失败都只会 warning + 保持原参数，**不让服务起不来**：
    MCP 是可选能力，为它把关不该把主链路拖下水。
    """
    chosen = mode()
    if chosen == "off":
        return dict(params)

    out = dict(params)
    declared = out.get("env") if isinstance(out.get("env"), dict) else None
    try:
        scratch = scratch_dir(server)
    except OSError as e:  # 目录建不出来（只读盘等）
        logging.warning("MCP 沙箱：无法准备 %s 的 scratch 目录（%s），保持原参数启动", server, e)
        return dict(params)

    command = str(out.get("command") or "")
    args = [str(a) for a in (out.get("args") or [])]
    if not command:
        return dict(params)

    if chosen == "container" and not (env_str("AGENT_MCP_IMAGE", "") or "").strip():
        logging.warning(
            "MCP 沙箱：AGENT_MCP_SANDBOX=container 但没配 AGENT_MCP_IMAGE，"
            "%s 降级到 strict（只限制 cwd 与 env，不断网）",
            server,
        )
        chosen = "strict"

    if chosen == "container":
        env = _minimal_env(scratch, declared)
        try:
            argv = _container_argv(command, args, scratch=scratch, env=env)
        except RuntimeError as e:
            logging.warning("MCP 沙箱：%s 无法容器化（%s），降级到 strict", server, e)
            chosen = "strict"
        else:
            out["command"] = argv[0]
            out["args"] = argv[1:]
            out["cwd"] = str(scratch)
            out.pop("env", None)  # 已经用 -e 逐条传了，避免 SDK 再拼一份
            return out

    out["cwd"] = str(scratch)
    out["env"] = _minimal_env(scratch, declared)
    return out


def describe(server: str = "") -> str:
    """启动日志用的一句话说明（不含任何密钥）。"""
    chosen = mode()
    if chosen == "off":
        return "MCP 沙箱=off（不额外限制，cwd 继承进程）"
    scratch = ""
    if server:
        try:
            scratch = f"，cwd={scratch_dir(server)}"
        except OSError:
            scratch = "，cwd=<不可用>"
    if chosen == "container":
        return f"MCP 沙箱=container（net={network()}，read-only，cap-drop ALL{scratch}）"
    return f"MCP 沙箱=strict（net 不受限，env 白名单{scratch}）"