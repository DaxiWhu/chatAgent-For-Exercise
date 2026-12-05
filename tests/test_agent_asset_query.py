"""大文件查询：让原始数据留在服务端，只把"答案"送回模型。

这条能力解决的是"成本随轮数放大"的一类浪费：接口返回的原始数据动辄几万字符，
模型往往只需要其中一个合计、一组分组或几行命中。整份塞进工具结果有两个后果 ——
①这一轮贵；②这段正文从此进入历史，**之后每一次模型调用都要重新付一遍**，
还会把更早的指令挤出窗口（压缩一旦发生，细节就再也找不回来）。

所以这里测两件事，缺一不可：
  · 各种表形态（CSV / 表头带 BOM / JSON 对象数组 / 纯文本）都真的算得对；
  · 工具层把"原文没进上下文"这件事**说出来**，并且拒绝走投无路的输入
    （路径越界、文件过大、列不存在、非法操作），而不是把整份读进来硬算。

``tmp_path`` 在本机不可用（目录由 pytest 建，权限修不了），统一用
``tests/_scratch`` 下自建目录。
"""
from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from pathlib import Path

import pytest

from src import observability
from src.agents import assetquery, tools

SCRATCH = Path(__file__).resolve().parent / "_scratch"

CSV = "region,revenue,month\n华东,100,1\n华北,50,1\n华东,120,2\n西南,30,2\n"


@pytest.fixture()
def scratch():
    path = SCRATCH / f"aq-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


class _Sink:
    """最小记录型 sink：只收计数，够断言"省了多少、拒了没有"。"""

    def __init__(self) -> None:
        self.counters: list[tuple[str, dict]] = []

    def counter(self, name: str, amount: int = 1, **labels) -> None:
        self.counters.append((name, dict(labels, amount=amount)))

    def histogram(self, name: str, value: float, **labels) -> None:
        pass

    def gauge(self, name: str, value: float, **labels) -> None:
        pass

    def values(self, name: str) -> list[dict]:
        return [labels for got, labels in self.counters if got == name]


@pytest.fixture()
def sink():
    recorder = _Sink()
    observability.set_sink(recorder)
    try:
        yield recorder
    finally:
        observability.reset_sink()


# --------------------------------------------------------------------------- #
# 解析与计算
# --------------------------------------------------------------------------- #
def test_head_shows_the_header_and_how_much_is_left():
    out = assetquery.run(CSV, op="head", limit=2)
    assert "region | revenue | month" in out
    assert "华东 | 100 | 1" in out and "华北 | 50 | 1" in out
    assert "共 4 行" in out


def test_stats_tolerates_thousands_separators_and_currency():
    """报表里的数字通常带千分位与货币符号；不认就会把 "1,200" 读成 1。

    带逗号的数字在 CSV 里通常是**带引号**的（``"1,200"``）—— 这是 Excel 导出的
    默认形态；引号由解析器剥掉，剩下的必须是能读的数。
    """
    text = 'item,amount\nA,"1,200"\nB,"￥800"\nC,"$1,000"\n'
    out = assetquery.run(text, op="stats", column="amount")
    assert "合计 = 3000" in out
    assert "3 个数字" in out


def test_stats_reports_how_many_values_it_could_read():
    out = assetquery.run(CSV, op="stats", column="revenue")
    assert "4 个数字" in out and "0 个非数字" in out
    assert "合计 = 300" in out and "均值 = 75" in out
    assert "最小 = 30" in out and "最大 = 120" in out


def test_group_sums_and_sorts():
    out = assetquery.run(CSV, op="group", by="region", column="revenue", agg="sum")
    assert "华东 | 220" in out
    # 降序：最值钱的那组排前面，模型第一次截断也不会看漏。
    assert out.index("华东 | 220") < out.index("华北 | 50")


def test_filter_keeps_only_matching_rows():
    out = assetquery.run(CSV, op="filter", column="region", value="华东")
    assert "命中 2 行" in out
    assert "华北" not in out and "西南" not in out


def test_grep_finds_lines_in_plain_text():
    text = "启动完成\n读取配置失败: EACCES\n重试\n读取配置失败: ENOENT\n"
    out = assetquery.run(text, op="grep", pattern="失败")
    assert "2 行" in out and "EACCES" in out


def test_json_array_of_objects_is_a_table():
    payload = json.dumps([{"name": "a", "v": 1.0}, {"name": "b", "v": 3}])
    out = assetquery.run(payload, op="stats", column="v")
    assert "合计 = 4" in out and "均值 = 2" in out


def test_a_bom_and_crlf_do_not_leak_into_the_first_column_name():
    """Excel 导出的 CSV 常常带 BOM、用 CRLF：不去掉就会得到列名 "\\ufeffregion"。"""
    out = assetquery.run("\ufeffregion,v\r\n华东,1\r\n华北,2\r\n", op="stats", column="v")
    assert "合计 = 3" in out


# --------------------------------------------------------------------------- #
# 拒绝：说清"你能做什么"，而不是猜或者硬算
# --------------------------------------------------------------------------- #
def test_an_unknown_column_lists_the_columns_that_do_exist():
    with pytest.raises(assetquery.QueryError) as err:
        assetquery.run(CSV, op="stats", column="nope")
    assert "region" in str(err.value) and "revenue" in str(err.value)
    assert err.value.reason == "bad_args"


def test_plain_text_refuses_aggregation_and_says_what_it_can_do():
    with pytest.raises(assetquery.QueryError) as err:
        assetquery.run("a\nb\n", op="stats", column="x")
    assert "grep" in str(err.value)


def test_an_invalid_operation_lists_the_operations():
    with pytest.raises(assetquery.QueryError) as err:
        assetquery.run(CSV, op="summarize")
    assert "head" in str(err.value) and "grep" in str(err.value)


def test_a_bad_regular_expression_is_a_bad_argument_not_a_crash():
    with pytest.raises(assetquery.QueryError) as err:
        assetquery.run("a\n", op="grep", pattern="([")
    assert "正则" in str(err.value)


def test_the_limit_is_clamped_instead_of_trusted():
    """``limit=10**6`` 是一个真实的模型失误；照办等于把整份文件又读进上下文。"""
    text = "n\n" + "\n".join(str(i) for i in range(500)) + "\n"
    out = assetquery.run(text, op="head", limit=10**6)
    assert out.count("\n") <= assetquery.MAX_OUT


def test_a_huge_table_is_truncated_at_the_row_cap(monkeypatch):
    monkeypatch.setattr(assetquery, "MAX_ROWS", 3)
    text = "n,v\n1,a\n2,b\n3,c\n4,d\n5,e\n"
    out = assetquery.run(text, op="head", limit=3)
    assert "共 3 行" in out, "超过行数上限时必须只认前 N 行，并在提示里说清"
    assert "4 | d" not in out


# --------------------------------------------------------------------------- #
# 工具层：原文真的没进上下文，而且这件事被说出来
# --------------------------------------------------------------------------- #
def _call(tool, state, **kwargs) -> str:
    from agents.tool_context import ToolContext
    from agents.usage import Usage

    payload = json.dumps(kwargs, ensure_ascii=False)
    ctx = ToolContext(
        context=state,
        usage=Usage(),
        tool_name=tool.name,
        tool_call_id="c1",
        tool_arguments=payload,
    )
    return asyncio.run(tool.on_invoke_tool(ctx, payload))


@pytest.fixture()
def state(scratch):
    from tests._agents_testkit import make_ctx

    return make_ctx(scratch)


def test_the_query_tool_is_hidden_until_a_workspace_is_configured(monkeypatch):
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    assert "query_asset" not in [t.name for t in tools.workspace_tools()]
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", ".")
    assert "query_asset" in [t.name for t in tools.workspace_tools()]


def test_the_tool_returns_the_answer_and_says_the_original_stayed_put(
    monkeypatch, scratch, state, sink
):
    body = CSV * 200  # 几千字符：够说明"原文没进来"
    (scratch / "sales.csv").write_text(body, encoding="utf-8", newline="")
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(scratch))

    out = _call(tools.query_asset, state, path="sales.csv", op="stats", column="revenue")

    assert "合计 = 60000" in out
    assert "没有进上下文" in out
    assert body[:100] not in out, "整份原文不能出现在返回值里"
    assert sink.values("agent_asset_query_total") == [
        {"op": "stats", "result": "ok", "amount": 1}
    ]
    saved = sink.values("agent_asset_query_chars_saved_total")
    assert saved and saved[0]["amount"] > 0


def test_a_rejected_query_is_counted_separately(monkeypatch, scratch, state, sink):
    (scratch / "t.csv").write_text(CSV, encoding="utf-8", newline="")
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(scratch))

    got = _call(tools.query_asset, state, path="t.csv", op="stats", column="nope")

    assert "nope" in got and "region" in got
    assert [item["result"] for item in sink.values("agent_asset_query_total")] == ["rejected"]
    assert sink.values("agent_asset_query_chars_saved_total") == []


def test_the_tool_cannot_step_outside_the_workspace(monkeypatch, scratch, state):
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(scratch))
    got = _call(tools.query_asset, state, path="../escape.csv")
    assert "工作区外" in got or "越界" in got


def test_an_oversized_file_is_refused_instead_of_loaded(monkeypatch, scratch, state):
    big = scratch / "big.txt"
    big.write_text("x" * (assetquery.MAX_FILE_BYTES + 10), encoding="utf-8")
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(scratch))
    got = _call(tools.query_asset, state, path="big.txt")
    assert "太大" in got


# --------------------------------------------------------------------------- #
# 工具裁剪省下的字符数
# --------------------------------------------------------------------------- #
def test_narrowing_counts_the_characters_it_saved(monkeypatch, sink):
    from src.agents import toolselect

    class _Fake:
        def __init__(self, name, description):
            self.name = name
            self.description = description
            self.params_json_schema = {"type": "object", "properties": {}}

    tools_ = [
        _Fake("deliver", "交付正文" * 20),
        _Fake("build_slide_deck", "做幻灯片" * 20),
        _Fake("generate_image", "出图" * 20),
    ]
    monkeypatch.setenv("AGENT_TOOL_SELECT", "keyword")
    monkeypatch.setenv("AGENT_TOOL_SELECT_MAX", "1")
    monkeypatch.setattr(toolselect, "keep", lambda: ("deliver",))

    toolselect.select("做一张幻灯片", tools_, keep=("deliver",), limit=1)

    saved = sink.values("agent_tool_select_chars_saved_total")
    assert saved and saved[0]["amount"] > 0
