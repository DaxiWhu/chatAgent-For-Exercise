"""Bounded, disk-backed SQL over workspace tables."""

from __future__ import annotations

import csv
import json
import sqlite3
import tempfile
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

from . import assetquery

MAX_BYTES = 128 * 1024 * 1024
MAX_ROWS = 1_000_000
TIMEOUT = 12.0


def _check(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise assetquery.QueryError("全表查询超时，未返回部分统计。请先缩小数据范围。")


def _json_rows(source, deadline: float) -> Iterator[list]:
    decoder = json.JSONDecoder()
    buffer = ""
    done = False

    def refill() -> bool:
        nonlocal buffer, done
        _check(deadline)
        if len(buffer) >= assetquery.MAX_FILE_BYTES:
            raise assetquery.QueryError("单条 JSON 记录超过 8 MiB。")
        part = source.read(64 * 1024)
        buffer += part
        done = not part
        return bool(part)

    def next_char() -> str:
        nonlocal buffer
        while True:
            buffer = buffer.lstrip()
            if buffer or done:
                return buffer[:1]
            refill()

    def value():
        nonlocal buffer
        while True:
            _check(deadline)
            try:
                item, end = decoder.raw_decode(buffer)
            except ValueError:
                if not refill():
                    raise assetquery.QueryError("JSON 记录不完整或格式错误。") from None
                continue
            if end != len(buffer) or done or not refill():
                buffer = buffer[end:]
                return item

    wrappers = {"rows", "data", "items", "records", "results"}

    def property_name():
        nonlocal buffer
        next_char()
        name = value()
        if not isinstance(name, str) or next_char() != ":":
            raise assetquery.QueryError("JSON 对象格式错误。")
        buffer = buffer[1:]
        next_char()
        return name

    wrapped = next_char() == "{"
    if wrapped:
        buffer = buffer[1:]
        while True:
            name = property_name()
            if name in wrappers and next_char() == "[":
                break
            value()
            if next_char() != ",":
                raise assetquery.QueryError("JSON 对象中找不到支持的数据数组。")
            buffer = buffer[1:]
    elif next_char() != "[":
        raise assetquery.QueryError("全表 JSON 查询需要对象数组。")
    buffer = buffer[1:]
    keys = None
    delimiter = next_char()
    if delimiter != "]":
        while True:
            record = value()
            if not isinstance(record, dict):
                raise assetquery.QueryError("全表 JSON 查询需要对象数组。")
            if keys is None:
                keys = list(record)
                yield keys
            if record.keys() - keys:
                raise assetquery.QueryError("JSON 条目有首行未声明的字段；请先统一列结构。")
            yield [record.get(key) for key in keys]
            delimiter = next_char()
            if delimiter == "]":
                break
            if delimiter != ",":
                raise assetquery.QueryError("JSON 数组格式错误。")
            buffer = buffer[1:]
            next_char()
    buffer = buffer[1:]
    if wrapped:
        while next_char() == ",":
            buffer = buffer[1:]
            if property_name() in wrappers and next_char() == "[":
                raise assetquery.QueryError("JSON 包装内有多组数据数组，请明确选择一组。")
            value()
        if next_char() != "}":
            raise assetquery.QueryError("JSON 包装对象不完整。")
        buffer = buffer[1:]
    if next_char():
        raise assetquery.QueryError("JSON 数组后含有多余内容。")


def _rows(path: Path, sheet: str, deadline: float) -> Iterator[list]:
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook

        with ZipFile(path) as archive:
            if sum(item.file_size for item in archive.infolist()) > assetquery._MAX_XLSX_EXPANDED_BYTES:
                raise assetquery.QueryError("Excel 解包后超过 64 MiB。")
        with closing(load_workbook(path, read_only=True, data_only=True)) as book:
            if sheet and sheet not in book.sheetnames:
                raise assetquery.QueryError(f"工作表 {sheet!r} 不存在，可用工作表：{book.sheetnames[:10]}")
            first = True
            for row in book[sheet or book.sheetnames[0]].iter_rows(values_only=True):
                _check(deadline)
                if any(cell is not None for cell in row):
                    cells = [assetquery._excel_cell(cell) for cell in row]
                    yield assetquery._excel_header(cells) if first else cells
                    first = False
        return
    with path.open(encoding="utf-8-sig", newline="") as source:
        extension = path.suffix.lower()
        if extension == ".json":
            yield from _json_rows(source, deadline)
        elif extension in (".csv", ".tsv"):
            dialect = "excel-tab" if extension == ".tsv" else "excel"
            try:
                dialect = csv.Sniffer().sniff(source.read(4096), delimiters=",;\t|")
            except csv.Error:
                pass
            source.seek(0)
            yield from (row for row in csv.reader(source, dialect=dialect) if row)
        else:
            raise assetquery.QueryError("全表查询支持 CSV、TSV、Excel 和 JSON 对象数组。")


def _load_table(conn, table: str, path: Path, sheet: str, deadline: float, remaining: int,
                quarter: int | None = None) -> int:
    with closing(_rows(path, sheet, deadline)) as rows:
        header = [str(cell).strip() for cell in next(rows, [])]
        if (not header or any(not name for name in header) or len(set(header)) != len(header)
                or len(header) > assetquery._MAX_COLUMNS):
            raise assetquery.QueryError(f"{path.name} 需要非空、无重复并且最多 40 列的表头。")
        columns = ", ".join('"' + name.replace('"', '""') + '" TEXT' for name in header)
        conn.execute(f"CREATE TABLE {table} ({columns})")
        placeholders = ", ".join("?" for _ in header)
        count = 0
        quarter_index = header.index(assetquery.quarter_column(header)) if quarter is not None else None

        def values():
            nonlocal count
            for row in rows:
                _check(deadline)
                count += 1
                if count > remaining:
                    raise assetquery.QueryError("所有源表合计超过 100 万行，未返回部分统计。")
                if len(row) != len(header):
                    raise assetquery.QueryError(f"{path.name} 第 {count} 条的列数与表头不一致。")
                if quarter_index is not None and not assetquery.quarter_matches(row[quarter_index], quarter):
                    continue
                yield tuple(None if cell is None else assetquery._cell(cell) for cell in row)

        conn.executemany(f"INSERT INTO {table} VALUES ({placeholders})", values())
        return count


def run(sources: list[tuple[Path, str]], sql: str, limit: int, *, quarter: int | None = None) -> str:
    if not 1 <= len(sources) <= 4:
        raise assetquery.QueryError("全表查询需要 1 至 4 个数据源。")
    if quarter is not None and len(sources) != 1:
        raise assetquery.QueryError("请先用单个指定源表核实本轮季度；跨表结果无法验证这项筛选条件。")
    sql = (sql or "").strip()
    head = sql.split(maxsplit=1)
    if not head or len(sql) > assetquery._MAX_SQL or head[0].lower() not in ("select", "with"):
        raise assetquery.QueryError("全表查询只接受一条 SELECT 或 WITH。")
    versions = [path.stat() for path, _ in sources]
    if sum(stat.st_size for stat in versions) > MAX_BYTES:
        raise assetquery.QueryError("源文件合计超过 128 MiB。")
    deadline = time.monotonic() + TIMEOUT
    limit = max(1, min(limit, 200))
    with tempfile.TemporaryDirectory(prefix="chatagent-table-") as directory:
        with closing(sqlite3.connect(Path(directory) / "query.db")) as conn:
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 2 * assetquery.MAX_FILE_BYTES)
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            total = 0
            try:
                for index, ((path, sheet), version) in enumerate(zip(sources, versions), 1):
                    name = "data" if index == 1 else f"data{index}"
                    total += _load_table(conn, name, path, sheet, deadline, MAX_ROWS - total, quarter)
                    current = path.stat()
                    if (current.st_ino, current.st_ctime_ns, current.st_mtime_ns, current.st_size) != (
                        version.st_ino, version.st_ctime_ns, version.st_mtime_ns, version.st_size
                    ):
                        raise assetquery.QueryError(f"{path.name} 在查询期间发生变更，请重试。")
                conn.set_authorizer(assetquery._authorize)
                cursor = conn.execute(sql)
                names = [item[0] for item in cursor.description]
                result = cursor.fetchmany(limit + 1)
                _check(deadline)
                if quarter is not None and (not result or all(cell in (None, "") for row in result for cell in row)):
                    raise assetquery.QueryError(f"第 {quarter} 季度查询没有可核实的值。请检查筛选条件，按当前季度重查。")
            except (sqlite3.Error, csv.Error, UnicodeError, OSError, ValueError) as exc:
                _check(deadline)
                raise assetquery.QueryError(f"全表查询失败：{exc}") from exc
    return assetquery.format_sql_result(names, result, limit) + f"\n完整扫描了 {total} 条源数据。"
