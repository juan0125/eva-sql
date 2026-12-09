"""결과 출력: table / csv / tsv / json / jsonl."""

from __future__ import annotations

import csv
import datetime as dt
import decimal
import io
import json
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Any

FORMATS = ("table", "csv", "tsv", "json", "jsonl")


@dataclass
class Table:
    """한 문장의 결과. 여러 서버에서 실행하면 맨 앞에 server 컬럼을 붙여 합친다."""

    title: str
    columns: list[str]
    rows: list[list[Any]]


def to_jsonable(v: Any) -> Any:
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, decimal.Decimal):
        # JSON 숫자로 내보내되, float 로 바꾸면 값이 달라지는 경우(큰 자릿수)는 문자열로 둔다
        f = float(v)
        return f if decimal.Decimal(repr(f)) == v else str(v)
    if isinstance(v, (dt.datetime, dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, dt.timedelta):
        return str(v)
    if isinstance(v, (bytes, bytearray)):
        try:
            return bytes(v).decode("utf-8")
        except UnicodeDecodeError:
            return "0x" + bytes(v).hex()
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, set):  # MySQL SET 타입
        return sorted(v)
    return str(v)


def to_text(v: Any, null: str) -> str:
    if v is None:
        return null
    if isinstance(v, (decimal.Decimal, dt.datetime, dt.date, dt.time)):
        return str(v)  # 3.00 → "3.00", datetime → "2026-12-01 10:00:00"
    j = to_jsonable(v)
    if isinstance(j, list):
        return ",".join(map(str, j))
    return str(j)


def _width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def _pad(s: str, width: int, right: bool) -> str:
    fill = " " * (width - _width(s))
    return fill + s if right else s + fill


def render_table(t: Table, max_col_width: int = 60) -> str:
    def cell(v: Any) -> str:
        s = to_text(v, "NULL").replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
        if _width(s) > max_col_width:
            while _width(s) > max_col_width - 1:
                s = s[:-1]
            s += "…"
        return s

    header = [cell(c) for c in t.columns]
    body = [[cell(v) for v in row] for row in t.rows]
    numeric = [
        any(r[i] is not None for r in t.rows)
        and all(isinstance(r[i], (int, float, decimal.Decimal)) or r[i] is None for r in t.rows)
        for i in range(len(t.columns))
    ]
    widths = [max([_width(h)] + [_width(r[i]) for r in body]) for i, h in enumerate(header)]
    sep = "+" + "+".join("-" * (w + 2) for w in widths) + "+"

    def line(cells: list[str], is_header: bool = False) -> str:
        return (
            "| "
            + " | ".join(_pad(c, w, numeric[i] and not is_header) for i, (c, w) in enumerate(zip(cells, widths)))
            + " |"
        )

    lines = [sep, line(header, True), sep, *(line(r) for r in body), sep]
    return "\n".join(lines)


def render(t: Table, fmt: str) -> str:
    if fmt == "table":
        return render_table(t)
    if fmt in ("csv", "tsv"):
        buf = io.StringIO()
        w = csv.writer(buf, delimiter="," if fmt == "csv" else "\t", lineterminator="\n")
        w.writerow(t.columns)
        w.writerows([to_text(v, "") for v in row] for row in t.rows)
        return buf.getvalue().rstrip("\n")
    records = [{c: to_jsonable(v) for c, v in zip(t.columns, row)} for row in t.rows]
    if fmt == "json":
        return json.dumps(records, ensure_ascii=False, indent=2)
    if fmt == "jsonl":
        return "\n".join(json.dumps(r, ensure_ascii=False) for r in records)
    raise ValueError(f"알 수 없는 포맷: {fmt}")
