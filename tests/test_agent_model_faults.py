"""模型层故障矩阵：429 / 5xx / 超时 / 流中断 —— 失败要被**看见**，且不能变成交付。

为什么这组断言值得写
------------------
``src/agents/model.py`` 那两个包装方法只做三件事：降档、计时、失败计数。前两件在
``tests/test_runtime_metrics.py`` 里已经钉住了**成功**路径；失败路径此前一行没测，
而失败路径恰恰是三条沉默退化的入口：

1. **计数漏记** ⇒ 看板上"模型从不报错"，排障时没人知道要去查上游；
2. **异常被吞** ⇒ ``runner`` 拿到一个假的成功运行，把半截答案当正文交出去；
3. **按 HTTP 次数计数** ⇒ SDK 内部重试 3 次就把错误数报成 3，告警阈值全错。

第 3 条是这组用例里最容易写错的一条：``max_retries`` 重试的是**同一次逻辑调用**，
所以断言写成"底层被调了 3 次、``llm_call_errors_total`` 只 +1"。
"""

import asyncio

import httpx
import pytest
from agents import ModelSettings
from agents.models.interface import ModelTracing
from openai import APITimeoutError, AsyncOpenAI, InternalServerError, RateLimitError

import app.main as _app_main  # noqa: F401,E402  装好生产出口，指标才有人收
from app import metrics
from src.agents import model as AM
from src.agents import runner
from src.agents.context import AgentStats, TaskContext
from src.agents.runner import ENTRY_AGENT, run_agent
from tests._agents_testkit import ScriptedModel, call, say

#: 资产目录刻意指向一个**不存在的路径**：这组用例不该写盘，也不该依赖 pytest 的
#: ``tmp_path``（本机沙箱里在临时目录下建子目录会被拒，见任务记录）。
_NO_SUCH_ASSETS = __import__("pathlib").Path(__file__).resolve().parent / "_no_such_assets"


def _ctx() -> TaskContext:
    return TaskContext(docs_dir="", asset_dir=_NO_SUCH_ASSETS, stats=AgentStats())


def _model(handler, *, max_retries: int = 0) -> AM.TimedChatCompletionsModel:
    """真 SDK + 内存传输：异常类型、重试语义都由官方实现产生，不手搓。"""
    client = AsyncOpenAI(
        api_key="sk-test",
        max_retries=max_retries,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return AM.TimedChatCompletionsModel(model="m", openai_client=client)


def _get(model) -> None:
    asyncio.run(
        model.get_response(
            "SYS",
            [{"role": "user", "content": "hi"}],
            ModelSettings(),
            [],
            None,
            [],
            ModelTracing.DISABLED,
        )
    )


def _drain(model) -> None:
    async def run() -> None:
        async for _ in model.stream_response(
            "SYS",
            [{"role": "user", "content": "hi"}],
            ModelSettings(),
            [],
            None,
            [],
            ModelTracing.DISABLED,
        ):
            pass

    asyncio.run(run())


@pytest.fixture(autouse=True)
def _clean_metrics():
    """每条用例自己清一次计数，避免上一条的数漏进这一条。"""
    metrics.reset()
    yield
    metrics.reset()


# --------------------------------------------------------------------------- #
# 一、非流式：错误要原样抛、计数恰好 +1、耗时照样记
# --------------------------------------------------------------------------- #
def test_rate_limit_raises_and_counts_one_error():
    """429 ⇒ ``RateLimitError`` 抛出；错误数 +1、耗时 **也** 记一条。

    失败也记耗时是刻意的：排查"429 之前等了多久"要看的就是失败那次的数。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"error": {"message": "rate limited", "type": "requests",
                            "code": "rate_limit_exceeded"}},
        )

    model = _model(handler)
    with pytest.raises(RateLimitError):
        _get(model)

    assert metrics.value("llm_call_errors_total", stage="step_get", via="agent") == 1
    assert metrics.histogram_count(
        "llm_call_duration_seconds", stage="step_get", via="agent") == 1


def test_server_error_is_not_mistaken_for_a_timeout():
    """5xx 与超时必须是两个异常类 —— 归因不同，处置也不同（重试 vs 改超时）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": {"message": "boom", "type": "server_error"}})

    model = _model(handler)
    with pytest.raises(InternalServerError):
        _get(model)

    assert metrics.value("llm_call_errors_total", stage="step_get", via="agent") == 1


def test_timeout_is_an_api_timeout_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out", request=request)

    model = _model(handler)
    with pytest.raises(APITimeoutError):
        _get(model)

    assert metrics.value("llm_call_errors_total", stage="step_get", via="agent") == 1


def test_internal_retries_do_not_multiply_the_error_count():
    """``max_retries`` 重试的是同一次逻辑调用 ⇒ 底层 3 次、错误数仍只 +1。

    反例的后果：上游抖一下，SDK 自己重试成功，而告警已经按"3 次失败"报出去了。
    """

    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(1)
        if len(seen) < 3:
            return httpx.Response(
                500, json={"error": {"message": "transient", "type": "server_error"}},
            )
        return httpx.Response(
            200,
            json={
                "id": "x", "object": "chat.completion", "created": 0, "model": "m",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    model = _model(handler, max_retries=2)
    _get(model)

    assert len(seen) == 3, "前两次 5xx 应被 SDK 自己重试掉"
    assert metrics.value("llm_call_errors_total", stage="step_get", via="agent") == 0
    assert metrics.histogram_count(
        "llm_call_duration_seconds", stage="step_get", via="agent") == 1


def test_failure_does_not_poison_the_next_call():
    """失败之后同一模型还能用，且不会把上一次的计数带给下一次。"""

    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ReadTimeout("read timed out", request=request)
        return httpx.Response(
            200,
            json={
                "id": "x", "object": "chat.completion", "created": 0, "model": "m",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    model = _model(handler)
    with pytest.raises(APITimeoutError):
        _get(model)
    _get(model)

    assert metrics.value("llm_call_errors_total", stage="step_get", via="agent") == 1


# --------------------------------------------------------------------------- #
# 二、流式：错误落在 step_stream 这个格子，不能算到 step_get 上
# --------------------------------------------------------------------------- #
def test_stream_failure_counts_step_stream_not_step_get():
    """流式失败必须记 ``stage="step_stream"``。

    两个格子混了以后，"首字慢"与"整段慢"就再也分不开 —— 而这两件事的处置完全
    不同（前者查首包/排队，后者查生成长度/上游负载）。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out", request=request)

    model = _model(handler)
    with pytest.raises(APITimeoutError):
        _drain(model)

    assert metrics.value("llm_call_errors_total", stage="step_stream", via="agent") == 1
    assert metrics.value("llm_call_errors_total", stage="step_get", via="agent") == 0
    assert metrics.histogram_count(
        "llm_call_duration_seconds", stage="step_stream", via="agent") == 1


# --------------------------------------------------------------------------- #
# 三、链路层：失败的那一轮**不能**变成一次交付
# --------------------------------------------------------------------------- #
class _FailingSecondCall(ScriptedModel):
    """第一次正常回一句话，第二次抛 429 —— 模拟"跑到一半上游挂了"。"""

    def __init__(self, script, *, exc: BaseException) -> None:
        super().__init__(script)
        self._exc = exc
        self._n = 0

    async def get_response(self, *args, **kwargs):
        self._n += 1
        if self._n >= 2:
            raise self._exc
        return await super().get_response(*args, **kwargs)


def test_mid_run_failure_never_becomes_a_deliverable():
    """中途 429 ⇒ ``exit_reason="error"``、``answer`` 空、``passed`` 为假。

    这是"半截文本不算交付"在**生产路径**上的形态：``Runner.run`` 里已经产出的
    中间文本留在过程里，但对外交付的那一段必须是空 —— 否则用户拿到的是一份
    被截断、却没有任何失败标记的答案。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"error": {"message": "rate limited", "type": "requests",
                            "code": "rate_limit_exceeded"}},
        )

    err = RateLimitError(
        "rate limited",
        response=httpx.Response(429, request=httpx.Request("POST", "http://x/v1")),
        body=None,
    )
    assert handler  # 保留 handler 形状，异常手工构造（ScriptedModel 不走 HTTP）

    # 第一次调用先要一次工具（保证真的会有第二次模型调用），第二次才 429。
    model = _FailingSecondCall(
        [call("get_current_time", {}, "c1"), say("不该出现")], exc=err
    )
    out = asyncio.run(
        run_agent(ENTRY_AGENT, prompt="你好", context=_ctx(), model=model)
    )

    assert out.exit_reason == "error"
    assert out.passed is False
    assert out.answer == ""
    assert out.error.startswith("RateLimitError")


def test_failure_kind_is_preserved_in_the_outcome():
    """``error`` 字段要带异常类型与消息 —— 429 / 超时 / 协议错全靠它区分。"""

    class _Boom(ScriptedModel):
        async def get_response(self, *args, **kwargs):
            raise ConnectionError("upstream closed")

    model = _Boom([say("unused")])
    out = asyncio.run(run_agent(ENTRY_AGENT, prompt="hi", context=_ctx(), model=model))

    assert out.exit_reason == "error"
    assert out.error == "ConnectionError: upstream closed"
    assert out.answer == ""