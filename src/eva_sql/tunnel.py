"""SSH 점프 호스트 경유 접속.

로컬 포트를 열지 않고 `ssh -W <db_host>:<db_port> <jump>` (stdio 포워딩) 을 쓴다.
socketpair 의 한쪽은 ssh 의 stdin/stdout 에, 다른 한쪽은 pymysql 에 넘긴다.
시스템 ssh 를 그대로 쓰므로 ~/.ssh/config, ssh-agent, ProxyJump, known_hosts 가 모두 적용된다.

비밀번호 인증은 SSH_ASKPASS 로 처리한다. ssh 는 제어 터미널이 없고 DISPLAY 가 있으면 비밀번호를
SSH_ASKPASS 프로그램에 묻는다(OpenSSH 8.4+ 는 SSH_ASKPASS_REQUIRE=force 로도). 그 프로그램이
환경변수로 받은 비밀번호를 출력한다. 비밀번호는 명령줄 인자에 실리지 않는다.
"""

from __future__ import annotations

import atexit
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field

# ask_password: true 인 호스트에 대해 실행 시작 시 입력받은 비밀번호 (호스트 이름 → 비밀번호)
_prompted: dict[str, str] = {}

ASKPASS_SCRIPT = """\
import os, sys
prompt = sys.argv[1] if len(sys.argv) > 1 else ""
# 호스트 키 확인(yes/no)에는 비밀번호를 보내지 않는다: 'no' 로 거절해 known_hosts 문제로 실패시킨다
if "yes/no" in prompt:
    print("no")
    sys.exit(0)
i = 0
while (match := os.environ.get(f"EVA_SQL_SSH_MATCH_{i}")) is not None:
    # OpenSSH 프롬프트: "user@host's password: "
    if match and match in prompt:
        print(os.environ[f"EVA_SQL_SSH_PW_{i}"])
        sys.exit(0)
    i += 1
if "EVA_SQL_SSH_PW_DEFAULT" in os.environ:
    print(os.environ["EVA_SQL_SSH_PW_DEFAULT"])
    sys.exit(0)
sys.exit(1)
"""
_askpass_path: str | None = None
_askpass_lock = threading.Lock()


def _askpass() -> str:
    """askpass 헬퍼 스크립트를 임시 폴더(0700)에 한 번만 만든다."""
    global _askpass_path
    with _askpass_lock:
        if _askpass_path is None:
            d = tempfile.mkdtemp(prefix="eva-sql-askpass-")
            path = os.path.join(d, "askpass")
            with open(path, "w") as f:
                f.write(f"#!{sys.executable} -I\n{ASKPASS_SCRIPT}")
            os.chmod(path, 0o700)
            atexit.register(shutil.rmtree, d, True)
            _askpass_path = path
        return _askpass_path


def set_prompted_password(name: str, password: str) -> None:
    _prompted[name] = password


@dataclass(frozen=True)
class SshHost:
    name: str
    host: str  # 주소 또는 ~/.ssh/config 의 Host 별칭
    port: int | None = None
    user: str | None = None
    identity_file: str | None = None
    jump: str | None = None  # ssh -J 값 (앞단 점프 호스트, 쉼표로 여러 단계)
    options: tuple[tuple[str, str], ...] = ()
    command: str = "ssh"
    password: str | None = field(default=None, repr=False)
    ask_password: bool = False  # true 면 실행 시작 시 한 번 입력받는다
    jump_hosts: tuple[SshHost, ...] = ()  # jump 에 쓴 ssh 항목들 (각자 비밀번호를 가질 수 있음)
    missing_env: tuple[str, ...] = ()
    prompt_key: str = ""  # ask_password 를 묻는 단위 (같은 키끼리 한 번만). 비면 name

    @property
    def prompt_id(self) -> str:
        return self.prompt_key or self.name

    def secret(self) -> str | None:
        return self.password or _prompted.get(self.prompt_id)

    def password_chain(self) -> list[SshHost]:
        """비밀번호가 필요한 호스트들 (점프 호스트 포함)."""
        return [h for h in (*self.jump_hosts, self) if h.password or h.ask_password]

    @property
    def destination(self) -> str:
        """ssh -J 에 넘길 수 있는 user@host:port 형태."""
        dest = f"{self.user}@{self.host}" if self.user else self.host
        return f"{dest}:{self.port}" if self.port else dest

    def describe(self) -> str:
        chain = f"{self.jump} → " if self.jump else ""
        return f"{chain}{self.destination}"


@dataclass
class Tunnel:
    """ssh 프로세스 하나 = DB 연결 하나."""

    sock: socket.socket
    proc: subprocess.Popen[bytes]
    via: SshHost
    _stderr: list[bytes] = field(default_factory=list)
    _reader: threading.Thread | None = None

    def stderr_text(self) -> str:
        if self._reader:
            self._reader.join(timeout=1)
        lines = b"".join(self._stderr).decode("utf-8", "replace").strip().splitlines()
        return " / ".join(line.strip() for line in lines[-3:] if line.strip())

    def failure_reason(self, timeout: float = 3.0) -> str | None:
        """ssh 가 실패로 끝났으면 그 이유를, 아니면 None 을 돌려준다.

        MySQL 이 먼저 연결을 끊으면(인증 실패 등) ssh 는 코드 0 으로 정상 종료하므로 ssh 탓이 아니다.
        """
        try:
            code = self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        if code == 0:
            return None
        msg = self.stderr_text() or "(메시지 없음)"
        return f"ssh 종료 코드 {code}: {msg}"

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass
        # stdin 이 닫히면 ssh 는 스스로 끝난다. 안 끝나면 정리한다.
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def _ssh_args(
    h: SshHost, forward: str, connect_timeout: int, use_password: bool, proxy_command: str | None
) -> list[str]:
    """한 단계(ssh -W forward h)의 명령줄."""
    if use_password:
        # 비밀번호는 askpass 가 답한다. 틀렸을 때 재시도하며 멈추지 않도록 1회만.
        auth = ["-o", "BatchMode=no", "-o", "NumberOfPasswordPrompts=1"]
    else:
        auth = ["-o", "BatchMode=yes"]  # 프롬프트로 멈추지 않게 (키 또는 ssh-agent 필요)
    cmd = shlex.split(h.command) + [
        "-W",
        forward,
        *auth,
        "-o",
        f"ConnectTimeout={connect_timeout}",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ServerAliveInterval=30",
    ]
    if h.port:
        cmd += ["-p", str(h.port)]
    if h.user:
        cmd += ["-l", h.user]
    if h.identity_file:
        cmd += ["-i", os.path.expanduser(h.identity_file)]
    if proxy_command:
        cmd += ["-o", f"ProxyCommand={proxy_command}"]
    elif h.jump:
        cmd += ["-J", h.jump]
    for k, v in h.options:
        cmd += ["-o", f"{k}={v}"]
    cmd.append(h.host)
    return cmd


def _escape_tokens(s: str) -> str:
    # ssh 는 ProxyCommand 안의 %h, %p 등을 치환한다. 리터럴 % 와 안쪽 단계의 %h:%p 는 %% 로 지켜야 한다.
    return s.replace("%", "%%")


def _proxy_command(chain: tuple[SshHost, ...], connect_timeout: int, use_password: bool) -> str | None:
    """점프 호스트 목록(바깥→안쪽)을 중첩 ProxyCommand 하나로 만든다.

    -J(ProxyJump) 는 점프 호스트용 ssh 에 명령줄 -o / -i 를 넘기지 않는다. 그래서 ssh 항목으로 등록한
    점프 호스트는 단계마다 자기 옵션(identity_file, options, 비밀번호 설정)으로 ssh 를 직접 띄운다.
    """
    if not chain:
        return None
    *outer, last = chain
    inner = _proxy_command(tuple(outer), connect_timeout, use_password)
    args = _ssh_args(last, "%h:%p", connect_timeout, use_password, inner)
    # 이 단계의 %h:%p 만 남기고 나머지 인자(안쪽 ProxyCommand 포함)의 % 는 한 겹 이스케이프한다.
    # 바깥 ssh 가 한 번 치환하면 안쪽 단계에는 원래 문자열이 그대로 전달된다.
    # ssh 는 ProxyCommand 를 sh -c 로 실행하므로 shlex 로 감싼다.
    return " ".join(shlex.quote(_escape_tokens(a)) if a != "%h:%p" else a for a in args)


def build_command(via: SshHost, db_host: str, db_port: int, connect_timeout: int) -> list[str]:
    use_password = bool(via.password_chain())
    # jump 가 전부 ssh 항목이면 단계별 ProxyCommand, 아니면(~/.ssh/config 별칭 등) -J 그대로
    jump_parts = [j for j in (via.jump or "").split(",") if j.strip()]
    proxy = None
    if via.jump_hosts and len(via.jump_hosts) == len(jump_parts):
        proxy = _proxy_command(via.jump_hosts, connect_timeout, use_password)
    return _ssh_args(via, f"{db_host}:{db_port}", connect_timeout, use_password, proxy)


def askpass_env(via: SshHost) -> dict[str, str] | None:
    chain = via.password_chain()
    if not chain:
        return None
    env = dict(os.environ)
    env.update(SSH_ASKPASS=_askpass(), SSH_ASKPASS_REQUIRE="force", DISPLAY=env.get("DISPLAY") or "eva-sql:0")
    for i, h in enumerate(chain):
        pw = h.secret()
        if pw is None:
            raise OSError(f"ssh {h.name}: 비밀번호가 없습니다 (password 또는 ask_password 확인)")
        # user 를 모르면(~/.ssh/config 에 위임) 호스트만으로 맞춘다
        env[f"EVA_SQL_SSH_MATCH_{i}"] = f"{h.user}@{h.host}'s password" if h.user else f"@{h.host}'s password"
        env[f"EVA_SQL_SSH_PW_{i}"] = pw
    # 별칭 등으로 프롬프트의 host 가 설정과 다를 때를 대비해 최종 호스트 비밀번호를 기본값으로
    if (pw := via.secret()) is not None:
        env["EVA_SQL_SSH_PW_DEFAULT"] = pw
    return env


def open_tunnel(via: SshHost, db_host: str, db_port: int, connect_timeout: int) -> Tunnel:
    ours, theirs = socket.socketpair()
    cmd = build_command(via, db_host, db_port, connect_timeout)
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=theirs.fileno(),
            stdout=theirs.fileno(),
            stderr=subprocess.PIPE,
            env=askpass_env(via),
            # 새 세션 = 제어 터미널 없음. Ctrl+C 가 ssh 에 직접 가지 않고(정리는 close() 가 함),
            # 비밀번호를 터미널 대신 SSH_ASKPASS 에 묻게 된다.
            start_new_session=True,
        )
    except FileNotFoundError as e:
        ours.close()
        raise OSError(f"ssh 실행 파일을 찾을 수 없습니다: {cmd[0]}") from e
    finally:
        theirs.close()

    tunnel = Tunnel(sock=ours, proc=proc, via=via)

    def drain() -> None:
        assert proc.stderr is not None
        for chunk in iter(lambda: proc.stderr.read(4096), b""):
            tunnel._stderr.append(chunk)

    tunnel._reader = threading.Thread(target=drain, daemon=True)
    tunnel._reader.start()
    return tunnel
