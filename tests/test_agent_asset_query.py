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
    # 查询结果缓存是模块级的（跨用例存活），这里先清掉，免得断言读到上一次的命中。
    tools._QUERY_CACHE.clear()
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
# 模型写逻辑：一条只读 SQL
#
# 五种固定算子覆盖不了"交集、环比、窗口、多列条件"。这里放开的是**逻辑**，不是
# 权限：只读、只查这张表、有时间上限、结果截断。下面既测"算得对"，也测"逃不出去"。
# --------------------------------------------------------------------------- #
def test_sql_can_group_filter_and_order():
    out = assetquery.run(
        CSV,
        op="sql",
        sql="select region, sum(revenue) as total from data group by region "
        "having total > 40 order by total desc",
    )
    assert "华东 | 220" in out
    assert "华北 | 50" in out
    assert "西南" not in out, "having 必须真的过滤掉"


def test_sql_window_functions_work():
    out = assetquery.run(
        CSV,
        op="sql",
        sql="select region, revenue, rank() over (partition by region order by revenue desc) r "
        "from data",
    )
    assert "华东 | 120 | 1" in out


def test_sql_refuses_to_touch_other_databases():
    """ATTACH 能读宿主上任意文件 —— 这是这一层最危险的越权入口。"""
    with pytest.raises(assetquery.QueryError):
        assetquery.run(CSV, op="sql", sql="attach database '/tmp/other.db' as other")


def test_sql_refuses_to_write():
    with pytest.raises(assetquery.QueryError) as err:
        assetquery.run(CSV, op="sql", sql="delete from data")
    assert "只读" in str(err.value)


def test_sql_refuses_metadata_probing():
    """``pragma_table_info`` 是"表值函数"形态，能绕开对 PRAGMA 关键字的前置检查。"""
    with pytest.raises(assetquery.QueryError) as err:
        assetquery.run(CSV, op="sql", sql="select * from pragma_table_info('data')")
    assert "not authorized" in str(err.value) or "没跑通" in str(err.value)


def test_sql_cannot_load_extensions():
    with pytest.raises(assetquery.QueryError):
        assetquery.run(CSV, op="sql", sql="select load_extension('evil')")


def test_sql_refuses_multiple_statements():
    with pytest.raises(assetquery.QueryError) as err:
        assetquery.run(CSV, op="sql", sql="select 1; select 2")
    assert "statement" in str(err.value).lower() or "没跑通" in str(err.value)


def test_sql_is_interrupted_instead_of_running_forever():
    """一个漏了连接条件的自连接足够让 5 万行变成 25 亿行。"""
    import time

    started = time.monotonic()
    with pytest.raises(assetquery.QueryError) as err:
        assetquery.run(
            CSV,
            op="sql",
            sql="with recursive c(x) as (select 1 union all select x + 1 from c) "
            "select count(*) from c",
        )
    assert "秒" in str(err.value)
    assert time.monotonic() - started < assetquery.SQL_TIMEOUT_SECONDS + 3


def test_sql_says_when_there_are_more_rows_than_it_shows():
    body = "n,v\n" + "\n".join(f"{i},{i}" for i in range(50)) + "\n"
    out = assetquery.run(body, op="sql", sql="select * from data", limit=5)
    assert "至少" in out


def test_sql_works_on_plain_text_as_one_line_column():
    text = "启动完成\n读取配置失败: EACCES\n重试\n"
    out = assetquery.run(text, op="sql", sql="select line from data where line like '%失败%'")
    assert "EACCES" in out


def test_sql_keeps_a_numeric_column_numeric_despite_blank_cells():
    """报表里的空单元格很常见；它不该把整列降级成文本（否则 sum 静默少算）。"""
    body = "region,revenue\n华东,100\n华北,\n华东,120\n"
    out = assetquery.run(body, op="sql", sql="select sum(revenue) from data")
    assert "220" in out


def test_sql_warns_when_a_column_mixes_numbers_and_words():
    """混了"暂无"的金额列：SUM 会把文字当 0，不点出来就是一次静默错账。"""
    body = "region,revenue\n华东,100\n华北,暂无\n"
    out = assetquery.run(body, op="sql", sql="select sum(revenue) from data")
    assert "混着非数字" in out and "暂无" in out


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


def test_the_tool_passes_sql_through(monkeypatch, scratch, state, sink):
    (scratch / "sales.csv").write_text(CSV, encoding="utf-8", newline="")
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(scratch))

    out = _call(
        tools.query_asset,
        state,
        path="sales.csv",
        op="sql",
        sql="select sum(revenue) as total from data",
    )

    assert "300" in out
    assert "没有进上下文" in out
    assert [item["op"] for item in sink.values("agent_asset_query_total")] == ["sql"]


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


# --------------------------------------------------------------------------- #
# Excel：业务数据最常见的形态
# --------------------------------------------------------------------------- #
def _write_xlsx(path: Path, rows: list[list[object]], *, sheet: str = "数据") -> None:
    from openpyxl import Workbook

    book = Workbook()
    book.active.title = sheet
    for row in rows:
        book.active.append(row)
    book.save(path)


def test_an_excel_sheet_becomes_a_table(scratch):
    """xlsx 要能直接当表查：否则模型只能整份 read_file，拿到的是二进制乱码。"""
    path = scratch / "sales.xlsx"
    _write_xlsx(path, [["region", "revenue"], ["华东", 100], ["华北", 50], ["华东", 120]])

    text, title, rows, cols = assetquery.xlsx_to_text(path.read_bytes())

    assert (title, rows, cols) == ("数据", 3, 2)
    assert "华东,100" in text, "整数浮点要去掉 .0，否则统计列会被当成文本"
    assert "合计 = 270" in assetquery.run(text, op="stats", column="revenue")


def test_excel_can_pick_a_named_sheet(scratch):
    from openpyxl import Workbook

    book = Workbook()
    book.active.title = "一月"
    book.active.append(["a"])
    book.active.append([1])
    second = book.create_sheet("二月")
    second.append(["b"])
    second.append([2])
    path = scratch / "two.xlsx"
    book.save(path)

    text, title, _rows, _cols = assetquery.xlsx_to_text(path.read_bytes(), sheet="二月")
    assert title == "二月" and "b" in text

    with pytest.raises(assetquery.QueryError) as err:
        assetquery.xlsx_to_text(path.read_bytes(), sheet="三月")
    assert "一月" in str(err.value) and "二月" in str(err.value)


def test_excel_headers_are_repaired_so_columns_stay_addressable(scratch):
    """合并单元格留空、两列同名，在业务表里很常见。

    不修的话表头带空/重名 ⇒ CSV 解析判"不是表格" ⇒ 退回纯文本 ⇒ stats/group 全废，
    而报错只会说"列不存在"，查起来极费劲。
    """
    path = scratch / "messy.xlsx"
    _write_xlsx(path, [[None, "revenue", "revenue"], ["华东", 1, 2]])

    text, _title, _rows, _cols = assetquery.xlsx_to_text(path.read_bytes())

    assert "列1" in text and "revenue_2" in text
    # 两列各自独立可寻址：同名那列不会把另一列的数字吞进去。
    assert "合计 = 1" in assetquery.run(text, op="stats", column="revenue")
    assert "合计 = 2" in assetquery.run(text, op="stats", column="revenue_2")


def test_the_query_tool_opens_an_xlsx(monkeypatch, scratch, state):
    path = scratch / "sales.xlsx"
    _write_xlsx(path, [["region", "revenue"], ["华东", 100], ["华北", 50]])
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(scratch))

    out = _call(tools.query_asset, state, path="sales.xlsx", op="stats", column="revenue")

    assert "合计 = 150" in out
    assert "Excel 工作表" in out
    assert "没有进上下文" in out


# --------------------------------------------------------------------------- #
# 先看结构，再问数
# --------------------------------------------------------------------------- #
def test_describe_lists_the_columns_and_their_types():
    out = assetquery.run(CSV, op="describe")

    assert "4 行" in out and "region" in out and "revenue" in out
    assert "number" in out and "text" in out
    assert 'op="sql"' in out


def test_the_query_tool_can_describe(monkeypatch, scratch, state):
    (scratch / "sales.csv").write_text(CSV, encoding="utf-8", newline="")
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(scratch))

    out = _call(tools.query_asset, state, path="sales.csv", op="describe")

    assert "revenue" in out and "number" in out


# --------------------------------------------------------------------------- #
# 目录发现：不知道有什么，就只能猜文件名
# --------------------------------------------------------------------------- #
def test_list_data_shows_only_files_that_can_be_opened(monkeypatch, scratch, state):
    (scratch / "sales.csv").write_text(CSV, encoding="utf-8", newline="")
    (scratch / "notes.md").write_text("# 说明", encoding="utf-8", newline="")
    (scratch / ".env").write_text("SECRET=1", encoding="utf-8", newline="")
    backup = scratch / ".backup"
    backup.mkdir()
    (backup / "old.csv").write_text(CSV, encoding="utf-8", newline="")
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(scratch))

    out = _call(tools.list_data, state)

    assert "sales.csv" in out and "notes.md" in out
    assert "SECRET" not in out
    assert ".backup" not in out and "old.csv" not in out


def test_list_data_can_be_scoped_to_a_subdirectory(monkeypatch, scratch, state):
    sub = scratch / "data"
    sub.mkdir()
    (sub / "a.csv").write_text(CSV, encoding="utf-8", newline="")
    (scratch / "b.csv").write_text(CSV, encoding="utf-8", newline="")
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(scratch))

    out = _call(tools.list_data, state, prefix="data")

    assert "data/a.csv" in out and "b.csv" not in out


def test_the_data_tools_are_all_hidden_without_a_workspace(monkeypatch):
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    assert tools.workspace_tools() == []


# --------------------------------------------------------------------------- #
# 重复查询不重复计算
# --------------------------------------------------------------------------- #
def test_the_same_query_is_not_recomputed(monkeypatch, scratch, state, sink):
    (scratch / "sales.csv").write_text(CSV, encoding="utf-8", newline="")
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(scratch))

    first = _call(tools.query_asset, state, path="sales.csv", op="stats", column="revenue")
    second = _call(tools.query_asset, state, path="sales.csv", op="stats", column="revenue")

    assert first == second
    assert sink.values("agent_asset_query_cache_hits_total") == [{"amount": 1}]


def test_editing_the_file_invalidates_the_cached_answer(monkeypatch, scratch, state):
    path = scratch / "sales.csv"
    path.write_text(CSV, encoding="utf-8", newline="")
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(scratch))

    first = _call(tools.query_asset, state, path="sales.csv", op="stats", column="revenue")
    # 换一份**长度完全相同**的内容：缓存键若只看大小，这里就会返回旧答案。
    path.write_text(
        "region,revenue,month\n华东,900,1\n华北,80,1\n华东,220,2\n西南,40,2\n",
        encoding="utf-8",
        newline="",
    )
    second = _call(tools.query_asset, state, path="sales.csv", op="stats", column="revenue")

    assert "300" in first and "1240" in second, "文件变了还回旧答案，比算错更难发现"
