"""项目空间内的文件读写：把"能写"收敛成一个可以逐条验证的窄口。

为什么单独一层
--------------
"让 agent 改文件"最危险的地方不是它改了什么，而是**它能改到哪里**。
把 ``open(模型给的路径, "w")`` 直接暴露出去，等于把整块磁盘的写权限交给一段
可能被注入的文本。这里把写操作收敛成四条互相独立的保证，任何一条缺失都能举出
绕过路径：

1. **牢房**：目标路径 ``resolve()`` 后必须仍在 root 之内 —— 拒绝绝对路径、
   ``..``、以及"解析之后才越界"的符号链接（字符串层面看不出来，这是唯一可靠的检查方式）。
2. **先读后改**：覆盖一个已存在的文件，调用方必须带上"读到的原文"；原文与磁盘
   不一致（别人改过、或根本没读）就拒绝。防的是"模型凭记忆重写整段"。
3. **原子写**：同目录临时文件 + ``os.replace``。中断只会留下临时文件，不会留下
   半截正文 —— 半截文件最坏的地方是下一轮会被当成正文继续改。
4. **可回退**：覆盖前把旧内容存到 ``<root>/.backup/``；敏感路径（``.env``、
   ``.git``、私钥）拒绝写入，因为它们的"回退"往往意味着密钥已经泄漏过。

配额（文件数 / 单文件字节）是第五道，防的是"一次 run 写一万个文件"把磁盘刷满；
它按 ``Workspace`` 实例累计，调用方应在一个 run 内复用一个实例。
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

__all__ = [
    "DENY_NAMES",
    "DENY_PARTS",
    "DENY_SUFFIXES",
    "Workspace",
    "WorkspaceError",
]

# 按名字精确拒绝：这些文件"写坏了"等于泄漏，而不是"改错了还能退"。
DENY_NAMES = frozenset(
    {
        ".env",
        ".env.local",
        ".env.production",
        ".npmrc",
        ".netrc",
        ".pgpass",
        "id_rsa",
        "id_ed25519",
        "credentials",
        "credentials.json",
        "service-account.json",
    }
)

# 按后缀拒绝：私钥与证书。
DENY_SUFFIXES = (".pem", ".key", ".pfx", ".p12", ".jks", ".keystore")

# 按路径片段拒绝：版本库、云凭据目录、备份目录本身。
DENY_PARTS = frozenset({".git", ".ssh", ".aws", ".kube", ".backup", "node_modules"})


class WorkspaceError(RuntimeError):
    """写操作被拒绝（越界 / 未先读 / 敏感路径 / 配额）。"""


class Workspace:
    """一个 root 之内的安全读写口。

    root 由调用方给定（任务资产目录、或显式配置的项目目录），**不接受模型传参**。
    """

    def __init__(
        self,
        root: Path | str,
        *,
        max_files: int | None = None,
        max_bytes: int | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.max_files = max_files
        self.max_bytes = max_bytes
        self._files = 0
        self._bytes = 0

    # ------------------------------------------------------------------ #
    # 路径
    # ------------------------------------------------------------------ #
    def path(self, rel: str) -> Path:
        """把相对路径解析成 root 内的绝对路径；越界/敏感一律抛错。"""
        raw = (rel or "").strip()
        if not raw:
            raise WorkspaceError("路径是空的：不知道要读写哪个文件，已拒绝。")
        if "\x00" in raw:
            raise WorkspaceError("路径里含有 NUL 字节，已拒绝。")
        if Path(raw).is_absolute() or raw.startswith(("/", "\\")) or ":" in raw.split("/")[0]:
            raise WorkspaceError(f"只接受工作区内的相对路径，{raw!r} 是绝对路径或带盘符，已拒绝。")

        parts = Path(raw).parts
        if ".." in parts:
            raise WorkspaceError(f"路径 {raw!r} 含 '..'：工作区外的文件不可读写，已拒绝。")
        self._reject_sensitive(parts)

        target = (self.root / raw).resolve()
        # 唯一的边界检查：先 resolve 再比前缀。符号链接只有在解析后才知道指向哪。
        if not target.is_relative_to(self.root):
            raise WorkspaceError(
                f"{raw!r} 解析后落在工作区外（{target}），已拒绝。"
                "如果这是符号链接，请把目标文件放进工作区再操作。"
            )
        return target

    @staticmethod
    def _reject_sensitive(parts: tuple[str, ...]) -> None:
        lowered = [p.lower() for p in parts]
        for part in lowered:
            if part in DENY_PARTS:
                raise WorkspaceError(f"路径含敏感目录 {part!r}（凭据/版本库/备份），已拒绝。")
        name = lowered[-1]
        if name in DENY_NAMES:
            raise WorkspaceError(f"{name!r} 是凭据类文件，本工具不读写它，已拒绝。")
        # .env.* 一律拒绝：.env.example 属模板，但也放在同一族里，避免"只写模板"被当成豁免口。
        if name.startswith(".env."):
            raise WorkspaceError(f"{name!r} 属于环境变量文件，已拒绝。")
        if name.endswith(DENY_SUFFIXES):
            raise WorkspaceError(f"{name!r} 是密钥/证书文件，已拒绝。")

    def classify(self, rel: str) -> str:
        """返回 ``create`` / ``overwrite`` —— 供审批策略判断风险。"""
        return "overwrite" if self.path(rel).exists() else "create"

    # ------------------------------------------------------------------ #
    # 读
    # ------------------------------------------------------------------ #
    def read(self, rel: str, *, limit: int | None = None) -> str:
        if limit is not None:
            try:
                return self.read_bytes(rel, limit=limit).decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            except UnicodeDecodeError as e:
                raise WorkspaceError(f"{rel} 不是 UTF-8 文本，无法当正文读取。") from e
        target = self.path(rel)
        if not target.is_file():
            raise WorkspaceError(f"没有这个文件：{rel}（工作区 {self.root}）")
        try:
            return target.read_text(encoding="utf-8")
        except UnicodeDecodeError as e:
            raise WorkspaceError(f"{rel} 不是 UTF-8 文本（可能二进制），无法当正文读取。") from e

    def read_bytes(self, rel: str, *, limit: int | None = None) -> bytes:
        """读取原始字节（``.xlsx`` 这类二进制表格用）。

        走同一条路径检查；``limit`` 给了就先看大小再读 —— 先 stat 再决定要不要
        把整份拉进内存，比"读进来再发现太大"少一次几十 MB 的分配。
        """
        target = self.path(rel)
        if not target.is_file():
            raise WorkspaceError(f"没有这个文件：{rel}（工作区 {self.root}）")
        if limit is None:
            return target.read_bytes()
        if target.stat().st_size <= limit:
            with target.open("rb") as source:
                raw = source.read(limit + 1)
            if len(raw) <= limit:
                return raw
        raise WorkspaceError(f"{rel} 太大，超过 {limit} 字节上限；请先筛选或拆分源文件。")

    def list(self, prefix: str = "", *, limit: int = 200) -> list[tuple[str, int, float]]:
        """列出工作区内的文件 → ``[(相对路径, 字节数, 修改时间)]``。

        只列**真的能被这里打开**的东西：``.backup``、凭据类文件名、密钥后缀、
        符号链接一律不出现 —— 清单里放一个打不开的文件，模型会照着它一遍遍试。
        """
        raw = (prefix or "").strip().replace("\\", "/").strip("/")
        start = self.root
        if raw:
            self._reject_sensitive(Path(raw).parts)
            start = self.path(raw)
            if not start.exists():
                raise WorkspaceError(f"没有这个路径：{prefix}（工作区 {self.root}）")
        if start.is_file():
            st = start.stat()
            return [(raw, st.st_size, st.st_mtime)]

        found: list[tuple[str, int, float]] = []
        for dirpath, dirnames, filenames in os.walk(start):
            dirnames[:] = sorted(
                d for d in dirnames if d != ".backup" and d.lower() not in DENY_PARTS
            )
            for name in sorted(filenames):
                target = Path(dirpath) / name
                if self._listed_sensitive(name) or target.is_symlink():
                    continue
                try:
                    st = target.stat()
                    rel = target.relative_to(self.root).as_posix()
                except (OSError, ValueError):
                    continue
                found.append((rel, st.st_size, st.st_mtime))
                if len(found) >= limit:
                    return found
        return found

    @staticmethod
    def _listed_sensitive(name: str) -> bool:
        lowered = name.lower()
        return (
            lowered in DENY_NAMES
            or lowered.startswith(".env.")
            or lowered.endswith(DENY_SUFFIXES)
        )

    # ------------------------------------------------------------------ #
    # 写
    # ------------------------------------------------------------------ #
    def write(
        self,
        rel: str,
        text: str,
        *,
        require_observed: bool = False,
        observed: str | None = None,
        before_commit=None,
    ) -> Path:
        """原子写入。``require_observed=True`` 时，覆盖已有文件必须与 ``observed`` 一致。

        返回写入后的绝对路径。
        """
        target = self.path(rel)
        exists = target.is_file()
        current = target.read_text(encoding="utf-8") if exists else None

        if require_observed and exists and observed != current:
            raise WorkspaceError(
                f"{rel} 已经存在，且与「你读到的内容」不一致：先读一遍再改。"
                "（没读就整段重写，等于把别人这几轮的修改覆盖掉。）"
            )

        data = text.encode("utf-8")
        if before_commit:
            before_commit()
        self._spend(1, len(data))
        if exists:
            self._backup(target, rel)

        target.parent.mkdir(parents=True, exist_ok=True)
        self._atomic_write(target, data, before_commit=before_commit)
        return target

    def remove(self, rel: str, *, observed: str | None = None) -> None:
        """删除文件；必须先读到原文（``observed``），防"凭记忆删"。"""
        target = self.path(rel)
        if not target.is_file():
            raise WorkspaceError(f"没有这个文件可删：{rel}")
        current = target.read_text(encoding="utf-8")
        if observed != current:
            raise WorkspaceError(f"{rel} 与「你读到的内容」不一致：先读一遍确认要删的确实是它。")
        self._backup(target, rel)
        target.unlink()

    # ------------------------------------------------------------------ #
    # 内部
    # ------------------------------------------------------------------ #
    def _spend(self, files: int, size: int) -> None:
        if self.max_files is not None and self._files + files > self.max_files:
            raise WorkspaceError(
                f"本次写入已达上限（{self.max_files} 个文件）：不再落盘。"
                "如果确实需要更多文件，请合并内容或先清理不再需要的产出。"
            )
        if self.max_bytes is not None and size > self.max_bytes:
            raise WorkspaceError(
                f"单次写入 {size} 字节超过上限 {self.max_bytes} 字节：请拆分或压缩后再写。"
            )
        self._files += files
        self._bytes += size

    def _backup(self, target: Path, rel: str) -> None:
        """覆盖前留一份旧内容，供回退。"""
        try:
            backup = self.root / ".backup" / f"{rel}.{int(time.time())}.prev"
            backup.parent.mkdir(parents=True, exist_ok=True)
            if target.is_file():
                shutil.copy2(target, backup)
        except OSError:
            # 备份失败不应让写入失败（否则磁盘满时连"改对"都做不到），但必须留痕。
            import logging

            logging.warning("覆盖前备份失败（%s），本次写入照常进行", rel)

    @staticmethod
    def _atomic_write(target: Path, data: bytes, *, before_commit=None) -> None:
        tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}-{time.time_ns()}")
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            if before_commit:
                before_commit()
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
