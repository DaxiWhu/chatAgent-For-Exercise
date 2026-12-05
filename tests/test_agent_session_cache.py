"""会话缓存、DSN 归一与"没有后端"降级路径的钉住用例。

这些用例只碰 ``src/agents/session.py`` 的纯逻辑：缓存命中/淘汰、失败冷却、DSN 转换、
以及无 ``DB_URL`` 时的确定性降级。**不建真引擎、不连库**：``DB_URL`` 由 monkeypatch
临时注入，``_build`` 用替身顶掉，所以整组用例不依赖任何外部服务。

为什么值得单独钉住：这条链路上所有分支的失败形态都是"返回 None / 空列表" ——
静默、无异常、没有日志差别。缓存少了 ``move_to_end``、冷却忘了设、DSN 少了
``+psycopg``，症状都只在生产上表现为"历史偶尔没了""重连风暴"或"驱动选错"，
而测试如果只测 happy path，一个都抓不到。
"""

from __future__ import annotations

import asyncio
import time

import pytest

import src.agents.session as S
from tests._agents_testkit import FakeSession


class _SlowSession(FakeSession):
    """``get_items`` 永不返回的会话：用来钉 ``load_items`` 的超时分支。"""

    async def get_items(self, limit=None):
        await asyncio.sleep(5)
        return []


class _SlowClearSession(FakeSession):
    """``clear_session`` 永不返回的会话：``load_items`` 超时不会触发这条分支，
    必须单独准备一个，否则测的其实是"快速清空成功"。"""

    async def clear_session(self):
        await asyncio.sleep(5)


class _BrokenSession(FakeSession):
    """``get_items`` 直接抛错的会话：用来钉异常分支（与超时分支必须分开）。"""

    def __init__(self, exc: Exception) -> None:
        super().__init__("s")
        self.exc = exc

    async def get_items(self, limit=None):
        raise self.exc

    async def clear_session(self):
        raise self.exc


class _FakeEngine:
    """只实现 ``connect()`` 的异步上下文管理器。

    ``ping_session_backend`` 只做 ``async with engine.connect()`` + ``execute(text("SELECT 1"))``，
    真引擎会把整条测试拖进 CREATE ENGINE 的初始化里，所以这里只保留被用到的那两个方法。
    """

    def __init__(self, exc: Exception | None = None) -> None:
        self.exc = exc
        self.disposed = False
        self.connects = 0

    def connect(self):
        engine = self

        class _CM:
            async def __aenter__(self):
                engine.connects += 1
                if engine.exc is not None:
                    raise engine.exc
                return _FakeConn()

            async def __aexit__(self, *exc_info):
                return False

        return _CM()

    async def dispose(self):
        self.disposed = True


class _FakeConn:
    async def execute(self, statement):
        return None


class _DeadEngine:
    """``dispose`` 都失败的引擎：钉 ``_dispose_quietly`` 的吞异常分支。"""

    async def dispose(self):
        raise RuntimeError("引擎已经坏了")


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    """每条用例前后都把模块级缓存/冷却清干净，避免顺序耦合。"""
    monkeypatch.delenv("DB_URL", raising=False)
    S.reset_sessions()
    yield
    S.reset_sessions()


def test_to_async_dsn_normalizes_postgres_schemes():
    """钉住 DSN 归一：``postgres(ql)://`` 必须变成 ``+psycopg``。

    错的话：SQLAlchemy 会去挑默认的同步驱动 psycopg2 —— 在只装了 psycopg3 的镜像里
    构造引擎当场失败，而报错点在 ``create_async_engine``，离"DSN 少了个后缀"很远。
    """
    assert S.to_async_dsn("postgresql://u:p@h:5432/db") == "postgresql+psycopg://u:p@h:5432/db"
    assert S.to_async_dsn("postgres://u@h/db") == "postgres+psycopg://u@h/db"
    assert S.to_async_dsn("  postgresql://u@h/db  ") == "postgresql+psycopg://u@h/db"


def test_to_async_dsn_leaves_other_forms_alone():
    """钉住不越权改写：已有 ``+驱动`` 的、没有 scheme 的、空串都必须原样返回。

    错的话：给 ``sqlite+aiosqlite://`` 再加一层 ``+psycopg`` 会拼出一个不存在的
    dialect；而把本地文件路径当 URL 改写成 ``path+psycopg://x`` 同样必然失败。
    """
    assert S.to_async_dsn("") == ""
    assert S.to_async_dsn("   ") == ""
    assert S.to_async_dsn("sqlite+aiosqlite:///tmp/x.db") == "sqlite+aiosqlite:///tmp/x.db"
    assert S.to_async_dsn("/var/lib/chat.db") == "/var/lib/chat.db"


def test_db_url_intent_and_session_dsn(monkeypatch):
    """钉住"有没有后端"的唯一判据是 ``DB_URL``（去空白后非空）。

    错的话：``DB_URL="   "`` 被当成已配置 ⇒ 真的去建引擎并在启动时炸；
    或反过来，配置了却被判成空 ⇒ 所有会话静默退化成"没有历史"。
    """
    monkeypatch.setenv("DB_URL", "  postgres://u@h/db  ")
    assert S._db_url() == "postgres://u@h/db"
    assert S.session_backend_intent() == "postgres"
    assert S.session_dsn() == "postgres+psycopg://u@h/db"

    monkeypatch.setenv("DB_URL", "   ")
    assert S._db_url() == ""
    assert S.session_backend_intent() == "none"
    assert S.session_dsn() == ""


def test_session_for_returns_none_without_backend(monkeypatch):
    """钉住无 ``DB_URL`` 时连 ``_build`` 都不该被调用。

    错的话：没有后端也会走到 ``create_async_engine("")`` —— 构造期抛错被
    ``except`` 吞掉后返回 None，表面看一样，实际上每条请求都在白建一次引擎。
    """
    monkeypatch.setattr(
        S, "_build", lambda sid: pytest.fail("没有 DB_URL 时不应该构造会话")
    )
    assert S.session_for("s-1") is None
    assert S.session_for("   ") is None


def test_cache_hit_moves_entry_to_end(monkeypatch):
    """钉住缓存命中要 ``move_to_end``，且同一 sid 只构造一次。

    错的话：LRU 退化成 FIFO —— 一直活跃的会话反而先被淘汰，症状是"聊得好好的
    历史突然没了"，而且只在缓存写满后才出现。
    """
    monkeypatch.setenv("DB_URL", "postgresql://u@h/db")
    built: list[str] = []

    def fake_build(sid: str):
        built.append(sid)
        return {"sid": sid}

    monkeypatch.setattr(S, "_build", fake_build)

    first = S.session_for("a")
    S.session_for("b")
    again = S.session_for("a")

    assert again is first
    assert built == ["a", "b"]
    assert list(S._sessions) == ["b", "a"]


def test_cache_evicts_oldest_beyond_limit(monkeypatch):
    """钉住超出 ``_CACHE_MAX`` 时从最旧的一端淘汰。

    错的话：``popitem(last=True)`` 会把刚建的会话立刻扔掉（等于没有缓存），
    或不淘汰 ⇒ 进程内存随会话数无界增长。
    """
    monkeypatch.setenv("DB_URL", "postgresql://u@h/db")
    monkeypatch.setattr(S, "_CACHE_MAX", 2)
    monkeypatch.setattr(S, "_build", lambda sid: {"sid": sid})

    S.session_for("a")
    S.session_for("b")
    S.session_for("c")

    assert list(S._sessions) == ["b", "c"]


def test_build_failure_returns_none_and_opens_cooldown(monkeypatch):
    """钉住构造失败 ⇒ None + ``_backend_ok=False`` + 冷却期。

    错的话：一次连接失败后每条请求都重试建连（重连风暴），或者把
    ``_backend_ok`` 留在 None（健康检查显示"未知"而不是"不可用"）。
    """
    monkeypatch.setenv("DB_URL", "postgresql://u@h/db")
    monkeypatch.setattr(S, "_error_cooldown", lambda: 30.0)

    def boom(sid: str):
        raise ConnectionError("拒绝连接")

    monkeypatch.setattr(S, "_build", boom)

    assert S.session_for("s-1") is None
    assert S._backend_ok is False
    assert S._failure_logged is True
    assert S._retry_after > time.monotonic()
    assert list(S._sessions) == []


def test_cooldown_short_circuits_build(monkeypatch):
    """钉住冷却期内直接返回 None，不再尝试构造。

    错的话：冷却只影响"状态展示"而不拦调用，等于没写 —— 每次请求仍然打一次
    不可用的库，把请求延迟拖到连接超时。
    """
    monkeypatch.setenv("DB_URL", "postgresql://u@h/db")
    S._retry_after = time.monotonic() + 60
    monkeypatch.setattr(
        S, "_build", lambda sid: pytest.fail("冷却期内不应该构造会话")
    )

    assert S.session_for("s-1") is None

    S._retry_after = time.monotonic() - 1
    monkeypatch.setattr(S, "_build", lambda sid: {"sid": sid})
    assert S.session_for("s-1") == {"sid": "s-1"}


def test_non_connectivity_failure_does_not_set_cooldown(monkeypatch):
    """钉住"配置错误"不算连接故障：不能进冷却。

    错的话：一个坏 DSN 会进入 15 秒冷却，修好配置之后还要等冷却结束才恢复，
    排障的人会以为"改了没用"。
    """
    monkeypatch.setenv("DB_URL", "postgresql://u@h/db")
    monkeypatch.setattr(
        S, "_build", lambda sid: (_ for _ in ()).throw(ValueError("坏 DSN"))
    )

    assert S.session_for("s") is None
    assert S._backend_ok is False
    assert S._retry_after == 0.0


def test_note_failure_without_cooldown_keeps_retry_after(monkeypatch):
    """钉住 ``AGENT_SESSION_RETRY_COOLDOWN=0`` 的语义：标记不可用，但不设冷却。

    错的话：0 被当成"默认值"（15 秒）或被 ``if cooldown:`` 判成"没配" ⇒
    想关掉冷却的部署反而被静默加上冷却。
    """
    monkeypatch.setattr(S, "_error_cooldown", lambda: 0.0)

    S._note_failure(ConnectionError("连不上"))
    assert S._backend_ok is False
    assert S._retry_after == 0.0

    # 第二次只写 debug 日志（``_failure_logged`` 已置位），不能抛也不能重置状态。
    S._note_failure(ConnectionError("还是连不上"))


def test_load_items_degrades_to_empty_without_backend():
    """钉住无后端 / 空 sid 时 ``load_items`` 返回 ``[]`` 而不是抛错。

    错的话：请求路径上第一条历史读取就 500 —— 而这个降级是"没有 DB_URL 也能跑
    单机版"的全部依据。
    """
    assert asyncio.run(S.load_items("s-1")) == []
    assert asyncio.run(S.load_items("   ")) == []


def test_load_items_reads_cached_session(monkeypatch):
    """钉住缓存命中时真的把 inner 的历史按原样返回。

    错的话：``wait_for`` 包错对象（例如把协程函数当协程）会 TypeError；
    或返回值被包成 tuple，调用方 ``list(items or [])`` 就会得到奇怪的东西。
    """
    monkeypatch.setenv("DB_URL", "postgresql://u@h/db")
    session = FakeSession("s")
    session.items = [{"role": "user", "content": "你好"}]
    S._sessions["s"] = session

    assert asyncio.run(S.load_items("s")) == [{"role": "user", "content": "你好"}]


def test_load_items_timeout_returns_empty_and_drops_engine(monkeypatch):
    """钉住读历史超时 ⇒ 空列表 + 丢弃引擎（不把坏引擎留在缓存里）。

    错的话：超时后继续复用那个引擎，后续每条请求都要等满一次超时；
    而超时本身被当成普通异常吞掉、不丢引擎，是最常见的"越跑越慢"。
    """
    monkeypatch.setenv("DB_URL", "postgresql://u@h/db")
    monkeypatch.setattr(S, "_op_timeout", lambda: 0.01)
    S._sessions["s"] = _SlowSession("s")

    assert asyncio.run(S.load_items("s")) == []
    assert S._engine is None
    assert S._sessions == {}


def test_load_items_exception_returns_empty(monkeypatch):
    """钉住读历史抛异常 ⇒ 空列表（会话不可用不能打断这一轮对话）。

    错的话：异常直接冒到服务层，用户看到 500，而实际上"没有历史"是可接受的降级。
    """
    monkeypatch.setenv("DB_URL", "postgresql://u@h/db")
    S._sessions["s"] = _BrokenSession(RuntimeError("查询炸了"))

    assert asyncio.run(S.load_items("s")) == []


def test_clear_session_success_and_degrades(monkeypatch):
    """钉住 ``clear_session`` 的三条提前返回与成功路径。

    错的话：空 sid 也去连库（白等一次超时）；成功后忘了从缓存里摘掉，下一次
    ``session_for`` 仍返回那个"已清空但还在缓存里"的对象 —— 表现为清空后历史
    又回来了。
    """
    assert asyncio.run(S.clear_session("")) is False
    assert asyncio.run(S.clear_session("s")) is False  # 没有 DB_URL

    monkeypatch.setenv("DB_URL", "postgresql://u@h/db")
    session = FakeSession("s")
    session.items = [{"role": "user", "content": "旧历史"}]
    S._sessions["s"] = session

    assert asyncio.run(S.clear_session("s")) is True
    assert session.items == []
    assert "s" not in S._sessions


def test_clear_session_timeout_and_exception_return_false(monkeypatch):
    """钉住清空失败一律返回 False（True 只能代表"真的清掉了"）。

    错的话：服务层把 False/True 当成"要不要提示用户"的依据 —— 返回 True 而实际
    没清，用户会以为删干净了（隐私问题），这是这组里最不能错的一条。
    """
    monkeypatch.setenv("DB_URL", "postgresql://u@h/db")
    monkeypatch.setattr(S, "_op_timeout", lambda: 0.01)
    S._sessions["slow"] = _SlowClearSession("slow")
    assert asyncio.run(S.clear_session("slow")) is False

    S._sessions["bad"] = _BrokenSession(RuntimeError("清空炸了"))
    assert asyncio.run(S.clear_session("bad")) is False


def test_clear_failure_drops_the_cached_session(monkeypatch):
    """清空失败也要把缓存里的会话对象丢掉（失败不能"再活一轮"）。

    错的话：这次清空已经承诺删除上下文，失败后对象仍留在缓存里被下一轮复用 ——
    用户重开对话会发现旧上下文还在，而接口明明报了"没清掉"。丢掉引用只是下次
    重建一个对象，代价远小于把已承诺删除的上下文喂回去。
    """
    monkeypatch.setenv("DB_URL", "postgresql://u@h/db")
    S._sessions["bad"] = _BrokenSession(RuntimeError("清空炸了"))

    assert asyncio.run(S.clear_session("bad")) is False
    assert "bad" not in S._sessions
    assert S.session_backend_ok() is False


def test_sql_error_marks_backend_unavailable_without_cooldown(monkeypatch):
    """普通 SQL 错也要翻掉可用性标志，但**不上冷却**。

    两个方向都钉住：只翻"连不上"时，坏语句下 `/health/ready` 是假绿灯（每轮都
    在丢上文却报"历史就绪"）；把坏语句也冷却，则一条错 SQL 让所有人的跨轮历史
    静默停 15 秒 —— 局部问题被放大成全局故障。
    """
    monkeypatch.setenv("DB_URL", "postgresql://u@h/db")
    S._sessions["s"] = _BrokenSession(RuntimeError("column does not exist"))
    before = S._retry_after

    assert asyncio.run(S.load_items("s")) == []
    assert S.session_backend_ok() is False
    assert S._retry_after == before


def test_successful_read_restores_backend_ok(monkeypatch):
    """一次成功读取要把 ``_backend_ok`` 翻回 True。

    错的话：偶发错误之后标志一直停在 False（只有重启或一次 ping 才能翻回来），
    观测上看起来像"永久故障"。
    """
    monkeypatch.setenv("DB_URL", "postgresql://u@h/db")
    S._sessions["s"] = FakeSession("s")
    S._backend_ok = False

    assert asyncio.run(S.load_items("s")) == []
    assert S.session_backend_ok() is True


def test_ping_without_backend_marks_unavailable():
    """钉住无 ``DB_URL`` 时 ping 直接判 False 并把状态写成"不可用"。

    错的话：健康检查在单机部署上报"未知/超时"，让人以为数据库挂了。
    """
    assert asyncio.run(S.ping_session_backend()) is False
    assert S._backend_ok is False


def test_ping_success_marks_backend_ok(monkeypatch):
    """钉住 ping 成功路径：执行 ``SELECT 1`` 后状态是 True。

    错的话：ping 永远是 False ⇒ 编排层一直认为会话后端不可用，跨轮记忆整条关掉。
    """
    monkeypatch.setenv("DB_URL", "postgresql://u@h/db")
    engine = _FakeEngine()
    monkeypatch.setattr(S, "_engine_or_raise", lambda: engine)

    assert asyncio.run(S.ping_session_backend()) is True
    assert S._backend_ok is True
    assert engine.connects == 1


def test_ping_connectivity_failure_opens_cooldown(monkeypatch):
    """钉住 ping 连不上 ⇒ False + 不可用 + 冷却。

    错的话：ping 失败不进冷却，健康检查自身变成重连风暴的来源。
    """
    monkeypatch.setenv("DB_URL", "postgresql://u@h/db")
    engine = _FakeEngine(ConnectionError("拒绝连接"))
    monkeypatch.setattr(S, "_engine_or_raise", lambda: engine)

    assert asyncio.run(S.ping_session_backend()) is False
    assert S._backend_ok is False
    assert S._retry_after > time.monotonic()


def test_ping_timeout_env_falls_back_on_garbage(monkeypatch):
    """钉住 ``AGENT_SESSION_PING_TIMEOUT`` 的解析：非数字回落 5.0，过小钳到 0.5。

    错的话：直接 ``float(raw)`` 会让一个手写的坏值在 import 期抛 ValueError，
    整个模块不可导入；不钳下界则 ``timeout=0`` 让 ping 必然超时。
    """
    monkeypatch.setenv("AGENT_SESSION_PING_TIMEOUT", "abc")
    assert S._ping_timeout() == 5.0

    monkeypatch.setenv("AGENT_SESSION_PING_TIMEOUT", "0.1")
    assert S._ping_timeout() == 0.5

    monkeypatch.setenv("AGENT_SESSION_PING_TIMEOUT", "2")
    assert S._ping_timeout() == 2.0


def test_drop_engine_without_running_loop_does_not_raise():
    """钉住同步上下文里 ``_drop_engine`` 不抛 ``RuntimeError: no running event loop``。

    错的话：这个函数在请求收尾/测试里被同步调用，拿不到 loop 就崩 —— 而它的职责
    只是"把坏引擎扔掉"，扔不掉也不该让调用方失败。
    """
    S._engine = object()
    S._sessions["a"] = 1

    S._drop_engine()

    assert S._engine is None
    assert S._sessions == {}


def test_dispose_quietly_swallows_dispose_errors():
    """钉住释放引擎时的异常被吞掉（只写 debug 日志）。

    错的话：关闭服务时引擎已经坏了，``dispose`` 抛错会打断整个关闭流程 ——
    为了一个已经作废的对象让进程退不干净。
    """
    asyncio.run(S._dispose_quietly(_DeadEngine()))


def test_dispose_session_backend_resets_everything(monkeypatch):
    """钉住关闭后端：释放引擎、清空缓存、状态回到初始值。

    错的话：进程退出时引擎不释放（连接泄漏）；或状态没清，测试/重启后
    仍然带着上一条命的冷却与失败标记。
    """
    engine = _FakeEngine()
    S._engine = engine
    S._sessions["a"] = 1
    S._backend_ok = True
    S._failure_logged = True
    S._retry_after = 99.0

    asyncio.run(S.dispose_session_backend())

    assert engine.disposed is True
    assert S._engine is None
    assert S._sessions == {}
    assert S._backend_ok is None
    assert S._failure_logged is False
    assert S._retry_after == 0.0

    # 没有引擎时也必须能安全地再调一次（幂等）。
    asyncio.run(S.dispose_session_backend())


def test_reset_sessions_clears_all_module_state():
    """钉住 ``reset_sessions`` 把所有模块级状态一次性复位。

    错的话：测试之间互相污染（上一条的冷却让下一条直接 None），
    而排查时最容易怀疑的是被测代码而不是残留状态。
    """
    S._engine = object()
    S._sessions["a"] = 1
    S._backend_ok = True
    S._failure_logged = True
    S._retry_after = 123.0

    S.reset_sessions()

    assert S._engine is None
    assert S._sessions == {}
    assert S._backend_ok is None
    assert S._failure_logged is False
    assert S._retry_after == 0.0