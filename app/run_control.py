"""登记运行、转达停止信号并保存可恢复进度。

运行编号固定每次执行的边界。结束时保留终态与安全断点，停止和领取都按运行校验。
配置 PostgreSQL 时由多副本共享。开发环境可以使用进程内存。
"""

from __future__ import annotations

import logging
import threading
import time
from copy import deepcopy

from . import metrics

__all__ = ["RunControl", "build_run_control"]

#: 表名（迁移与本模块必须一致）。
TABLE = "agent_runs"


class RunControl:
    """运行登记与停止请求。``dsn`` 为空 ⇒ 内存表（单副本/测试）。"""

    def __init__(self, dsn: str = "", enabled: bool = True):
        self.dsn = (dsn or "").strip()
        self.enabled = bool(enabled)
        self._lock = threading.Lock()
        #: run_id -> {"thread_id", "tenant", "stopped", "by"}
        self._runs: dict[str, dict] = {}

    # -- 后端信息 ---------------------------------------------------------- #
    @property
    def backend(self) -> str:
        """``postgres`` / ``memory`` / ``disabled``。

        ⚠️ 与限流、会话历史同一条口径：**配了 DSN 不等于后端可用**。这里只回显
        "打算用哪个"，真正的可用性由第一次调用暴露（并在日志里说明）。
        """
        if not self.enabled:
            return "disabled"
        return "postgres" if self.dsn else "memory"

    # -- DDL（迁移用）------------------------------------------------------ #
    def schema_statements(self) -> list[str]:
        """建表语句（幂等）。迁移模块与 ``ensure_schema`` 共用这一份。"""
        return [
            f"""
            CREATE TABLE IF NOT EXISTS {TABLE} (
              run_id TEXT PRIMARY KEY,
              thread_id TEXT NOT NULL,
              tenant TEXT NOT NULL DEFAULT '',
              started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              stop_requested_at TIMESTAMPTZ,
              stop_requested_by TEXT NOT NULL DEFAULT ''
            )
            """,
            f"""ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS progress JSONB NOT NULL DEFAULT '{{"status":"running"}}'""",
            f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS finished_at TIMESTAMPTZ",
            f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT now()",
            f"CREATE INDEX IF NOT EXISTS {TABLE}_finished ON {TABLE}(finished_at)",
            f"""
            CREATE INDEX IF NOT EXISTS {TABLE}_thread_running
              ON {TABLE} (thread_id)
              WHERE stop_requested_at IS NULL
            """,
        ]

    def ensure_schema(self) -> None:
        """建表（幂等，只在配了 DSN 时有意义）。"""
        if not self.dsn:
            return
        from . import pg

        with pg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                for statement in self.schema_statements():
                    cur.execute(statement)

    def _edit(self, run_id, thread_id, operation=None, *, reserve_run="", expire=False, require_live=False):
        """Read or atomically edit one run's durable progress."""
        if not self.enabled or not run_id:
            return None
        if not self.dsn:
            with self._lock:
                row = self._runs.get(run_id)
                if not row or row["thread_id"] != thread_id:
                    return None
                if require_live and (row["stopped"] or "finished_at" in row):
                    return None
                progress = row["progress"]
                if not operation:
                    return deepcopy(progress)
                if reserve_run and any(
                    child in self._runs and "finished_at" not in self._runs[child]
                    for item in progress.get("messages", []) if (child := item.get("started_by"))
                ):
                    return None
                result = operation(progress)
                if reserve_run and result is not None:
                    self._runs[reserve_run] = {
                        "thread_id": thread_id, "tenant": row["tenant"], "stopped": False, "by": "",
                        "progress": self._reservation(result),
                    }
                return result
        from psycopg.types.json import Jsonb

        from . import pg

        with pg.connect(self.dsn) as conn, conn.cursor() as cur:
            if expire:
                cur.execute(
                    f"UPDATE {TABLE} SET finished_at=now(), progress=progress || '{{\"status\":\"interrupted\"}}'"
                    " WHERE run_id=%s AND thread_id=%s AND finished_at IS NULL"
                    " AND heartbeat_at < now() - interval '2 minutes'",
                    (run_id, thread_id),
                )
            lock = " FOR UPDATE" if operation else ""
            live = (" AND stop_requested_at IS NULL AND finished_at IS NULL"
                    " AND heartbeat_at >= now() - interval '2 minutes'" if require_live else "")
            cur.execute(
                f"SELECT progress, tenant FROM {TABLE} WHERE run_id=%s AND thread_id=%s{live}{lock}",
                (run_id, thread_id),
            )
            row = cur.fetchone()
            if row is None:
                return None
            progress = row[0]
            if operation is None:
                return progress
            if reserve_run:
                children = [item["started_by"] for item in progress.get("messages", [])
                            if item.get("started_by")]
                if children:
                    cur.execute(
                        f"SELECT 1 FROM {TABLE} WHERE run_id=ANY(%s) AND finished_at IS NULL"
                        " AND heartbeat_at >= now()-interval '2 minutes' LIMIT 1",
                        (children,),
                    )
                    if cur.fetchone():
                        return None
            result = operation(progress)
            if reserve_run and result is not None:
                cur.execute(
                    f"INSERT INTO {TABLE} (run_id, thread_id, tenant, progress)"
                    " VALUES (%s,%s,%s,%s)",
                    (reserve_run, thread_id, row[1], Jsonb(self._reservation(result))),
                )
            cur.execute(f"UPDATE {TABLE} SET progress=%s WHERE run_id=%s", (Jsonb(progress), run_id))
            return result

    @staticmethod
    def _reservation(result):
        return {"status": "starting", "checkpoint": result.get("checkpoint"),
                "writes": result.get("writes", {})}

    def progress(self, run_id, thread_id):
        return self._edit(run_id, thread_id, expire=True)

    def messages(self, run_id, thread_id):
        if not self.dsn:
            with self._lock:
                row = self._runs.get(run_id)
                if not row or row["thread_id"] != thread_id:
                    return []
                return deepcopy(row["progress"].get("messages", []))
        from . import pg

        with pg.connect(self.dsn) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT progress->'messages' FROM {TABLE} WHERE run_id=%s AND thread_id=%s",
                        (run_id, thread_id))
            row = cur.fetchone()
            return (row and row[0]) or []

    @staticmethod
    def resumable(progress):
        return bool(progress and progress.get("checkpoint")
                    and not progress.get("uncertain_writes") and not progress.get("continued_by"))

    def record_write(self, run_id, thread_id, key, entry):
        def record(progress):
            uncertain = progress.setdefault("uncertain_writes", {})
            completed = progress.setdefault("writes", {})
            if entry.get("result") is not None:
                uncertain.pop(key, None)
                completed[key] = entry
                return True
            if (progress.get("status") != "running" or key in uncertain
                    or (key not in completed and len(completed) + len(uncertain) >= 64)):
                return False
            uncertain[key] = entry
            return True

        return self._edit(run_id, thread_id, record, require_live=entry.get("result") is None)

    def heartbeat(self, run_id):
        if not self.dsn:
            return True
        from . import pg

        with pg.connect(self.dsn) as conn, conn.cursor() as cur:
            cur.execute(
                f"UPDATE {TABLE} SET heartbeat_at=now() WHERE run_id=%s AND finished_at IS NULL"
                " AND heartbeat_at >= now() - interval '2 minutes'",
                (run_id,),
            )
            return cur.rowcount == 1

    def update(self, run_id, thread_id, **fields):
        def apply(progress):
            progress.update(fields)
            return True

        return self._edit(run_id, thread_id, apply)

    def append_message(self, run_id, thread_id, entry, *, idem_key="", fingerprint=""):
        def append(progress):
            messages = progress.get("messages", [])
            if idem_key:
                existing = next((item for item in messages if item.get("_idem_key") == idem_key), None)
                if existing:
                    return existing["seq"] if existing["_fingerprint"] == fingerprint else None
            if progress.get("status") not in ("running", "awaiting_review"):
                return None
            if len(messages) >= 20:
                return None
            seq = len(messages) + 1
            progress.setdefault("messages", []).append({
                **entry, "seq": seq, "_idem_key": idem_key, "_fingerprint": fingerprint,
            })
            return seq

        return self._edit(run_id, thread_id, append)

    def seal_review(self, run_id, thread_id):
        def seal(progress):
            progress["status"] = "review_resuming"
            return deepcopy(progress.get("messages", []))

        return self._edit(run_id, thread_id, seal) or []

    def mark_applied(self, run_id, thread_id, sequence):
        def mark(progress):
            applied = progress.setdefault("applied_steering", {})
            applied[run_id] = max(sequence, applied.get(run_id, 0))

        self._edit(run_id, thread_id, mark)

    def record_feedback(self, run_id, thread_id, event):
        def record(progress):
            if progress.get("status") not in ("completed", "partial") or not progress.get("partial"):
                return None
            previous = progress.setdefault("feedback", [])
            events = ["shown"] if event == "shown" else ["shown", event]
            fresh = [action for action in events if action not in previous]
            previous.extend(fresh)
            return fresh

        return self._edit(run_id, thread_id, record)

    def complete_review(self, run_id, thread_id):
        def complete(progress):
            if progress.get("status") != "review_resuming":
                return None
            progress["status"] = "completed"
            progress.pop("checkpoint", None)
            return progress.get("review_source")

        return self._edit(run_id, thread_id, complete)

    def claim_continuation(self, run_id, thread_id, new_run_id, *, queued_seq=None, confirmed=()):
        def claim(progress):
            status = progress.get("status")
            if queued_seq is None:
                uncertain = progress.get("uncertain_writes", {})
                if (status not in ("stopped", "disconnected", "timeout", "failed", "interrupted", "partial")
                        or not progress.get("checkpoint") or progress.get("continued_by")
                        or set(confirmed) != set(uncertain)):
                    return None
                completed = progress.setdefault("writes", {})
                for key, entry in uncertain.items():
                    completed[key] = {**entry, "confirmed": True, "result": "用户已核对，确认该操作已完成。"}
                uncertain.clear()
                progress["continued_by"] = new_run_id
                return deepcopy(progress)
            if status not in ("completed", "stopped", "disconnected", "timeout", "failed", "interrupted", "partial"):
                return None
            applied = progress.get("applied_steering", {}).get(run_id, 0)
            queued = next((item for item in progress.get("messages", [])
                           if not item.get("started_by") and
                           (item["kind"] == "after_turn" or
                            (status == "completed" and item["seq"] > applied))), None)
            if queued is None or queued["seq"] != queued_seq:
                return None
            queued["started_by"] = new_run_id
            return dict(queued)

        return self._edit(run_id, thread_id, claim, reserve_run=new_run_id, expire=True)

    def purge(self, thread_id):
        if self.dsn:
            from . import pg

            with pg.connect(self.dsn) as conn, conn.cursor() as cur:
                cur.execute(f"DELETE FROM {TABLE} WHERE thread_id=%s", (thread_id,))
            return
        with self._lock:
            for run_id in list(self._runs):
                if self._runs[run_id]["thread_id"] == thread_id:
                    del self._runs[run_id]

    # -- 登记 -------------------------------------------------------------- #
    def begin(self, run_id: str, thread_id: str, tenant: str = "") -> bool:
        """登记一次运行开始。失败**只记日志不抛** —— 登记不上不该让请求失败。

        为什么降级而不是抛：登记只影响"能不能被停"，不影响"能不能跑"。为了一个
        可选能力把整个对话打死，是把内部故障升级成用户可见的失败。
        """
        if not self.enabled or not run_id:
            return False
        if not self.dsn:
            with self._lock:
                cutoff = time.monotonic() - 86400
                for old_id in list(self._runs):
                    if self._runs[old_id].get("finished_at", float("inf")) < cutoff:
                        del self._runs[old_id]
                row = self._runs.setdefault(run_id, {"thread_id": thread_id, "tenant": tenant,
                                                     "stopped": False, "by": "", "progress": {}})
                row["progress"]["status"] = "running"
            return True
        try:
            from . import pg

            with pg.connect(self.dsn) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"DELETE FROM {TABLE} WHERE finished_at < now() - interval '1 day'"
                        " OR (finished_at IS NULL AND heartbeat_at < now() - interval '1 day')"
                    )
                    cur.execute(
                        f"INSERT INTO {TABLE} (run_id, thread_id, tenant, progress) "
                        """VALUES (%s, %s, %s, '{"status":"running"}')
                        ON CONFLICT (run_id) DO UPDATE SET heartbeat_at=now(),
                          progress=agent_runs.progress || EXCLUDED.progress
                        WHERE agent_runs.progress->>'status'='starting'
                          AND agent_runs.finished_at IS NULL
                          AND agent_runs.heartbeat_at >= now() - interval '2 minutes'""",
                        (run_id, thread_id, tenant),
                    )
                    return cur.rowcount == 1
        except Exception:  # noqa: BLE001
            metrics.inc("run_control_errors_total", op="begin")
            logging.warning("运行登记失败（本次运行将无法被主动停止）：run=%s", run_id,
                            exc_info=True)
            return False

    def finish(self, run_id: str, *, retain: bool = False, status="", partial="") -> None:
        """关闭运行的停止入口，并按需保留终态供状态查询。"""
        if not self.enabled or not run_id:
            return
        if not self.dsn:
            with self._lock:
                if retain and run_id in self._runs:
                    row = self._runs[run_id]
                    row["finished_at"] = time.monotonic()
                    progress = row["progress"]
                    if status != "awaiting_review" or progress.get("status") not in ("review_resuming", "completed"):
                        progress["status"] = status
                    progress["partial"] = partial
                    if status == "completed":
                        row["progress"].pop("checkpoint", None)
                else:
                    self._runs.pop(run_id, None)
            return
        try:
            from . import pg

            with pg.connect(self.dsn) as conn:
                with conn.cursor() as cur:
                    if retain:
                        cur.execute(
                            f"UPDATE {TABLE} SET finished_at=now(), progress="
                            "(CASE WHEN %s='completed' THEN progress-'checkpoint' ELSE progress END) "
                            "|| jsonb_build_object('status', CASE WHEN %s='awaiting_review' "
                            "AND progress->>'status' IN ('review_resuming','completed') "
                            "THEN progress->>'status' ELSE %s::text END, 'partial', %s::text) "
                            "WHERE run_id=%s AND finished_at IS NULL",
                            (status, status, status, partial, run_id),
                        )
                    else:
                        cur.execute(f"DELETE FROM {TABLE} WHERE run_id=%s", (run_id,))
        except Exception:  # noqa: BLE001
            metrics.inc("run_control_errors_total", op="finish")
            logging.warning("运行登记清理失败（该行会残留到手动清理）：run=%s", run_id,
                            exc_info=True)

    # -- 停止 -------------------------------------------------------------- #
    def request_stop(self, thread_id: str, actor: str = "", *, run_id: str = "") -> str | None:
        """Mark the specified run, or the latest run for older clients."""
        tid = (thread_id or "").strip()
        if not self.enabled or not tid:
            return None
        if not self.dsn:
            with self._lock:
                if not run_id:
                    run_id = next((rid for rid in reversed(self._runs)
                                   if self._runs[rid]["thread_id"] == tid
                                   and "finished_at" not in self._runs[rid]), "")
                row = self._runs.get(run_id)
                if row is None or row["thread_id"] != tid or "finished_at" in row:
                    return None
                if not row["stopped"]:
                    row["stopped"] = True
                    row["by"] = actor
                return run_id
        try:
            from . import pg

            with pg.connect(self.dsn) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"UPDATE {TABLE} SET stop_requested_at = COALESCE(stop_requested_at, now()), "
                        "stop_requested_by = CASE WHEN stop_requested_at IS NULL "
                        "THEN %s ELSE stop_requested_by END WHERE run_id = ("
                        f"  SELECT run_id FROM {TABLE} WHERE thread_id = %s "
                        "   AND finished_at IS NULL AND (%s = '' OR run_id = %s) "
                        "   AND heartbeat_at >= now() - interval '2 minutes' "
                        "   ORDER BY started_at DESC, run_id DESC LIMIT 1"
                        ") RETURNING run_id",
                        (actor, tid, run_id, run_id),
                    )
                    row = cur.fetchone()
                    return row[0] if row else None
        except Exception:  # noqa: BLE001
            metrics.inc("run_control_errors_total", op="request_stop")
            logging.warning("停止请求写入失败：session=%s", tid, exc_info=True)
            return None

    def stop_requested(self, run_id: str) -> bool:
        """这次运行是否已被要求停止。**执行侧高频调用**（跨副本时才会走库）。"""
        if not self.enabled or not run_id:
            return False
        if not self.dsn:
            with self._lock:
                row = self._runs.get(run_id)
                return bool(row and row["stopped"])
        try:
            from . import pg

            with pg.connect(self.dsn) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT stop_requested_at IS NOT NULL FROM {TABLE} WHERE run_id = %s",
                        (run_id,),
                    )
                    row = cur.fetchone()
                    # 查不到 = 这一行已经不在了（运行刚结束）⇒ 不该再停
                    return bool(row and row[0])
        except Exception:  # noqa: BLE001  查询失败时不误停
            metrics.inc("run_control_errors_total", op="stop_requested")
            logging.debug("停止状态查询失败（按未停止处理）：run=%s", run_id, exc_info=True)
            return False

    def active_count(self) -> int:
        """当前登记在跑的运行数（健康检查/测试用，不参与业务判定）。"""
        if not self.enabled:
            return 0
        if not self.dsn:
            with self._lock:
                return sum("finished_at" not in row for row in self._runs.values())
        try:
            from . import pg

            with pg.connect(self.dsn) as conn:
                with conn.cursor() as cur:
                    cur.execute(f"SELECT count(*) FROM {TABLE} WHERE finished_at IS NULL"
                                " AND heartbeat_at >= now() - interval '2 minutes'")
                    row = cur.fetchone()
                    return int(row[0]) if row else 0
        except Exception:  # noqa: BLE001
            return 0

    # -- 测试用 ------------------------------------------------------------ #
    def reset(self) -> None:
        """清空内存表（**测试用**）。"""
        with self._lock:
            self._runs.clear()


def build_run_control() -> RunControl:
    """按配置装配（与 `build_review_queue` 同一条口径：读的是环境，不是全局单例）。"""
    from . import config

    return RunControl(dsn=config.DB_URL, enabled=True)
