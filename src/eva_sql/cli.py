"""eva-sql: YAML 에 등록한 MySQL 서버들에 .sql 을 실행하고 결과를 모아 본다."""

from __future__ import annotations

import getpass
import sys
from pathlib import Path
from typing import Annotated

import typer

from . import output
from .config import Config, ConfigError, Server, load_config
from .runner import RunOptions, ServerResult, run_all
from .sql import load_statements
from .tunnel import set_prompted_password

app = typer.Typer(add_completion=False, no_args_is_help=True, help=__doc__)

ConfigOpt = Annotated[
    Path | None, typer.Option("--config", "-c", help="설정 파일 (기본: ./config.yaml → 툴 폴더 config.yaml)")
]
ServerOpt = Annotated[list[str] | None, typer.Option("--server", "-s", help="대상 서버 이름 (여러 번 지정 가능)")]
GroupOpt = Annotated[list[str] | None, typer.Option("--group", "-g", help="대상 그룹 (여러 번 지정 가능)")]
AllOpt = Annotated[bool, typer.Option("--all", "-a", help="설정된 모든 서버")]
OUTPUT_DIR = Path("output")  # -o 에 파일 이름만 줬을 때 저장할 폴더 (현재 폴더 기준)
JobsOpt = Annotated[int, typer.Option("--jobs", "-j", help="동시에 접속할 서버 수")]


def log(msg: str) -> None:
    typer.echo(msg, err=True)


_global_config: Path | None = None


@app.callback()
def _main(config: ConfigOpt = None) -> None:
    """eva-sql: YAML 에 등록한 MySQL 서버들에 .sql 을 실행하고 결과를 모아 본다."""
    global _global_config
    _global_config = config


def _load(config: Path | None) -> Config:
    try:
        # 하위 명령 뒤의 -c 가 우선, 없으면 명령 앞의 -c, 둘 다 없으면 기본 탐색
        return load_config(config or _global_config)
    except ConfigError as e:
        log(f"설정 오류: {e}")
        raise typer.Exit(2) from e


def _file_hint(name: str, config: Path | None) -> str:
    """파일 자리에 all / 서버 이름 / 그룹 이름을 잘못 쓴 경우 올바른 옵션을 알려준다."""
    if name == "all":
        return " (전체 서버는 서버 지정 없이 실행하거나 --all)"
    try:
        cfg = load_config(config or _global_config)
    except ConfigError:
        return ""
    if name in cfg.servers:
        return f" (서버를 고르려면 -s {name})"
    if any(name in s.groups for s in cfg.servers.values()):
        return f" (그룹을 고르려면 -g {name})"
    return ""


def _select(cfg: Config, servers: list[str], groups: list[str], use_all: bool, check: bool = True) -> list[Server]:
    try:
        targets = cfg.select(servers, groups, use_all, check)
    except ConfigError as e:
        log(f"오류: {e}")
        raise typer.Exit(2) from e
    if not targets:
        log("오류: 조건에 맞는 서버가 없습니다")
        raise typer.Exit(2)
    return targets


def _prompt_ssh_passwords(targets: list[Server]) -> None:
    """ask_password: true 인 ssh 호스트의 비밀번호를 실행 전에 한 번씩 입력받는다.

    ssh 항목은 항목마다, 서버에 직접 쓴 via 는 같은 계정끼리 한 번만 묻는다.
    """
    need: dict[str, list[str]] = {}  # prompt_id → 대상 호스트 설명
    for srv in targets:
        if not srv.via:
            continue
        for h in srv.via.password_chain():
            if h.ask_password and not h.password:
                need.setdefault(h.prompt_id, [])
                if h.destination not in need[h.prompt_id]:
                    need[h.prompt_id].append(h.destination)
    if not need:
        return
    try:
        open("/dev/tty").close()
    except OSError as e:
        # 터미널이 없으면 getpass 가 stdin 을 읽어 SQL 을 비밀번호로 먹을 수 있다
        log(
            f'오류: ask_password 인 ssh 가 있는데 터미널이 없습니다 ({", ".join(need)}). password: "${{환경변수}}" 를 쓰세요'
        )
        raise typer.Exit(2) from e
    for key, dests in need.items():
        where = dests[0] if len(dests) == 1 else f"{len(dests)}개 호스트 공통"
        try:
            # getpass 는 /dev/tty 에서 읽으므로 SQL 을 stdin 으로 넘겨도 된다
            pw = getpass.getpass(f"ssh {key} ({where}) 비밀번호: ", stream=sys.stderr)
        except (EOFError, KeyboardInterrupt) as e:
            log("\n취소했습니다")
            raise typer.Exit(130) from e
        set_prompted_password(key, pw)


def _parse_params(items: list[str]) -> dict[str, str] | None:
    params: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            log(f"오류: -p 는 key=value 형식이어야 합니다: {item}")
            raise typer.Exit(2)
        k, v = item.split("=", 1)
        params[k.strip()] = v
    return params or None


def _build_tables(results: list[ServerResult], n_statements: int, server_column: bool = True) -> list[output.Table]:
    """문장별로 서버 결과를 합친다 (맨 앞에 server 컬럼). 컬럼이 서로 다르면 서버별 표로 나눈다."""
    tables: list[output.Table] = []
    # description 이 하나라도 있으면 server 옆에 붙인다 (전부 비어 있으면 생략)
    with_desc = any(r.server.description for r in results)
    lead_cols = ["server", "description"] if with_desc else ["server"]

    def lead(srv: Server) -> list[str]:
        return [srv.name, srv.description] if with_desc else [srv.name]

    for idx in range(n_statements):
        per_server = [
            (r.server, r.results[idx])
            for r in results
            if idx < len(r.results) and r.results[idx].error is None and r.results[idx].columns is not None
        ]
        if not per_server:
            continue
        stmt = per_server[0][1].statement
        title = f"[{stmt.index}] {stmt.source}: {stmt.first_line}"
        column_sets = {tuple(sr.columns or []) for _, sr in per_server}
        if not server_column:
            # server 컬럼 없이 원래 결과 그대로 (서버가 여러 대면 행만 이어 붙임)
            if len(column_sets) == 1:
                rows = [list(row) for _, sr in per_server for row in sr.rows]
                tables.append(output.Table(title, list(per_server[0][1].columns or []), rows))
            else:
                for srv, sr in per_server:
                    tables.append(
                        output.Table(f"{title} @ {srv.name}", list(sr.columns or []), [list(r) for r in sr.rows])
                    )
        elif len(column_sets) == 1:
            cols = [*lead_cols, *per_server[0][1].columns]  # type: ignore[misc]
            rows = [[*lead(srv), *row] for srv, sr in per_server for row in sr.rows]
            tables.append(output.Table(title, cols, rows))
        else:
            for srv, sr in per_server:
                tables.append(
                    output.Table(
                        f"{title} @ {srv.name}",
                        [*lead_cols, *(sr.columns or [])],
                        [[*lead(srv), *row] for row in sr.rows],
                    )
                )
    return tables


def _report(results: list[ServerResult], n_statements: int, opts: RunOptions, verbose: bool) -> None:
    """서버/문장별 상태를 stderr 로 요약한다."""
    for r in results:
        if r.error:
            log(f"✗ {r.server.name}: {r.error}")
            continue
        for sr in r.results:
            st = sr.statement
            if sr.error:
                log(f"✗ {r.server.name} [{st.index}] {st.source}: {sr.error}")
                log(f"    SQL: {st.first_line}")
            elif verbose or sr.columns is None or sr.truncated:
                what = f"{len(sr.rows)} rows" if sr.columns is not None else f"{sr.rowcount} rows affected"
                more = f" (--max-rows {opts.max_rows} 에서 잘림)" if sr.truncated else ""
                log(f"✓ {r.server.name} [{st.index}] {what}{more}, {sr.elapsed * 1000:.0f}ms")
        skipped = n_statements - len(r.results)
        if skipped > 0:
            log(f"  {r.server.name}: 오류로 이후 {skipped}개 문장은 실행하지 않았습니다 (--continue 로 계속 실행)")
        if opts.write:
            log(f"  {r.server.name}: {'COMMIT' if r.committed else 'ROLLBACK'}")


def _write_tables(tables: list[output.Table], fmt: str, out: Path | None, show_titles: bool) -> None:
    if out is None:
        for i, t in enumerate(tables):
            if show_titles:
                if fmt == "table":
                    typer.echo(("\n" if i else "") + f"-- {t.title}")
                else:  # csv/json 은 stdout 을 그대로 파싱할 수 있게 제목은 stderr 로
                    log(f"-- {t.title}")
            typer.echo(output.render(t, fmt))
            if fmt == "table":
                typer.echo(f"({len(t.rows)} rows)")
        return

    # 파일 이름만 주면(-o result.csv) 현재 폴더를 어지르지 않게 output/ 아래에 저장한다
    if out.parent == Path("."):
        out = OUTPUT_DIR / out
    out.parent.mkdir(parents=True, exist_ok=True)
    for i, t in enumerate(tables, 1):
        path = out if len(tables) == 1 else out.with_name(f"{out.stem}_{i}{out.suffix}")
        path.write_text(output.render(t, fmt) + "\n", encoding="utf-8")
        log(f"→ {path} ({len(t.rows)} rows)  {t.title}")


@app.command("servers")
def cmd_servers(config: ConfigOpt = None) -> None:
    """설정된 서버 목록 (비밀번호는 표시하지 않음)."""
    cfg = _load(config)
    log(f"config: {cfg.path}")
    rows = [
        [s.name, s.address, s.route, ",".join(s.groups), "Y" if s.read_only else "", s.description]
        for s in cfg.servers.values()
    ]
    cols = ["name", "address", "route", "groups", "read_only", "description"]
    typer.echo(output.render_table(output.Table("servers", cols, rows)))


@app.command("ping")
def cmd_ping(
    servers: ServerOpt = None,
    groups: GroupOpt = None,
    use_all: AllOpt = False,
    jobs: JobsOpt = 8,
    config: ConfigOpt = None,
) -> None:
    """서버 접속 확인 (서버를 지정하지 않으면 전체)."""
    servers, groups = servers or [], groups or []
    cfg = _load(config)
    picked = _select(cfg, servers, groups, use_all or not (servers or groups), check=False)
    # 환경변수가 빠진 서버는 접속하지 않고 FAIL 로만 표시한다
    targets = [s for s in picked if not s.unresolved_env()]
    _prompt_ssh_passwords(targets)
    stmts = load_statements([], ["SELECT VERSION() AS version, DATABASE() AS db, CURRENT_USER() AS user, NOW() AS now"])
    results = {r.server.name: r for r in run_all(targets, stmts, RunOptions(), jobs)} if targets else {}
    rows, errors = [], []
    for srv in picked:
        if srv.name not in results:
            errors.append((srv.name, f"환경변수가 설정되지 않았습니다: {', '.join(srv.unresolved_env())}"))
            rows.append([srv.name, srv.description, srv.route, "SKIP", None, None, None])
            continue
        r = results[srv.name]
        if r.ok:
            sr = r.results[0]
            rows.append([srv.name, srv.description, srv.route, "OK", *sr.rows[0][:2], f"{r.connect_time * 1000:.0f}ms"])
        else:
            errors.append((r.server.name, r.error or r.results[0].error))
            rows.append([srv.name, srv.description, srv.route, "FAIL", None, None, None])
    cols = ["server", "description", "route", "status", "version", "db", "connect"]
    if not any(srv.description for srv in picked):
        cols.pop(1)
        rows = [row[:1] + row[2:] for row in rows]
    typer.echo(output.render_table(output.Table("ping", cols, rows)))
    for name, err in errors:
        log(f"✗ {name}: {err}")
    if errors:
        raise typer.Exit(1)


@app.command("run")
def cmd_run(
    files: Annotated[
        list[Path] | None, typer.Argument(help=".sql 파일 (여러 개 가능, - 는 stdin)", exists=False)
    ] = None,
    execute: Annotated[list[str] | None, typer.Option("--execute", "-e", help="파일 대신 SQL 문자열 직접 실행")] = None,
    servers: ServerOpt = None,
    groups: GroupOpt = None,
    use_all: AllOpt = False,
    params: Annotated[
        list[str] | None, typer.Option("--param", "-p", help="SQL 파라미터 key=value → SQL 안의 %(key)s 에 바인딩")
    ] = None,
    fmt: Annotated[str, typer.Option("--format", "-f", help=f"출력 형식: {', '.join(output.FORMATS)}")] = "table",
    out: Annotated[
        Path | None, typer.Option("--output", "-o", help="결과 파일 (결과셋이 여러 개면 이름_N.확장자)")
    ] = None,
    database: Annotated[str | None, typer.Option("--database", "-d", help="설정의 database 대신 사용할 DB")] = None,
    max_rows: Annotated[int, typer.Option("--max-rows", "-n", help="결과셋당 최대 행 수 (0 = 무제한)")] = 0,
    write: Annotated[bool, typer.Option("--write", help="데이터 변경 문장 허용 (기본은 읽기 전용)")] = False,
    commit: Annotated[
        bool, typer.Option("--commit", help="--write 와 함께: 실제로 COMMIT (없으면 실행 후 ROLLBACK)")
    ] = False,
    cont: Annotated[bool, typer.Option("--continue", help="문장 오류가 나도 다음 문장 계속 실행")] = False,
    jobs: JobsOpt = 8,
    server_column: Annotated[
        bool, typer.Option("--server-column/--no-server-column", help="결과 맨 앞에 server 컬럼 붙이기")
    ] = True,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="문장별 실행 결과/시간을 stderr 로 출력")] = False,
    config: ConfigOpt = None,
) -> None:
    """SQL 파일(또는 -e 문자열)을 선택한 서버들에 실행하고 결과를 출력한다."""
    servers, groups, execute, params = servers or [], groups or [], execute or [], params or []
    if fmt not in output.FORMATS:
        log(f"오류: --format 은 {', '.join(output.FORMATS)} 중 하나")
        raise typer.Exit(2)
    if commit and not write:
        log("오류: --commit 은 --write 와 함께 써야 합니다")
        raise typer.Exit(2)

    files = files or []
    if not files and not execute:
        if sys.stdin.isatty():
            log("오류: 실행할 .sql 파일이나 -e 'SQL' 을 지정하세요")
            raise typer.Exit(2)
        files = [Path("-")]
    for f in files:
        if str(f) != "-" and not f.is_file():
            log(f"오류: 파일이 없습니다: {f}{_file_hint(str(f), config)}")
            raise typer.Exit(2)

    cfg = _load(config)
    # -s / -g / --all 이 없으면 전체 서버. 단 --write 는 실수로 전체에 쓰지 않도록 대상을 명시해야 한다
    picked_nothing = not (servers or groups or use_all)
    if write and picked_nothing and len(cfg.servers) > 1:
        log("오류: --write 는 대상 서버를 명시해야 합니다: -s <이름>, -g <그룹>, 또는 --all")
        raise typer.Exit(2)
    targets = _select(cfg, servers, groups, use_all or picked_nothing)
    stmts = load_statements(files, execute)
    if not stmts:
        log("오류: 실행할 SQL 문장이 없습니다")
        raise typer.Exit(2)

    writes = [s for s in stmts if not s.is_read]
    if writes and not write:
        log("오류: 읽기 전용 모드에서 데이터 변경 가능 문장이 있습니다 (허용하려면 --write):")
        for s in writes:
            log(f"  [{s.index}] {s.source}: {s.first_line}")
        raise typer.Exit(2)
    if write:
        blocked = [s.name for s in targets if s.read_only]
        if blocked:
            log(f"오류: read_only 서버에는 --write 를 쓸 수 없습니다: {', '.join(blocked)}")
            raise typer.Exit(2)
        log(
            f"쓰기 모드: {'COMMIT 합니다' if commit else '실행 후 ROLLBACK 합니다 (반영하려면 --commit)'}"
            " — DDL(CREATE/ALTER/DROP 등)은 MySQL 이 즉시 커밋하므로 ROLLBACK 되지 않습니다"
        )

    opts = RunOptions(
        params=_parse_params(params),
        write=write,
        commit=commit,
        max_rows=max_rows,
        database=database,
        continue_on_error=cont,
    )
    _prompt_ssh_passwords(targets)
    log(f"{len(stmts)}개 문장 → {len(targets)}개 서버: {', '.join(s.name for s in targets)}")
    results = run_all(targets, stmts, opts, jobs)

    tables = _build_tables(results, len(stmts), server_column=server_column)
    show_titles = len(tables) > 1 or verbose
    _write_tables(tables, fmt, out, show_titles)
    _report(results, len(stmts), opts, verbose)

    failed = [r.server.name for r in results if not r.ok]
    if failed:
        log(f"실패: {', '.join(failed)}")
        raise typer.Exit(1)


def main() -> None:
    app()
