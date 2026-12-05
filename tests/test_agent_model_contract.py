"""契约式集成测试：真实模型网关到底接不接得住本项目的调用方式。

为什么需要它（而不是"探针跑一下就行"）
====================================
``tests/test_agent_model_faults.py`` 用 ``httpx.MockTransport`` 钉住的是**我们的包装
逻辑**（计数、计时、降档、重试语义）—— 它不管上游是不是真的按 OpenAI 协议说话。
而换一个网关（DeepSeek / 阿里云 MaaS / 自建 vLLM）时最常坏的不是包装层，是**协议细节**：

* 流式：有的网关只在最后一次性吐出全部文本，甚至不发 ``[DONE]``；
* 工具调用：有的网关不返回 ``tool_calls`` 的 ``id``，或者把 ``arguments`` 回成对象；
* 结构化产出：``json_schema`` 不被支持时只能降档到 ``json_object``（本项目默认档位），
  这时能不能解析出来完全取决于上游是否照 prompt 里的 schema 写 JSON。

这四件事在 mock 里全都"能过"，因为它们本来就是我们自己写的。所以必须有**一组默认
不跑、要显式开启**的用例，拿真实凭据打一遍 —— 探针（``tmp_probe/``）只能证明"当时
那一次是好的"，不能进回归、不会在换网关时提醒你。

怎么开
------
::

    AGENT_CONTRACT_TEST=1 python -m pytest tests/test_agent_model_contract.py -q

凭据从 ``.env`` 读（``AGENT_LLM_*`` 优先，回落到 ``LLM_*``），与生产同一套解析顺序。
**不设 ``AGENT_CONTRACT_TEST=1`` 时整份文件跳过**：普通 ``pytest tests/`` 不联网、
不烧配额，CI 也不需要任何 Key。

⚠️ 这组用例会真的花钱（每次 1~3k tokens）。不要把它们放进默认回归。
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

pytest.importorskip("agents", reason="openai-agents 未安装 ⇒ agent 链路会静默降级")

from agents import Agent, RunConfig, Runner, function_tool  # noqa: E402
from openai.types.responses import ResponseTextDeltaEvent  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from src.agents.model import build_model, structured_output_mode  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def _from_dotenv() -> dict[str, str]:
    """直接读 ``.env``：``tests/conftest.py`` 会把行为变量从进程环境里清掉。

    不能指望 ``os.environ`` —— conftest 的既定不变量是"测试进程等价于裸环境"，
    Key 在导入期就被擦掉了。这里只读文件、不写回环境，所以不破坏那条不变量。
    """
    path = ROOT / ".env"
    if not path.exists():
        return {}
    try:
        from dotenv import dotenv_values
    except Exception:  # noqa: BLE001  没有 dotenv 就当没有 .env
        return {}
    return {k: (v or "") for k, v in dotenv_values(path).items()}


_FILE_VALUES = _from_dotenv()


def _pick(name: str, default: str = "") -> str:
    return (os.getenv(name) or _FILE_VALUES.get(name) or default).strip()


_MODEL_NAME = _pick("AGENT_LLM_MODEL") or _pick("LLM_MODEL") or "deepseek-chat"
_API_KEY = _pick("AGENT_LLM_API_KEY") or _pick("LLM_API_KEY")
_API_BASE = _pick("AGENT_LLM_API_BASE") or _pick("LLM_API_BASE") or "https://api.deepseek.com"

_ENABLED = os.getenv("AGENT_CONTRACT_TEST", "").strip() == "1"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not _ENABLED,
        reason="契约测试默认关闭：设 AGENT_CONTRACT_TEST=1 才会真调模型网关（会花钱）",
    ),
    pytest.mark.skipif(not _API_KEY, reason="没有可用 Key：.env 里 AGENT_LLM_API_KEY / LLM_API_KEY 均为空"),
]


def _model(**kw):
    return build_model(
        model_name=_MODEL_NAME,
        api_key=_API_KEY,
        base_url=_API_BASE,
        timeout=60.0,
        max_retries=2,
        **kw,
    )


def _run(agent: Agent, prompt: str):
    return asyncio.run(
        Runner.run(agent, input=prompt, run_config=RunConfig(model=_model()))
    )


def _text(result) -> str:
    value = result.final_output
    return value if isinstance(value, str) else str(value or "")


# --------------------------------------------------------------------------- #
# ① 基本对话：网关按 Chat Completions 协议答了，且用量被回传
# --------------------------------------------------------------------------- #
def test_the_configured_gateway_answers():
    """最基础的一跳：能答、而且回传 usage。

    断言 usage 而不是只看文本：``usage`` 为空时，成本看板与"每次运行多少钱"全部
    归零，而答复看起来完全正常 —— 换网关后最常见的静默退化就是这一条。
    """
    result = _run(Agent(name="contract_basic", instructions="用一句话回答，不要寒暄。"), "什么是加权滑动窗口？")

    text = _text(result).strip()
    assert text, f"网关返回了空文本（model={_MODEL_NAME}, base={_API_BASE}）"
    usage = getattr(result.context_wrapper, "usage", None)
    assert usage is not None, "网关没有回传 usage —— 成本统计会静默归零"
    assert (getattr(usage, "total_tokens", 0) or 0) > 0, f"usage 全零：{usage}"


# --------------------------------------------------------------------------- #
# ② 流式：真的分多次到达，而不是最后一次性吐出
# --------------------------------------------------------------------------- #
def test_streaming_delivers_deltas_incrementally():
    """流式必须**分段**到达；只有一段说明网关把流式当整体返回（前端会像卡住）。

    为什么数段数而不是只看"拼起来非空"：一次性吐出的实现拼起来也完全正常，
    用户侧的差别只是"转圈 8 秒后突然出全文"——那是产品问题，不是协议问题，
    但在协议层能提前看到。
    """
    agent = Agent(name="contract_stream", instructions="用一句话回答，不要寒暄。")

    async def _consume() -> list[str]:
        # ``run_streamed`` **必须**在事件循环里创建：它在内部 ``create_task``，
        # 在循环外调用会直接 ``RuntimeError: no running event loop``。
        streamed = Runner.run_streamed(
            agent, input="用一句话解释什么是限流。", run_config=RunConfig(model=_model())
        )
        parts: list[str] = []
        async for event in streamed.stream_events():
            if event.type == "raw_response_event" and isinstance(event.data, ResponseTextDeltaEvent):
                parts.append(event.data.delta or "")
        return parts

    parts = asyncio.run(_consume())
    text = "".join(parts).strip()
    assert text, "流式没有任何文本增量"
    assert len(parts) > 1, f"只有 {len(parts)} 段增量 ⇒ 网关没有真正流式（或 SDK 侧被聚合了）"


# --------------------------------------------------------------------------- #
# ③ 工具调用：模型真的会调，并且工具结果回得去
# --------------------------------------------------------------------------- #
_CALLED: list[str] = []


@function_tool
def lookup_price(item: str) -> str:
    """查询某个商品的单价（人民币）。"""
    _CALLED.append(item)
    return "¥42.00"


def test_tool_calls_survive_the_gateway():
    """工具调用闭环：模型发出 ``tool_calls`` ⇒ 我们执行 ⇒ 结果回到模型 ⇒ 答出价格。

    换网关时坏得最隐蔽的一环是 ``tool_call_id``：有的网关不回 id，SDK 回填工具结果
    时就对不上，表现是"模型反复调同一个工具、最后说查不到"，而不是报错。
    """
    _CALLED.clear()
    agent = Agent(
        name="contract_tools",
        instructions="查价格必须调用 lookup_price 工具；拿到结果后只回答价格。",
        tools=[lookup_price],
    )
    result = _run(agent, "帮我查一下保温杯多少钱。")

    assert _CALLED, "模型一次都没调工具 —— 网关没把 tools 传下去，或 tool_calls 没解析出来"
    assert "42" in _text(result), f"工具结果没有回到答复里：{_text(result)!r}"


# --------------------------------------------------------------------------- #
# ④ 结构化产出：按当前档位（json_schema / json_object）真能解析
# --------------------------------------------------------------------------- #
class _WeatherAnswer(BaseModel):
    topic: str
    summary: str


@pytest.mark.skipif(
    structured_output_mode() == "none",
    reason="当前档位是 none（AGENT_STRUCTURED_OUTPUT=none），没有结构化产出可验",
)
def test_structured_output_parses_under_the_configured_mode():
    """默认档位（``json_object``）下，上游是否照着 prompt 里的 schema 写 JSON。

    这一档全靠模型自觉：响应里没有 schema 约束，网关若忽略 prompt 里的字段说明，
    解析就会失败。失败时必须**报出来**，而不是退化成"返回一句纯文本当作结构化结果"。
    """
    agent = Agent(
        name="contract_structured",
        instructions="按结构化字段回答，summary 不超过 30 字。",
        output_type=_WeatherAnswer,
    )
    result = _run(agent, "用结构化字段说说限流的基本思想。")

    answer = result.final_output_as(_WeatherAnswer, raise_if_incorrect_type=True)
    assert answer.topic.strip(), f"结构化产出的 topic 为空：{answer}"
    assert answer.summary.strip(), f"结构化产出的 summary 为空：{answer}"