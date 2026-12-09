"""서버별 SQL 실행. 서버끼리는 병렬, 한 서버 안에서는 문장 순서대로 실행한다."""

from __future__ import annotations

import contextlib
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

import pymysql

from .config import Server
from .sql import Statement
from .tunnel import Tunnel, open_tunnel


@dataclass
class StatementResult:
    statement: Statement
    columns: list[str] | None = None  # None 이면 결과셋이 없는 문장 (UPDATE 등)
    rows: list[tuple[Any, ...]] = field(default_factory=list)
    rowcount: int = 0
    truncated: bool = False
    elapsed: float = 0.0
    error: str | None = None


@dataclass
class ServerResult:
    server: Server
    results: list[StatementResult] = field(default_factory=list)
    error: str | None = None  # 접속 실패 등 서버 단위 오류
    committed: bool = False
    connect_time: float = 0.0  # ssh 경유 시간 포함

    @property
    def ok(self) -> bool:
        return self.error is None and all(r.error is None for r in self.results)


@dataclass(frozen=True)
class RunOptions:
    params: dict[str, str] | None = None
    write: bool = False
    commit: bool = False
    max_rows: int = 0  # 0 = 무제한
    database: str | None = None
    continue_on_error: bool = False


class ConnectError(Exception):
    pass


def connect(server: Server, database: str | None = None) -> tuple[pymysql.connections.Connection, Tunnel | None]:
    """DB 에 접속한다. via 가 있으면 ssh 경유. 돌려받은 tunnel 은 연결을 닫은 뒤 close() 해야 한다."""
    conn = pymysql.Connection(
        host=server.host,
        port=server.port,
        user=server.user,
        password=server.password,
        database=database or server.database,
        charset=server.charset,
        connect_timeout=server.connect_timeout,
        read_timeout=server.read_timeout,
        write_timeout=server.read_timeout,
        autocommit=False,
        defer_connect=True,
    )
    if server.via is None:
        try:
            conn.connect()
        except Exception as e:
            raise ConnectError(f"접속 실패: {_error_text(e)}") from e
        return conn, None

    try:
        tunnel = open_tunnel(server.via, server.host, server.port, server.connect_timeout)
    except OSError as e:
        raise ConnectError(f"SSH 경유({server.via.name}) 실패: {e}") from e
    try:
        conn.connect(tunnel.sock)
    except Exception as e:
        # ssh 가 먼저 죽었으면(인증 실패, 점프 호스트에서 DB 에 못 붙음 등) 그 메시지가 진짜 원인이다
        reason = tunnel.failure_reason(timeout=0.5)
        tunnel.close()
        if reason:
            raise ConnectError(f"SSH 경유({server.via.name}) 실패: {reason}") from e
        raise ConnectError(f"접속 실패 (ssh {server.via.name} 경유): {_error_text(e)}") from e
    return conn, tunnel


def _error_text(e: Exception) -> str:
    if isinstance(e, pymysql.MySQLError) and len(e.args) >= 2:
        return f"({e.args[0]}) {e.args[1]}"
    return f"{type(e).__name__}: {e}"


def run_on_server(server: Server, statements: list[Statement], opts: RunOptions) -> ServerResult:
    result = ServerResult(server=server)
    t0 = time.perf_counter()
    try:
        conn, tunnel = connect(server, opts.database)
    except ConnectError as e:
        result.error = str(e)
        return result
    finally:
        result.connect_time = time.perf_counter() - t0

    try:
        with conn.cursor() as cur:
            if not opts.write:
                # 문장 판별을 통과하더라도 서버 쪽에서 한 번 더 막는다
                cur.execute("SET SESSION TRANSACTION READ ONLY")
            for stmt in statements:
                sr = StatementResult(statement=stmt)
                result.results.append(sr)
                t0 = time.perf_counter()
                try:
                    # 파라미터가 없으면 args=None 으로 넘겨 SQL 안의 % 가 포맷 문자로 해석되지 않게 한다
                    args = opts.params if opts.params and "%(" in stmt.sql else None
                    sr.rowcount = cur.execute(stmt.sql, args)
                    if cur.description is not None:
                        sr.columns = [d[0] for d in cur.description]
                        if opts.max_rows > 0:
                            sr.rows = list(cur.fetchmany(opts.max_rows))
                            sr.truncated = cur.fetchone() is not None
                            while cur.fetchmany(1000):  # 남은 행은 버린다
                                pass
                        else:
                            sr.rows = list(cur.fetchall())
                    # 한 문장에서 결과셋이 여러 개 나오는 경우(CALL 등)는 첫 번째만 쓴다
                    while cur.nextset():
                        pass
                except Exception as e:  # noqa: BLE001
                    sr.error = _error_text(e)
                finally:
                    sr.elapsed = time.perf_counter() - t0
                if sr.error and not opts.continue_on_error:
                    break

            if opts.write and opts.commit and result.ok:
                conn.commit()
                result.committed = True
            else:
                conn.rollback()
    except Exception as e:  # noqa: BLE001
        result.error = _error_text(e)
    finally:
        # ssh 가 이미 끊겼으면 QUIT 전송이 실패할 수 있다
        with contextlib.suppress(Exception):
            conn.close()
        if tunnel:
            tunnel.close()
    return result


def run_all(servers: list[Server], statements: list[Statement], opts: RunOptions, jobs: int) -> list[ServerResult]:
    with ThreadPoolExecutor(max_workers=max(1, min(jobs, len(servers)))) as pool:
        futures = [pool.submit(run_on_server, s, statements, opts) for s in servers]
        return [f.result() for f in futures]  # 설정 파일 순서 유지
