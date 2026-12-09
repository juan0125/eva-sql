"""YAML 설정 로드: DB 서버 목록."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from .tunnel import SshHost

# ${VAR}, ${VAR:-기본값}, ${VAR:기본값} (마지막은 :- 를 빠뜨리기 쉬워서 같은 뜻으로 받는다)
ENV_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-?([^}]*))?\}")
TOOL_DIR = Path(__file__).resolve().parents[2]

# 서버 항목에 쓸 수 있는 키와 기본값. defaults 블록으로 공통값을 덮어쓸 수 있다.
BUILTIN_DEFAULTS: dict[str, Any] = {
    "port": 3306,
    "user": "root",
    "password": "",
    "database": None,
    "charset": "utf8mb4",
    "connect_timeout": 5,
    "read_timeout": 60,
    "read_only": False,
    "groups": [],
    "description": "",
    "via": None,  # ssh 항목 이름, ~/.ssh/config 의 Host 별칭, 또는 {host:, user:, ...} 직접 지정
}

SSH_KEYS = {"host", "port", "user", "identity_file", "jump", "options", "command", "password", "ask_password"}


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Server:
    name: str
    host: str
    port: int = 3306
    user: str = "root"
    password: str = field(default="", repr=False)
    database: str | None = None
    charset: str = "utf8mb4"
    connect_timeout: int = 5
    read_timeout: int = 60
    read_only: bool = False
    groups: tuple[str, ...] = ()
    description: str = ""
    via: SshHost | None = None
    missing_env: tuple[str, ...] = ()  # 설정에 쓴 환경변수 중 없는 것 (이 서버를 쓸 때만 오류)

    def unresolved_env(self) -> list[str]:
        names = list(self.missing_env)
        if self.via:
            for h in (*self.via.jump_hosts, self.via):
                names += [n for n in h.missing_env if n not in names]
        return names

    @property
    def address(self) -> str:
        db = f"/{self.database}" if self.database else ""
        return f"{self.user}@{self.host}:{self.port}{db}"

    @property
    def route(self) -> str:
        return f"ssh {self.via.describe()}" if self.via else "direct"


@dataclass
class Config:
    path: Path
    servers: dict[str, Server]

    def select(self, names: list[str], groups: list[str], use_all: bool, check: bool = True) -> list[Server]:
        """-s / -g / --all 조합으로 대상 서버를 고른다 (설정 파일 순서 유지, 중복 제거).

        check=True 면 고른 서버에 필요한 환경변수가 없을 때 ConfigError.
        """
        picked = self._pick(names, groups, use_all)
        return self._check(picked) if check else picked

    def _pick(self, names: list[str], groups: list[str], use_all: bool) -> list[Server]:
        if use_all:
            return list(self.servers.values())
        if not names and not groups:
            if len(self.servers) == 1:
                return list(self.servers.values())
            raise ConfigError("대상 서버를 지정하세요: -s <이름>, -g <그룹>, 또는 --all")

        unknown = [n for n in names if n not in self.servers]
        if unknown:
            raise ConfigError(f"설정에 없는 서버: {', '.join(unknown)} (등록된 서버: {', '.join(self.servers)})")
        known_groups = {g for s in self.servers.values() for g in s.groups}
        unknown_groups = [g for g in groups if g not in known_groups]
        if unknown_groups:
            raise ConfigError(f"설정에 없는 그룹: {', '.join(unknown_groups)}")

        wanted = set(names)
        return [s for s in self.servers.values() if s.name in wanted or set(s.groups) & set(groups)]

    @staticmethod
    def _check(targets: list[Server]) -> list[Server]:
        problems = [f"{s.name}: {', '.join(s.unresolved_env())}" for s in targets if s.unresolved_env()]
        if problems:
            raise ConfigError("환경변수가 설정되지 않았습니다 → " + " / ".join(problems))
        return targets


def _expand_env(value: Any, missing: list[str]) -> Any:
    """${VAR} 치환. 없는 변수는 missing 에 모으고 빈 문자열로 둔다 (해당 서버를 쓸 때 오류로 처리)."""
    if isinstance(value, str):

        def repl(m: re.Match[str]) -> str:
            name, default = m.group(1), m.group(2)
            if name in os.environ:
                return os.environ[name]
            if default is not None:
                return default
            if name not in missing:
                missing.append(name)
            return ""

        return ENV_VAR.sub(repl, value)
    if isinstance(value, list):
        return [_expand_env(v, missing) for v in value]
    if isinstance(value, dict):
        return {k: _expand_env(v, missing) for k, v in value.items()}
    return value


def find_config(explicit: Path | None) -> Path:
    if explicit:
        if not explicit.is_file():
            raise ConfigError(f"설정 파일이 없습니다: {explicit}")
        return explicit
    candidates = []
    if env := os.environ.get("EVA_SQL_CONFIG"):
        candidates.append(Path(env))
    candidates += [Path.cwd() / "config.yaml", TOOL_DIR / "config.yaml"]
    for c in candidates:
        if c.is_file():
            return c
    raise ConfigError(
        "설정 파일을 찾지 못했습니다. config.example.yaml 을 config.yaml 로 복사하거나 "
        "--config / EVA_SQL_CONFIG 로 경로를 지정하세요."
    )


def _make_ssh_host(
    name: str, item: dict[str, Any], missing: list[str], default_command: str, where: str, prompt_key: str = ""
) -> SshHost:
    """환경변수 치환이 끝난 ssh 설정 dict 로 SshHost 를 만든다 (jump 연결 전)."""
    extra = set(item) - SSH_KEYS
    if extra:
        raise ConfigError(f"{where}: 알 수 없는 키 {sorted(extra)}")
    options = item.get("options") or {}
    if not isinstance(options, dict):
        raise ConfigError(f"{where}.options 는 key: value 형태여야 합니다")
    return SshHost(
        name=name,
        host=str(item.get("host") or name),  # host 를 생략하면 이름을 ~/.ssh/config 별칭으로 사용
        port=int(item["port"]) if item.get("port") else None,
        user=item.get("user") or None,
        identity_file=item.get("identity_file") or None,
        jump=item.get("jump") or None,
        options=tuple((str(k), str(v)) for k, v in options.items()),
        command=str(item.get("command") or default_command),
        password=str(item["password"]) if item.get("password") not in (None, "") else None,
        ask_password=bool(item.get("ask_password")),
        missing_env=tuple(missing),
        prompt_key=prompt_key,
    )


def _link_jump(h: SshHost, hosts: dict[str, SshHost]) -> SshHost:
    """jump 에 ssh 항목 이름을 쓰면 user@host:port 로 바꾸고, 그 항목(비밀번호 등)을 연결한다."""
    if not h.jump:
        return h
    names = [j.strip() for j in h.jump.split(",")]
    parts = [hosts[j].destination if j in hosts and j != h.name else j for j in names]
    jump_hosts = tuple(hosts[j] for j in names if j in hosts and j != h.name)
    return replace(h, jump=",".join(parts), jump_hosts=jump_hosts)


def _load_ssh_hosts(raw: Any, path: Path, default_command: str) -> dict[str, SshHost]:
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: ssh 는 이름: {{...}} 형태여야 합니다")
    hosts: dict[str, SshHost] = {}
    for name, item in raw.items():
        missing: list[str] = []
        item = _expand_env(item or {}, missing)
        hosts[str(name)] = _make_ssh_host(str(name), item, missing, default_command, f"ssh.{name}")
    return {name: _link_jump(h, hosts) for name, h in hosts.items()}


def _resolve_via(
    server: str, value: Any, missing: list[str], ssh_hosts: dict[str, SshHost], default_command: str
) -> SshHost | None:
    if not value:
        return None
    if isinstance(value, dict):
        # 서버 안에 직접 쓴 ssh 설정 (defaults.via 가 dict 면 이미 합쳐져 있음)
        if not value.get("host"):
            raise ConfigError(f"servers.{server}.via: host 가 필요합니다")
        # ask_password 를 공통으로 쓰면 같은 계정끼리는 비밀번호를 한 번만 묻는다
        prompt_key = f"계정 {value.get('user') or '(기본)'}"
        h = _make_ssh_host(server, value, missing, default_command, f"servers.{server}.via", prompt_key)
        return _link_jump(h, ssh_hosts)
    value = str(value)
    if value in ssh_hosts:
        return ssh_hosts[value]
    # 등록되지 않은 이름은 ~/.ssh/config 의 Host 별칭(또는 user@host)으로 보고 그대로 ssh 에 넘긴다
    return SshHost(name=value, host=value, command=default_command)


def _merge_via(default: Any, own: Any) -> Any:
    """defaults.via 와 서버의 via 가 둘 다 dict 면 키 단위로 합친다 (서버 값 우선, null 이면 그 키 제거)."""
    if isinstance(default, dict) and isinstance(own, dict):
        merged = {**default, **own}
        return {k: v for k, v in merged.items() if v is not None}
    return own


def load_config(explicit: Path | None = None) -> Config:
    path = find_config(explicit)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: YAML 파싱 실패: {e}") from e

    defaults = {**BUILTIN_DEFAULTS, **(raw.get("defaults") or {})}
    servers_raw = raw.get("servers") or {}
    if not isinstance(servers_raw, dict) or not servers_raw:
        raise ConfigError(f"{path}: servers 항목이 비어 있습니다")

    ssh_command = str(raw.get("ssh_command") or "ssh")
    ssh_hosts = _load_ssh_hosts(raw.get("ssh"), path, ssh_command)

    allowed = set(BUILTIN_DEFAULTS) | {"host"}
    servers: dict[str, Server] = {}
    for name, item in servers_raw.items():
        item = item or {}
        extra = set(item) - allowed
        if extra:
            raise ConfigError(f"servers.{name}: 알 수 없는 키 {sorted(extra)}")
        missing = []
        if "via" in item:
            item = {**item, "via": _merge_via(defaults.get("via"), item["via"])}
        merged = _expand_env({**defaults, **item}, missing)
        if not merged.get("host"):
            raise ConfigError(f"servers.{name}: host 가 필요합니다")
        groups = merged["groups"]
        if isinstance(groups, str):
            groups = [groups]
        servers[str(name)] = Server(
            name=str(name),
            host=str(merged["host"]),
            port=int(merged["port"]),
            user=str(merged["user"]),
            password=str(merged["password"] or ""),
            database=merged["database"] or None,
            charset=str(merged["charset"]),
            connect_timeout=int(merged["connect_timeout"]),
            read_timeout=int(merged["read_timeout"]),
            read_only=bool(merged["read_only"]),
            groups=tuple(str(g) for g in groups),
            description=str(merged["description"] or ""),
            via=_resolve_via(str(name), merged["via"], missing, ssh_hosts, ssh_command),
            missing_env=tuple(missing),
        )
    return Config(path=path, servers=servers)
