"""Check evidence that can be verified without asking a model to guess."""

from __future__ import annotations

import os
import re
from decimal import Decimal
from pathlib import PurePosixPath
from typing import Any


_EXT = r"\.(?:csv|tsv|xlsx|xlsm|json)"
_FILE = re.compile(
    rf'(?P<quote>[`"])(?P<quoted>[^\r\n`"]+?{_EXT})(?P=quote)|'
    rf'“(?P<curly>[^”\r\n]+?{_EXT})”|'
    rf'(?P<bare>(?:[\w.-]+[/\\])*[\w.-]+{_EXT})(?![a-z0-9_.])',
    re.I,
)
_AGGREGATE = re.compile(r"统计|汇总|合计|总额|总计|总和|总数|平均|分组|\b(?:count|sum|aggregate|average|total)\b", re.I)
_EXPLANATION = re.compile(r"怎么|如何|怎样|举例|\bhow (?:do|to|can)\b", re.I)
_QUARTER = re.compile(r"(?:第)?([一二三四1234])\s*季度|\bQ([1-4])\b", re.I)
_TEXT_SAVE = re.compile(r"(?:保存|另存|写入|存成|落盘|\bsave\b)[^\n。！？]{0,72}?(?<![\w/\\.-])([\w-]+\.txt)(?![\w.])", re.I)
_NUMBER = r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][-+]?\d{1,4})?"
_TOTAL = re.compile(rf"(?:合计|总额|总计|总和)\s*(?:为|是|[:：=])?\s*[¥￥]?\s*({_NUMBER})(?![\d.,eE]|\s*[千万亿])")
_SQL_SCALAR = re.compile(rf"^\s*({_NUMBER})\s*$\n（命中 1 行，", re.M)


def quarter_from(text: str) -> int | None:
    text = re.sub(r"不是[^，,。；;]*(?:[，,。；;]|$)", "", text)
    matches = {(first or second).translate(str.maketrans("一二三四", "1234"))
               for first, second in _QUARTER.findall(text)}
    return int(next(iter(matches))) if len(matches) == 1 else None


def source_path(value: str) -> str:
    return os.path.normcase(PurePosixPath(value.replace("\\", "/")).as_posix()).replace("\\", "/")


def mentioned_sources(goal: str) -> set[str]:
    return {source_path(next(part for part in match.group("quoted", "curly", "bare") if part))
            for match in _FILE.finditer(goal)}


def requested_sources(goal: str) -> set[str]:
    if not os.getenv("AGENT_WORKSPACE_DIR", "").strip() or not _AGGREGATE.search(goal) or _EXPLANATION.search(goal):
        return set()
    return mentioned_sources(goal)


def required_quarter(context: Any, paths: list[str]) -> int | None:
    sources = context.required_table_sources or requested_sources(context.goal)
    if len(sources) == 1 and sources <= {source_path(path) for path in paths}:
        return context.required_table_quarter or quarter_from(context.goal)
    return None


def requested_text_assets(goal: str) -> set[str]:
    if _EXPLANATION.search(goal):
        return set()
    return {os.path.normcase(name) for name in _TEXT_SAVE.findall(goal)}


def scoped_total(goal: str, output: str, op: str) -> str | None:
    if not re.search(r"合计|总额|总计|总和", goal) or re.search(r"分组|按.+(?:汇总|统计)", goal):
        return None
    match = (_SQL_SCALAR if op == "sql" else _TOTAL).search(output)
    return str(Decimal(match[1].replace(",", ""))) if match else None


def grouped_result(group: str, op: str, fields: dict, result: str) -> bool:
    names = {
        "门店": {"门店", "店铺", "shop", "store"},
        "地区": {"地区", "区域", "region"},
        "城市": {"城市", "city"},
        "渠道": {"渠道", "channel"},
    }.get(group, {group.casefold()})
    if op == "group":
        return str(fields.get("by", "")).strip().casefold() in names
    if op != "sql":
        return False
    lines = result.splitlines()
    header = next((line for line in lines if "|" in line), "")
    columns = [part.strip().casefold() for part in header.strip("|").split("|")]
    if not names.intersection(columns):
        return False
    sql = re.sub(r"/\*.*?\*/|--[^\n]*", "", str(fields.get("sql", "")), flags=re.S)
    match = re.search(r"\bgroup\s+by\s+(.*?)(?=\b(?:having|order|limit)\b|$)", sql, re.I | re.S)
    if not match:
        return False
    identifiers = set(re.findall(r"[\w]+", match[1].casefold()))
    return bool(names & identifiers or (columns[0] in names and match[1].strip() == "1"))


def issue(context: Any, *, check_plan: bool, answer: str = "") -> tuple[str, str] | None:
    sources = getattr(context, "required_table_sources", set()) or requested_sources(context.goal)
    missing = sources - context.queried_sources
    if missing:
        return "missing_source", "缺少指定源表的完整查询结果。请先查询：" + "、".join(sorted(missing))
    group = getattr(context, "required_table_group", "")
    if group and not getattr(context, "verified_table_group", False):
        return "missing_group", f"缺少按「{group}」分组的查询证据。请重新查表并带回分组列。"
    requested_assets = requested_text_assets(context.goal)
    if requested_assets:
        missing_assets = requested_assets - {
            os.path.normcase(path.name) for path in context.written_text_assets if path.is_file()
        }
        if missing_assets:
            return ("missing_artifact", "没有确认本次写入这些文本文件。请实际保存，工具参数使用不带 .txt 的文件名："
                    + "、".join(sorted(missing_assets)))
    totals = {Decimal(value) for value in context.scoped_totals}
    claims = {Decimal(match.replace(",", "")) for match in _TOTAL.findall(answer)}
    if len(totals) == 1 and claims and claims != totals:
        return "result_mismatch", f"答复中的合计与已核实的查询结果不一致，请使用查询结果 {next(iter(totals))}。"
    current = context.plan
    if check_plan and current is not None and current.unfinished():
        labels = "、".join(f"{step.id}. {step.title}" for step in current.unfinished())
        return "incomplete_plan", "交付前请完成下列步骤，或明确标记为 blocked 并说明原因：" + labels
    return None
