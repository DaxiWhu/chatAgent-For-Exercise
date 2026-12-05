"""把大块原始数据在**模型之外**加工成小结果 —— 原始数据不进上下文。

为什么需要这一层（心得里"原始数据全量投喂"那一条）
================================================
工具返回是直接进对话历史的，而历史的每一轮调用都要重新送进模型。于是"一次读进来
一份 10 万行的 CSV"不是花一次钱，而是**之后每一次模型调用都花一次**，直到历史被
压缩掉为止。两边的现有防线都不够：

- ``AGENT_TOOL_RESULT_MAX_CHARS``（默认 8000）只在**入口**截断：模型拿到的是残片，
  而且残片里通常既没有聚合值也没有规律 —— 它只好再读一次、再截一次；
- 上下文压缩是**事后**的，压掉的往往是最早的用户原话（见 ``history_budget`` 的锚点
  说明），代价是"模型忘了自己在做什么"。

正确的做法是让这段数据**根本不进上下文**：给模型一个确定性的查询口，它说"按地区
把营收加总"，这里在进程里算完，只把结果表送回去。原始数据一个字节都不进历史。

为什么不直接执行模型写的程序
------------------------------
"让模型写一段处理逻辑、在沙箱里跑"能力最强，但代价是**在宿主上执行模型生成的代码**：
需要容器、需要网络与文件系统隔离、需要超时与内存上限，而且一旦漏洞就等于把机器交出去。
本项目的分工是：**声明式 SQL 在这里跑**（见 ``run_sql``：模型写逻辑、sqlite 引擎执行、
动作白名单只读、打断超时、结果截断），**真程序交给容器**（``sandbox.py`` 的 MCP 容器档，
断网、只读根、丢能力、限进程与内存）。两者都不在宿主上 ``eval`` 任意代码。

支持的数据形态
--------------
- **CSV / TSV**：自动识别分隔符与表头（``utf-8-sig``，容忍 BOM）。
- **JSON**：``[{...}, ...]``、``{"rows": [...]}`` 这类"对象数组"；标量数组按单列处理。
- **其他文本**：按行处理，只支持 ``head`` / ``slice`` / ``grep``。
"""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import time
from typing import Any, Sequence

from .steps import ToolContractError

__all__ = ["OPS", "QueryError", "describe", "run", "xlsx_to_text"]

#: 支持的查询类型。写成别的值直接拒绝（不"猜一个最像的"：静默纠正会让模型以为
#: 自己算的是统计，实际拿到的是前 20 行）。
OPS = ("describe", "head", "slice", "stats", "group", "filter", "grep", "sql")

#: 允许的聚合方式。
AGGS = ("count", "sum", "mean", "min", "max")

#: 解析进内存的行数上限。超过就拒绝并要求先切片 —— 这里的目标是"别进上下文"，
#: 而不是"把一个大文件扛进进程"。
MAX_ROWS = 50_000

#: 返回给模型的字符上限。比工具层的全局截断（8000）更紧：一张表超过这个长度，
#: 说明查询写得太宽，应该加 ``filter`` 或减小 ``limit``。
MAX_OUT = 6000

#: 一个文件最多读多少字节（8 MB）。再大的先切片/过滤，别整份拉进内存。
MAX_FILE_BYTES = 8 * 1024 * 1024

_MAX_PATTERN = 200


class QueryError(ToolContractError):
    """查询写错了（列名不存在、聚合方式不认识、正则编译失败……）。

    继承 ``ToolContractError`` 是为了让它被记成 ``bad_args``（模型填错），
    而不是 ``error``（实现坏了）—— 两者的处置方向完全相反。
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.reason = "bad_args"


# --------------------------------------------------------------------------- #
# 读入：三种形态归一成"一组行"
# --------------------------------------------------------------------------- #
def _load(text: str) -> tuple[str, list[dict[str, str]]]:
    """把正文归一成 ``(kind, rows)``；``rows`` 是"列名 → 单元格文本"的有序字典。

    顺序必须保留：表格的列顺序是给人看的，按字母排序会让"第一列是名称"变成
    "第一列是 avg_value"。
    """
    stripped = text.lstrip()
    if stripped[:1] in "[{":
        parsed = _load_json(stripped)
        if parsed is not None:
            return "json", parsed
    parsed_csv = _load_csv(text)
    if parsed_csv is not None:
        return "csv", parsed_csv
    return "text", [{"line": line} for line in text.splitlines()]


def _load_json(text: str) -> list[dict[str, str]] | None:
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    rows: Any = data
    if isinstance(data, dict):
        # ``{"rows": [...]}`` / ``{"data": [...]}`` / ``{"items": [...]}`` 是最常见的三种
        for key in ("rows", "data", "items", "records", "results"):
            if isinstance(data.get(key), list):
                rows = data[key]
                break
        else:
            rows = [data]
    if not isinstance(rows, list):
        return None
    if not rows:
        return []
    if all(isinstance(item, dict) for item in rows):
        out: list[dict[str, str]] = []
        for item in rows[:MAX_ROWS]:
            out.append({str(k): _cell(v) for k, v in item.items()})
        return out
    if all(not isinstance(item, (dict, list)) for item in rows):
        return [{"value": _cell(item)} for item in rows[:MAX_ROWS]]
    return None


def _load_csv(text: str) -> list[dict[str, str]] | None:
    """识别 CSV/TSV：第一行必须像表头（没有空列名、列数固定）。"""
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
    except csv.Error:
        dialect = csv.excel
    try:
        reader = csv.reader(io.StringIO(text), dialect)
        buffer = list(reader)
    except csv.Error:
        return None
    if len(buffer) < 2:
        return None
    header = [h.strip() for h in buffer[0]]
    if not header or any(not h for h in header) or len(set(header)) != len(header):
        return None
    if len(header) < 2:
        # 单列不算表：任何一段普通文字按单列解析都"成功"（第一行是表头、其余是行），
        # 于是 grep 去找不到 "line" 列、stats 会报"列 x 不存在"，看着像解析器坏了。
        # 交给纯文本分支，行号与 grep 才成立。
        return None
    width = len(header)
    rows: list[dict[str, str]] = []
    for line in buffer[1 : MAX_ROWS + 1]:
        if len(line) < width:
            line = line + [""] * (width - len(line))
        elif len(line) > width:
            # 多出来的字段说明根本不是这张表（比如正文里恰好有逗号）；
            # 但只有**少数几行**不齐时更像坏行，截掉即可。
            line = line[:width]
        rows.append({header[i]: line[i].strip() for i in range(width)})
    if not rows:
        return None
    return rows


_XLSX_SUFFIXES = (".xlsx", ".xlsm")


def xlsx_to_text(data: bytes, *, sheet: str = "") -> tuple[str, str, int, int]:
    """把 Excel 的一个工作表转成 CSV 文本 → ``(文本, 工作表名, 数据行数, 列数)``。

    约定**首行当表头**。业务表几乎都有表头，而把第一行数据当表头会让那一行
    永远消失；没有表头的表请让使用者先加一行。

    表头做两处补齐：空格子补成 ``列N``、重名加后缀。Excel 里合并单元格与空表头
    很常见，而"表头有空格/重名"会被后面的 CSV 解析判成"不是表格"、退回纯文本，
    于是 ``stats`` / ``group`` 全部失效 —— 那是最难查的一类退化。
    """
    try:
        from openpyxl import load_workbook
    except ImportError as e:  # pragma: no cover - 依赖缺失时给一句能看懂的话
        raise QueryError("服务端没有安装 openpyxl，读不了 xlsx。") from e
    try:
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as e:  # noqa: BLE001  坏文件、改了扩展名的别的格式都从这里出
        raise QueryError(
            f"这个 xlsx 打不开（{e}）：确认它是 Excel 文件，而不是改过扩展名的东西。"
        ) from e
    try:
        names = list(book.sheetnames)
        if not names:
            raise QueryError("这个 xlsx 里没有工作表。")
        wanted = (sheet or "").strip()
        if wanted and wanted not in names:
            raise QueryError(f"没有工作表 {wanted!r}；这份文件有：{'、'.join(names[:20])}。")
        title = wanted or names[0]
        header: list[str] = []
        body: list[list[str]] = []
        for raw in book[title].iter_rows(values_only=True):
            cells = [_excel_cell(value) for value in raw]
            if all(cell == "" for cell in cells):
                continue
            if not header:
                header = _excel_header(cells)
                continue
            if len(cells) < len(header):
                cells = cells + [""] * (len(header) - len(cells))
            body.append(cells[: len(header)])
            if len(body) >= MAX_ROWS:
                break
    finally:
        book.close()

    if not header:
        raise QueryError("这个工作表是空的（连表头都没有）。")
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    writer.writerows(body)
    return out.getvalue(), title, len(body), len(header)


def _excel_cell(value: Any) -> str:
    """Excel 单元格 → 文本；浮点整数去掉 ``.0``，日期用 ISO 形态。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _excel_header(cells: Sequence[str]) -> list[str]:
    header: list[str] = []
    seen: dict[str, int] = {}
    for index, cell in enumerate(cells):
        name = (cell or "").strip() or f"列{index + 1}"
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 1
        header.append(name)
    return header


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _num(text: str) -> float | None:
    """把单元格解析成数字。容忍千分位与货币符号，**不容忍**百分比（见下）。

    ``12%`` 不折算成 0.12：那样 "sum" 出来的数会悄悄换个量纲，而模型没有任何线索
    能发现 -- 宁可判成非数字，让它自己决定怎么算。
    """
    raw = (text or "").strip().replace(",", "").replace("，", "")
    for symbol in ("¥", "￥", "$", "元", " "):
        raw = raw.replace(symbol, "")
    if not raw or raw.endswith("%") or raw.endswith("％"):
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _column(rows: Sequence[dict[str, str]], name: str) -> str:
    """按列名取列（大小写不敏感、去首尾空格）。找不到就报出有哪些列。"""
    wanted = (name or "").strip().lower()
    if not wanted:
        raise QueryError("这次查询需要指定 column（列名）。")
    columns = list(rows[0].keys()) if rows else []
    for column in columns:
        if column.strip().lower() == wanted:
            return column
    raise QueryError(
        f"没有名为 {name!r} 的列。这张表的列是：{'、'.join(columns[:20]) or '（空表）'}。"
    )


# --------------------------------------------------------------------------- #
# 各种查询
# --------------------------------------------------------------------------- #
def _table(rows: Sequence[dict[str, str]], columns: Sequence[str], *, total: int) -> str:
    lines = [" | ".join(columns)]
    for row in rows:
        lines.append(" | ".join(str(row.get(c, "")) for c in columns))
    body = "\n".join(lines)
    if len(body) > MAX_OUT:
        body = body[:MAX_OUT] + f"\n…（结果太长，截到 {MAX_OUT} 字符；请加 filter 或减小 limit。）"
    return body


def _slice(rows: Sequence[dict[str, str]], *, offset: int, limit: int) -> str:
    columns = list(rows[0].keys()) if rows else []
    window = list(rows[offset : offset + limit])
    if not window:
        return f"这个区间没有数据（共 {len(rows)} 行，offset={offset}）。"
    body = _table(window, columns, total=len(rows))
    return f"{body}\n（共 {len(rows)} 行，这里给第 {offset + 1}~{offset + len(window)} 行。）"


def _stats(rows: Sequence[dict[str, str]], *, column: str) -> str:
    name = _column(rows, column)
    values = [_num(row.get(name, "")) for row in rows]
    numbers = [v for v in values if v is not None]
    if not numbers:
        return (
            f"列 {name!r} 里没有可当数字解析的值（{len(rows)} 行，例如 "
            f"{rows[0].get(name, '')!r}）。它可能是一列名称，改用 group/count 需要另一列。"
        )
    total = sum(numbers)
    return "\n".join(
        [
            f"列 {name}（{len(rows)} 行，其中 {len(numbers)} 个数字、{len(rows) - len(numbers)} 个非数字）",
            f"合计 = {total:.6g}",
            f"均值 = {total / len(numbers):.6g}",
            f"最小 = {min(numbers):.6g}",
            f"最大 = {max(numbers):.6g}",
        ]
    )


def _group(
    rows: Sequence[dict[str, str]], *, by: str, column: str, agg: str, limit: int
) -> str:
    key_column = _column(rows, by)
    agg = (agg or "count").strip().lower()
    if agg not in AGGS:
        raise QueryError(f"不认识的 agg={agg!r}，只支持 {'/'.join(AGGS)}。")
    if agg != "count" and not column:
        raise QueryError(f"agg={agg} 需要再指定 column（对哪一列做聚合）。")

    value_column = _column(rows, column) if column else ""
    buckets: dict[str, list[float]] = {}
    counts: dict[str, int] = {}
    for row in rows:
        key = (row.get(key_column) or "").strip()
        counts[key] = counts.get(key, 0) + 1
        if value_column:
            number = _num(row.get(value_column, ""))
            if number is not None:
                buckets.setdefault(key, []).append(number)

    def _value(key: str) -> float:
        if agg == "count":
            return float(counts[key])
        numbers = buckets.get(key) or []
        if not numbers:
            return 0.0
        if agg == "sum":
            return float(sum(numbers))
        if agg == "mean":
            return sum(numbers) / len(numbers)
        if agg == "min":
            return float(min(numbers))
        return float(max(numbers))

    ranked = sorted(counts, key=lambda k: (-_value(k), k))[:limit]
    lines = [f"{key_column} | {agg}({value_column or '行数'})"]
    for key in ranked:
        value = _value(key)
        shown = f"{value:.6g}" if agg != "count" else str(int(value))
        lines.append(f"{key or '（空）'} | {shown}")
    return "\n".join(lines) + f"\n（共 {len(counts)} 组，按 {agg} 取前 {len(ranked)} 组。）"


def _filter(
    rows: Sequence[dict[str, str]], *, column: str, value: str, limit: int
) -> str:
    name = _column(rows, column)
    wanted = (value or "").strip().lower()
    numbers = _num(wanted)
    matched: list[dict[str, str]] = []
    for row in rows:
        cell = (row.get(name) or "").strip().lower()
        if cell == wanted or (numbers is not None and _num(cell) == numbers):
            matched.append(row)
    if not matched:
        return f"没有一行的 {name} 等于 {value!r}（共 {len(rows)} 行）。"
    window = matched[:limit]
    body = _table(window, list(rows[0].keys()), total=len(matched))
    return f"{body}\n（命中 {len(matched)} 行，这里给前 {len(window)} 行。）"


def _row_text(row: dict[str, str]) -> str:
    """一行在 grep 眼里的样子：纯文本行就是它自己，表格行把各列拼起来。

    只认 ``row["line"]`` 会让"在 CSV 里找一条记录"这种最自然的用法静默返回零命中 ——
    表格不是另一种东西，它也是文本，只是有列名。
    """
    if set(row) == {"line"}:
        return row["line"]
    return " | ".join(row.values())


def _grep(rows: Sequence[dict[str, str]], *, pattern: str, limit: int) -> str:
    if not pattern:
        raise QueryError("grep 需要给 pattern（正则表达式）。")
    if len(pattern) > _MAX_PATTERN:
        raise QueryError(f"pattern 太长（{len(pattern)} > {_MAX_PATTERN}）：请缩小到关键词。")
    try:
        compiled = re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        raise QueryError(f"正则写错了：{e}") from e
    lines = [_row_text(row) for row in rows]
    hits = [(i + 1, line) for i, line in enumerate(lines) if compiled.search(line)]
    if not hits:
        return f"没有匹配 {pattern!r} 的行（扫描 {len(lines)} 行）。"
    window = hits[:limit]
    body = "\n".join(f"{number}: {line[:300]}" for number, line in window)
    return f"{body}\n（命中 {len(hits)} 行，这里给前 {len(window)} 行。）"


# --------------------------------------------------------------------------- #
# 模型写逻辑：一条 SQL 在这张表上跑完
#
# 五种固定算子覆盖的是"常见问题"，一旦模型要的是别的东西（交集、环比、窗口、
# 多列自定义条件）就无路可走 —— 它只能退回去把整份数据读进上下文，正是这一层要
# 避免的。所以给一个真正的逻辑出口：模型写 SQL，引擎执行，原始数据仍然不进上下文。
# 能力边界不靠"相信模型"，靠三层硬约束：
#   ① 动作白名单（authorizer）：只允许 SELECT/READ/FUNCTION/RECURSIVE，ATTACH
#      （能读别的文件）、PRAGMA、任何写操作一律拒绝；
#   ② 时间上限：错误的自连接能把 5 万行变成 25 亿行，进度回调按墙钟打断；
#   ③ 结果上限：行数与字符数都截断，且明说"还有更多"。
# --------------------------------------------------------------------------- #
#: 一条语句最多跑多久（秒）。超时由 sqlite 的进度回调打断。
SQL_TIMEOUT_SECONDS = 2.0

_MAX_SQL = 4000
_MAX_COLUMNS = 40
_MAX_CELL = 300

#: 允许的 sqlite 动作（白名单）：只读、只查已经装好的那张表。
_SQL_OK = frozenset(
    {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        sqlite3.SQLITE_RECURSIVE,
    }
)


def _authorize(action, arg1, arg2, dbname, source) -> int:  # noqa: ANN001, ARG001
    return sqlite3.SQLITE_OK if action in _SQL_OK else sqlite3.SQLITE_DENY


def _install(conn: sqlite3.Connection, columns: Sequence[str], rows: Sequence[dict[str, str]]) -> None:
    """把行装成 ``data`` 表。列全都能解析成数字才建成 NUMERIC，否则 TEXT。

    按列而不是按单元格判类型：同一列里一半是数字一半是文字，说明这列不是数值列
    （金额列里混进"暂无"很常见）；混着建会让 ``sum`` 安静地少算几行。
    """
    numeric = []
    for c in columns:
        values = [(row.get(c, "") or "").strip() for row in rows]
        numeric.append(all(_num(v) is not None or not v for v in values))
    defs = ", ".join(f'"{c}" {"NUMERIC" if n else "TEXT"}' for c, n in zip(columns, numeric))
    conn.execute(f"CREATE TABLE data ({defs})")
    placeholders = ", ".join("?" * len(columns))
    payload = [
        tuple(_num(row.get(c, "")) if n else (row.get(c, "") or "") for c, n in zip(columns, numeric))
        for row in rows
    ]
    conn.executemany(f"INSERT INTO data VALUES ({placeholders})", payload)


def _mixed(columns: Sequence[str], rows: Sequence[dict[str, str]]) -> list[tuple[str, str]]:
    """找出"大部分是数字、但掺了非数字"的列，返回 (列名, 一个反例)。

    这类列建成 NUMERIC 会把反例变成 NULL（``sum`` 静默少算），建成 TEXT 则
    ``sum`` 把文字当 0（同样静默）。两种都不对，而在这里替模型"猜"更糟 ——
    所以照 TEXT 建、并在结果下面点出来：要精确就先 ``where`` 掉那些行。
    """
    out: list[tuple[str, str]] = []
    for c in columns:
        values = [(row.get(c, "") or "").strip() for row in rows]
        filled = [v for v in values if v]
        bad = [v for v in filled if _num(v) is None]
        if bad and len(bad) < len(filled):
            out.append((c, bad[0]))
    return out


def run_sql(text: str, sql: str, *, limit: int = 20) -> str:
    """在 ``data`` 表上跑一条只读 SQL，把**结果**返回（原文不进上下文）。"""
    statement = (sql or "").strip()
    while statement.endswith(";"):
        statement = statement[:-1].rstrip()
    if not statement:
        raise QueryError("op='sql' 需要给 sql（一条 SELECT / WITH 查询）。")
    if len(statement) > _MAX_SQL:
        raise QueryError(f"sql 太长（{len(statement)} > {_MAX_SQL} 字符）：请只写这次要问的那一条。")
    head = statement.split(None, 1)[0].lower()
    if head not in ("select", "with"):
        raise QueryError(
            "这里只跑 SELECT / WITH 查询（只读）：表叫 `data`，列名见上一句。"
            "改数据请用 write_file；要算新列就在 SELECT 里用表达式。"
        )

    kind, rows = _load(text)
    if not rows:
        return f"这份数据是空的（识别为 {kind}，原文 {len(text)} 字符）。"
    columns = list(rows[0].keys())
    if len(columns) > _MAX_COLUMNS:
        raise QueryError(
            f"这张表有 {len(columns)} 列，超过 {_MAX_COLUMNS}：先把要用的列切出来再查。"
        )

    conn = sqlite3.connect(":memory:")
    try:
        _install(conn, columns, rows)
        conn.set_authorizer(_authorize)
        deadline = time.monotonic() + SQL_TIMEOUT_SECONDS
        conn.set_progress_handler(
            lambda: 1 if time.monotonic() > deadline else 0, 10_000
        )
        try:
            cursor = conn.execute(statement)
            fetched = cursor.fetchmany(limit + 1)
            names = [str(item[0]) for item in (cursor.description or [])]
        except sqlite3.OperationalError as e:
            if "interrupted" in str(e).lower():
                raise QueryError(
                    f"这条 SQL 跑了超过 {SQL_TIMEOUT_SECONDS:g} 秒，已中止。"
                    "多半是少了连接条件或范围太大：加 where / 先 group 再算。"
                ) from e
            raise QueryError(f"SQL 没跑通：{e}。表名 `data`，列名：{'、'.join(columns[:20])}。") from e
        except sqlite3.Error as e:
            raise QueryError(f"SQL 没跑通：{e}。表名 `data`，列名：{'、'.join(columns[:20])}。") from e
    finally:
        conn.close()

    window = [
        {name: _cell(value)[:_MAX_CELL] for name, value in zip(names, row)}
        for row in fetched[:limit]
    ]
    more = len(fetched) > limit
    body = _table(window, names, total=len(fetched))
    tail = (
        f"（命中{' 至少' if more else ''} {len(fetched)} 行，这里给前 {len(window)} 行；"
        f"原文 {len(text)} 字符没有进上下文。）"
    )
    warning = ""
    for name, example in _mixed(columns, rows):
        if name.lower() in statement.lower():
            warning += (
                f"\n⚠️ 列 {name} 里混着非数字（例如 {example!r}）：这条查询里它按文本处理，"
                "SUM/AVG 会把文字当 0。要精确就先 where 掉这类行，或先 filter 看一眼。"
            )
    return f"{body}\n{tail}{warning}"


def describe(text: str) -> str:
    """给出一张"这张表有什么"的名片：列名、类型、非空率、示例、前几行。

    为什么需要它：模型不知道列叫什么，就只能猜列名 —— 猜错一次，工具报"列不存在"，
    再来一次。先看一眼结构几乎不花钱（这里只回几十行），但能省掉后面一两轮试错。
    类型判断只看**非空值**：一列里多数是数字、夹了几个空，仍是 number。
    """
    kind, rows = _load(text)
    if not rows:
        return f"这份数据是空的（识别为 {kind}，原文 {len(text)} 字符）。"
    columns = list(rows[0].keys())
    sample = rows[:3]
    lines = [
        f"识别为 {kind}：{len(rows)} 行 × {len(columns)} 列（原文 {len(text)} 字符）。",
        "",
        "| 列 | 类型 | 非空（抽样） | 示例 |",
        "| --- | --- | --- | --- |",
    ]
    for name in columns:
        values = [row.get(name, "") for row in rows[:200]]
        filled = [value for value in values if str(value).strip()]
        numeric = [value for value in filled if _num(str(value)) is not None]
        column_type = "number" if filled and len(numeric) == len(filled) else "text"
        example = str(filled[0])[:40] if filled else ""
        lines.append(f"| {name} | {column_type} | {len(filled)}/{len(values)} | {example} |")
    lines.append("")
    lines.append("前 3 行：")
    for row in sample:
        lines.append(" · ".join(f"{c}={row.get(c, '')}" for c in columns))
    lines.append("")
    lines.append(
        '下一步：分布用 stats / group，取子集用 filter，复杂条件用 op="sql"（表名 data）。'
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def run(
    text: str,
    *,
    op: str = "head",
    column: str = "",
    by: str = "",
    agg: str = "",
    value: str = "",
    pattern: str = "",
    sql: str = "",
    limit: int = 20,
    offset: int = 0,
) -> str:
    """对 ``text`` 执行一次查询，返回**小结果**（表格 / 统计值 / 命中行）。"""
    choice = (op or "head").strip().lower()
    if choice not in OPS:
        raise QueryError(f"不认识的 op={op!r}，只支持 {'/'.join(OPS)}。")
    limit = max(1, min(int(limit or 20), 200))
    offset = max(0, int(offset or 0))

    if choice == "describe":
        return describe(text)

    kind, rows = _load(text)
    if not rows:
        return f"这份数据是空的（识别为 {kind}，原文 {len(text)} 字符）。"

    if choice == "sql":
        return run_sql(text, sql, limit=limit)

    if kind == "text" and choice in ("stats", "group", "filter"):
        raise QueryError(
            f"这份数据被识别成纯文本（不是表格），做不了 {choice}。"
            "可用：head / slice / grep。"
        )

    if choice == "head":
        return _slice(rows, offset=0, limit=limit)
    if choice == "slice":
        return _slice(rows, offset=offset, limit=limit)
    if choice == "stats":
        return _stats(rows, column=column)
    if choice == "group":
        return _group(rows, by=by, column=column, agg=agg, limit=limit)
    if choice == "filter":
        return _filter(rows, column=column, value=value, limit=limit)
    return _grep(rows, pattern=pattern, limit=limit)
