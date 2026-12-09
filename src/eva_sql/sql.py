"""SQL 파일 읽기, 문장 분리, 읽기 전용 판별."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

import sqlparse
from sqlparse import tokens as T

# get_type() 이 SELECT 가 아니어도 데이터를 바꾸지 않는 문장의 첫 키워드
READ_KEYWORDS = {"SHOW", "DESC", "DESCRIBE", "EXPLAIN", "USE", "HELP"}


@dataclass(frozen=True)
class Statement:
    index: int  # 1부터
    source: str  # 파일 이름 또는 "-e"
    sql: str

    @property
    def is_read(self) -> bool:
        return is_read_statement(self.sql)

    @property
    def first_line(self) -> str:
        line = " ".join(sqlparse.format(self.sql, strip_comments=True).split())
        return line if len(line) <= 80 else line[:77] + "..."


def is_read_statement(sql: str) -> bool:
    parsed = sqlparse.parse(sql)
    if not parsed:
        return True
    stmt = parsed[0]
    # WITH ... SELECT 는 SELECT, WITH ... UPDATE 는 UPDATE 로 나온다.
    if stmt.get_type() == "SELECT":
        # SELECT ... INTO OUTFILE / FOR UPDATE 는 읽기로 보지 않는다
        upper = " ".join(t.normalized for t in stmt.flatten() if t.ttype in T.Keyword)
        return " INTO " not in f" {upper} " and "FOR UPDATE" not in upper
    first = stmt.token_first(skip_cm=True, skip_ws=True)
    return first is not None and first.normalized.upper() in READ_KEYWORDS


def split_statements(text: str, source: str) -> list[Statement]:
    out: list[Statement] = []
    for raw in sqlparse.split(text):
        # 주석만 있는 조각은 건너뛴다
        if not sqlparse.format(raw, strip_comments=True).strip().rstrip(";").strip():
            continue
        sql = raw.strip()
        if sql.endswith(";"):
            sql = sql[:-1].rstrip()
        out.append(Statement(index=len(out) + 1, source=source, sql=sql))
    return out


def load_statements(files: list[Path], inline: list[str]) -> list[Statement]:
    """여러 파일과 -e 인자를 순서대로 읽어 하나의 문장 목록으로 만든다."""
    stmts: list[Statement] = []
    for f in files:
        if str(f) == "-":
            text, source = sys.stdin.read(), "<stdin>"
        else:
            text, source = f.read_text(encoding="utf-8"), f.name
        stmts += split_statements(text, source)
    for i, text in enumerate(inline, 1):
        stmts += split_statements(text, f"-e#{i}" if len(inline) > 1 else "-e")
    return [Statement(index=i, source=s.source, sql=s.sql) for i, s in enumerate(stmts, 1)]
