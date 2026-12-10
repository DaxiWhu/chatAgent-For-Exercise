"""压缩产物的存放：**"覆盖了库里前多少条 + 那一段的摘要"**，而不是去改会话表。

为什么要有这一层
----------------
2026-11-02 之前，历史压缩走的是"清空会话、再写回一条摘要 + 尾部"。那一步**真的
把库里的原始消息删了**，三个后果都无法补救：

1. 摘要丢掉的细节永久消失（摘要写得再好也只是有损压缩）；
2. 长期记忆失去素材 —— 它要从对话里提炼稳定事实，而原件已经不在了；
3. 答不出"当时到底是怎么说的"，也无法回滚。

改成"日志只追加 + 读取时投影"之后，原始消息一条都不动，压缩只**追加**一条记录，
说清"哪一段已经被这段摘要取代"。投影（``compaction.CompactingSession.get_items``）
按这条记录算出这一轮该看到什么。

为什么记录也要"只追加"
----------------------
一条记录被新的一条取代时，旧行不删，只把状态改成 ``superseded`` 并写 ``invalid_at``。
理由与原始消息同源：**以后要能回答"某一轮当时看到的是哪一版摘要"**。
删掉就永远只有最新一版，而滚动压缩的行为差异恰恰要靠历代摘要来复现。

``covered_items`` 的前提
------------------------
它是原文分页使用的条目数。新压缩同时存最后一条已覆盖消息的 ID，
投影沿用 SDK 的 (created_at, id) 顺序从这条之后读取。

⚠️ 这个前提要守住：一旦出现"按单条删除"（现在的保留策略是按会话整删，不冲突），
第 N 条之后的全部位置都会前移，``covered_items`` 立刻失真，投影就会**少显示或多显示**
一段历史。守卫见 ``tests/test_compaction_projection.py``。
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any

__all__ = [
    "SCHEMA_STATEMENTS",
    "InMemoryCompactionStore",
    "PgCompactionStore",
    "make_store",
]

BOUNDARY_SCHEMA_STATEMENTS = (
    "ALTER TABLE agent_history_compactions ADD COLUMN IF NOT EXISTS boundary_id integer",
    "CREATE INDEX IF NOT EXISTS idx_agent_messages_session_boundary"
    " ON agent_messages (session_id, created_at, id)",
)

#: 建表语句。DDL 出处在这里，`app/migrations.py` 只引用不重写（与 `RunControl` 同口径）。
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS agent_history_compactions (
        id               text PRIMARY KEY,
        thread_id        text NOT NULL,
        covered_items    integer NOT NULL,
        summary          text NOT NULL,
        summary_tokens   integer NOT NULL DEFAULT 0,
        shadowed_tokens  integer NOT NULL DEFAULT 0,
        scope            text NOT NULL DEFAULT 'history',
        status           text NOT NULL DEFAULT 'active',
        invalid_at       timestamptz,
        superseded_by    text,
        created_at       timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS agent_history_compactions_thread
        ON agent_history_compactions (thread_id, created_at DESC)
    """,
    # 同一会话同一 scope 同时只能有一条生效记录。做成**部分**索引是必须的：
    # 被取代的历史记录要一直留着，全表唯一会让第二次压缩插不进去。
    """
    CREATE UNIQUE INDEX IF NOT EXISTS agent_history_compactions_active
        ON agent_history_compactions (thread_id, scope) WHERE status = 'active'
    """,
)


class InMemoryCompactionStore:
    """无数据库时的实现（测试、以及没配 ``DB_URL`` 的降级路径）。

    语义与 PG 版一致：只追加、旧行标 superseded、按会话取最新一条 active。
    刻意**不做进程间共享** —— 它存在的意义是"能跑"，不是"多副本一致"。
    """

    def __init__(self) -> None:
        self._rows: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()

    async def latest_active(self, thread_id: str, scope: str = "history") -> dict | None:
        for row in reversed(self._rows):
            if (row["thread_id"] == thread_id and row["scope"] == scope
                    and row["status"] == "active"):
                return dict(row)
        return None

    async def invalidate(self, thread_id: str) -> None:
        async with self._lock:
            for row in self._rows:
                if row["thread_id"] == thread_id and row["status"] == "active":
                    row["status"] = "superseded"

    async def record(self, thread_id: str, *, covered_items: int, summary: str,
                     summary_tokens: int = 0, shadowed_tokens: int = 0,
                     scope: str = "history") -> str:
        new_id = uuid.uuid4().hex
        async with self._lock:
            for row in self._rows:
                if (row["thread_id"] == thread_id and row["scope"] == scope
                        and row["status"] == "active"):
                    row["status"] = "superseded"
                    row["superseded_by"] = new_id
            self._rows.append({
                "id": new_id,
                "thread_id": thread_id,
                "covered_items": int(covered_items),
                "summary": summary,
                "summary_tokens": int(summary_tokens),
                "shadowed_tokens": int(shadowed_tokens),
                "scope": scope,
                "status": "active",
                "superseded_by": None,
            })
        return new_id

    def rows(self) -> list[dict[str, Any]]:
        """全部记录（含已取代的）—— **只给测试与排查用**，不要拿来投影。"""
        return [dict(r) for r in self._rows]

    def reset(self) -> None:
        self._rows.clear()


class PgCompactionStore:
    """PG 实现。复用会话后端那一个 **async engine**，不另建连接池。

    为什么复用：投影在 ``get_items`` 的路径上，每次读历史都要查一条记录。另建一个
    连接池意味着同一份数据两条连接路径、两套超时、两套故障表现 —— 排查时最费时间的
    就是"两个池里一个坏了"。
    """

    def __init__(self, engine: Any) -> None:
        self._engine = engine
        self._boundary: tuple[tuple, tuple] | None = None
        self._covered_memory: tuple[tuple, list[dict]] | None = None

    async def _revision(self, conn: Any, thread_id: str, *, lock: bool = False) -> tuple:
        from sqlalchemy import text

        sql = (
            "SELECT sess.xmin::text, (SELECT id FROM agent_messages WHERE session_id = :tid"
            " ORDER BY created_at DESC, id DESC LIMIT 1) FROM agent_sessions AS sess"
            " WHERE sess.session_id = :tid"
        )
        row = (await conn.execute(text(sql + (" FOR UPDATE OF sess" if lock else "")),
                                  {"tid": thread_id})).first()
        return tuple(row) if row is not None else ()

    async def history_revision(self, thread_id: str) -> tuple:
        """Detect writes during summarization without fetching the log again."""
        async with self._engine.connect() as conn:
            return await self._revision(conn, thread_id)

    async def read_range(self, thread_id: str, start: int, limit: int | None) -> list[dict]:
        """按 SDK 的消息顺序在数据库分页。"""
        from sqlalchemy import text

        async with self._engine.connect() as conn:
            rows = await conn.execute(text(
                "SELECT message_data FROM agent_messages WHERE session_id = :tid"
                " ORDER BY created_at, id LIMIT :limit OFFSET :start"
            ), {"tid": thread_id, "limit": limit, "start": start})
            return [json.loads(raw) for raw in rows.scalars()]

    async def latest_memory_snapshot(self, thread_id: str, marker: str) -> str:
        from sqlalchemy import text

        async with self._engine.connect() as conn:
            return await conn.scalar(text(
                "SELECT message_data::jsonb->>'content' FROM agent_messages"
                " WHERE session_id = :tid AND message_data::jsonb->>'role' = 'system'"
                " AND starts_with(message_data::jsonb->>'content', :marker)"
                " ORDER BY created_at DESC, id DESC LIMIT 1"
            ), {"tid": thread_id, "marker": marker}) or ""

    async def read_context(self, thread_id: str, budget: int, marker: str) -> list[dict]:
        """Stream a recent suffix, then fetch the anchors outside it by role."""
        async with self._engine.connect() as conn:
            return await self._context_rows(conn, thread_id, budget, marker)

    async def _context_rows(self, conn: Any, thread_id: str, budget: int,
                            marker: str, boundary: tuple | None = None) -> list[dict]:
        from sqlalchemy import text

        from .history_budget import _item_tokens

        selected = {}
        total = 0
        base = "SELECT id, created_at, message_data FROM agent_messages WHERE session_id = :tid"
        params = {"tid": thread_id, "marker": marker}
        if boundary is not None:
            base += " AND (created_at, id) > (:ts, :msg_id)"
            params.update(ts=boundary[0], msg_id=boundary[1])
        async with conn.stream(text(base + " ORDER BY created_at DESC, id DESC"), params) as stream:
            async for page in stream.partitions(32):
                items = [(row[0], row[1], json.loads(row[2])) for row in page]
                costs = await asyncio.to_thread(
                    lambda batch: [_item_tokens(item) for _, _, item in batch], items,
                )
                for (key, created, item), cost in zip(items, costs):
                    selected[key] = (created, item)
                    total += cost
                    if total >= budget:
                        break
                if total >= budget:
                    break
        if total >= budget:
            clauses = [
                base + " ORDER BY created_at, id LIMIT 1",
                base + " AND message_data::jsonb->>'role' = 'user' ORDER BY created_at, id LIMIT 1",
                base + " AND message_data::jsonb->>'role' = 'user' ORDER BY created_at DESC, id DESC LIMIT 1",
            ]
            if marker:
                clauses.append(base + " AND message_data::jsonb->>'role' = 'system'"
                               " AND starts_with(message_data::jsonb->>'content', :marker)"
                               " ORDER BY created_at DESC, id DESC LIMIT 1")
            anchors = await conn.execute(text(" UNION ".join(f"({sql})" for sql in clauses)), params)
            for key, created, raw in anchors:
                selected[key] = (created, json.loads(raw))
        return [item for _, (_, item) in sorted(selected.items(), key=lambda pair: (pair[1][0], pair[0]))]

    async def search_history(self, thread_id: str, query: str, limit: int):
        from sqlalchemy import text

        async with self._engine.connect() as conn:
            rows = await conn.execute(text(
                "WITH matches AS (SELECT id, created_at, message_data FROM agent_messages"
                " WHERE session_id = :tid"
                " AND (message_data::jsonb->>'role' IN ('user', 'assistant')"
                " OR message_data::jsonb->>'type' = 'function_call_output')"
                " AND strpos(lower(coalesce(message_data::jsonb->>'content',"
                " message_data::jsonb->>'output', '')), :query) > 0"
                " ORDER BY created_at DESC, id DESC LIMIT :limit)"
                " SELECT (SELECT count(*) FROM agent_messages AS earlier"
                " WHERE earlier.session_id = :tid AND (earlier.created_at, earlier.id)"
                " <= (matches.created_at, matches.id)), message_data"
                " FROM matches ORDER BY created_at DESC, id DESC"
            ), {"tid": thread_id, "query": query.lower(), "limit": limit})
            return [(int(number), json.loads(raw)) for number, raw in rows]

    async def save_chat_data(self, thread_id, tenant, owner, reference, body):
        from sqlalchemy import text

        async with self._engine.begin() as conn:
            await conn.execute(text(
                "INSERT INTO agent_sessions (session_id) VALUES (:tid) ON CONFLICT DO NOTHING"
            ), {"tid": thread_id})
            await conn.execute(text(
                "INSERT INTO agent_chat_data (thread_id, tenant, owner_key, id, body)"
                " VALUES (:tid, :tenant, :owner, :id, :body) ON CONFLICT DO NOTHING"
            ), {"tid": thread_id, "tenant": tenant, "owner": owner, "id": reference, "body": body})

    async def load_chat_data(self, thread_id, tenant, owner, reference):
        from sqlalchemy import text

        async with self._engine.connect() as conn:
            return (await conn.execute(text(
                "SELECT body FROM agent_chat_data"
                " WHERE thread_id = :tid AND tenant = :tenant AND owner_key = :owner AND id = :id"
            ), {"tid": thread_id, "tenant": tenant, "owner": owner, "id": reference})).scalar()

    async def save_table_scope(self, thread_id, tenant, owner, previous, body):
        return await self.save_task_scope(thread_id, tenant, owner, "active-table-scope", previous, body)

    async def save_task_scope(self, thread_id, tenant, owner, reference, previous, body):
        from sqlalchemy import text

        async with self._engine.begin() as conn:
            await conn.execute(text(
                "INSERT INTO agent_sessions (session_id) VALUES (:tid) ON CONFLICT DO NOTHING"
            ), {"tid": thread_id})
            result = await conn.execute(text(
                "INSERT INTO agent_chat_data (thread_id, tenant, owner_key, id, body) "
                "VALUES (:tid, :tenant, :owner, :reference, :body) "
                "ON CONFLICT (thread_id, tenant, owner_key, id) DO UPDATE SET body = EXCLUDED.body "
                "WHERE agent_chat_data.body = :previous"
            ), {"tid": thread_id, "tenant": tenant, "owner": owner, "reference": reference,
                "previous": previous, "body": body})
            return result.rowcount == 1

    async def read_tail(self, thread_id: str, record: dict, *, memory_marker: str = "",
                        budget: int | None = None):
        """只读取未覆盖条目；用 SDK 的 (created_at, id) 顺序确定边界。"""
        from sqlalchemy import text

        covered = int(record["covered_items"])
        key = (thread_id, record["id"], covered)
        async with self._engine.connect() as conn:
            if self._boundary is None or self._boundary[0] != key:
                base = "SELECT created_at, id FROM agent_messages WHERE session_id = :tid"
                boundary_id = record.get("boundary_id")
                if boundary_id is None:  # 旧压缩记录仍可按原条目数定位
                    sql = base + " ORDER BY created_at, id LIMIT 1 OFFSET :offset"
                else:
                    sql = base + " AND id = :id"
                row = (await conn.execute(text(sql), {
                    "tid": thread_id, "offset": covered - 1, "id": boundary_id,
                })).first()
                if row is None:
                    return None
                self._boundary = (key, (row[0], row[1]))
            boundary = self._boundary[1]
            params = {"tid": thread_id, "ts": boundary[0], "id": boundary[1]}
            exists = (await conn.execute(text(
                "SELECT id FROM agent_messages WHERE session_id = :tid AND id = :id AND created_at = :ts"
            ), params)).scalar()
            if exists is None:
                return None
            if budget is None:
                rows = await conn.execute(text(
                    "SELECT message_data FROM agent_messages WHERE session_id = :tid"
                    " AND (created_at, id) > (:ts, :id) ORDER BY created_at, id"
                ), params)
                tail = [json.loads(raw) for raw in rows.scalars()]
            else:
                tail = await self._context_rows(conn, thread_id, budget, memory_marker, boundary)
            memories = []
            if memory_marker and not any(
                item.get("role") == "system" and isinstance(item.get("content"), str)
                and item["content"].startswith(memory_marker)
                for item in tail
            ):
                if self._covered_memory is not None and self._covered_memory[0] == key:
                    return tail, self._covered_memory[1]
                patterns = []
                for ensure_ascii in (True, False):
                    marker = json.dumps(memory_marker, ensure_ascii=ensure_ascii)[1:-1]
                    marker = marker.replace("!", "!!").replace("%", "!%").replace("_", "!_")
                    patterns.append(f'%"content":"{marker}%')
                latest = (await conn.execute(text(
                    "SELECT message_data FROM agent_messages WHERE session_id = :tid"
                    " AND (created_at, id) <= (:ts, :id)"
                    " AND message_data::jsonb->>'role' = 'system'"
                    " AND (replace(message_data, '\"content\": ', '\"content\":') LIKE :ascii ESCAPE '!'"
                    " OR replace(message_data, '\"content\": ', '\"content\":') LIKE :raw ESCAPE '!')"
                    " ORDER BY created_at DESC, id DESC LIMIT 1"
                ), {**params, "ascii": patterns[0], "raw": patterns[1]})).scalar()
                if latest is not None:
                    memories.append(json.loads(latest))
                self._covered_memory = (key, memories)
            return tail, memories

    async def invalidate(self, thread_id: str) -> None:
        from sqlalchemy import text

        async with self._engine.begin() as conn:
            await conn.execute(text(
                "UPDATE agent_history_compactions SET status = 'superseded', invalid_at = now()"
                " WHERE thread_id = :tid AND status = 'active'"
            ), {"tid": thread_id})

    async def latest_active(self, thread_id: str, scope: str = "history") -> dict | None:
        from sqlalchemy import text

        async with self._engine.connect() as conn:
            row = (await conn.execute(text(
                "SELECT id, covered_items, summary, summary_tokens, shadowed_tokens,"
                "       scope, status, boundary_id"
                "  FROM agent_history_compactions"
                " WHERE thread_id = :t AND scope = :s AND status = 'active'"
                " ORDER BY created_at DESC LIMIT 1"
            ), {"t": thread_id, "s": scope})).first()
        if row is None:
            return None
        return {
            "id": row[0], "covered_items": int(row[1]), "summary": row[2] or "",
            "summary_tokens": int(row[3] or 0), "shadowed_tokens": int(row[4] or 0),
            "scope": row[5], "status": row[6], "boundary_id": row[7],
        }

    async def record(self, thread_id: str, *, covered_items: int, summary: str,
                     summary_tokens: int = 0, shadowed_tokens: int = 0,
                     scope: str = "history", expected_revision: tuple | None = None) -> str | None:
        from sqlalchemy import text

        new_id = uuid.uuid4().hex
        # 两条语句**必须同一事务**：先失效旧的、再插新的。分开提交的中间态是
        # "一条 active 都没有" —— 投影这时会退回全量历史，表现成"压缩忽然不生效了"，
        # 而唯一索引也会在那几百毫秒里允许插入第二条 active。
        async with self._engine.begin() as conn:
            if expected_revision is not None and (
                await self._revision(conn, thread_id, lock=True) != expected_revision
            ):
                return None
            previous = (await conn.execute(text(
                "UPDATE agent_history_compactions"
                "   SET status = 'superseded', invalid_at = now(), superseded_by = :new"
                " WHERE thread_id = :t AND scope = :s AND status = 'active'"
                " RETURNING boundary_id, covered_items"
            ), {"new": new_id, "t": thread_id, "s": scope})).first()
            boundary_offset = max(0, covered_items - 1)
            if previous is not None and previous[0] is not None and covered_items > previous[1]:
                boundary_source = (
                    "SELECT id FROM agent_messages WHERE session_id = :t AND (created_at, id) >"
                    " (SELECT created_at, id FROM agent_messages WHERE session_id = :t AND id = :prev)"
                )
                boundary_offset -= previous[1]
            else:
                boundary_source = "SELECT id FROM agent_messages WHERE session_id = :t"
            await conn.execute(text(
                "INSERT INTO agent_history_compactions"
                " (id, thread_id, covered_items, summary, summary_tokens,"
                "  shadowed_tokens, scope, status, boundary_id)"
                " VALUES (:id, :t, :n, :s, :st, :sh, :sc, 'active',"
                f" ({boundary_source} ORDER BY created_at, id LIMIT 1 OFFSET :offset))"
            ), {
                "id": new_id, "t": thread_id, "n": int(covered_items),
                "offset": boundary_offset, "prev": previous[0] if previous else None,
                "s": summary, "st": int(summary_tokens),
                "sh": int(shadowed_tokens), "sc": scope,
            })
        return new_id


def make_store(engine: Any = None) -> Any:
    """按有没有 engine 选实现。没有引擎 = 没有库 = 内存版（与今天的降级同一条路）。"""
    if engine is None:
        return InMemoryCompactionStore()
    try:
        return PgCompactionStore(engine)
    except Exception as e:  # noqa: BLE001
        logging.warning("压缩记录用不了 PG（%s）⇒ 退回进程内存储", e)
        return InMemoryCompactionStore()
