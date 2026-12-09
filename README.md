# eva-sql

YAML에 등록한 여러 MySQL 서버에 `.sql` 파일(또는 SQL 문자열)을 실행하고, 결과를 서버별로 모아서 보는 CLI입니다.

## 설치 / 설정

```bash
cd tools/eva-sql
uv sync
cp config.example.yaml config.yaml   # 서버 목록 작성 (config.yaml 은 gitignore 됨)
```

비밀번호는 `password: "${SITE_A_DB_PASSWORD}"`처럼 환경변수로 넘기세요. `${VAR:-기본값}` 형식도 쓸 수 있습니다.
설정 파일은 `-c`/`--config` > `$EVA_SQL_CONFIG` > `./config.yaml` > 툴 폴더의 `config.yaml` 순서로 찾습니다.
`-c`는 명령 앞뒤 어디에 써도 됩니다(`eva-sql -c site.yaml run q.sql -s a` 또는 `eva-sql run q.sql -s a -c site.yaml`).

## 사용법

```bash
uv run eva-sql servers                       # 등록된 서버 목록
uv run eva-sql ping                          # 전체 서버 접속 확인 (버전, DB, 지연 시간)

uv run eva-sql run queries/example.sql                   # 서버 지정이 없으면 전체 (--all 과 같음)
uv run eva-sql run queries/example.sql -s dev            # 서버 하나
uv run eva-sql run queries/example.sql -s dev -s local   # 여러 서버
uv run eva-sql run queries/example.sql -g prod           # 그룹
uv run eva-sql run queries/example.sql --all             # 전체
uv run eva-sql run -e "SELECT COUNT(*) FROM device" -g prod
cat q.sql | uv run eva-sql run -s dev                    # stdin
```

결과 맨 앞에는 항상 `server` 컬럼이 붙고(설정에 `description`이 있으면 그 옆에 `description`도), 서버가 여러 대면 문장별로 한 표로 합쳐집니다. 서버마다 컬럼이 다르면 서버별 표로 따로 나옵니다. 원래 결과만 필요하면 `--no-server-column`을 주세요.
서버끼리는 병렬로 실행되고(`-j`, 기본 8), 한 서버 안에서는 파일 순서대로 실행됩니다. 한 서버가 접속에 실패해도 나머지 서버는 계속 실행되며, 실패가 하나라도 있으면 exit code는 1입니다.

### 출력

| 옵션 | 설명 |
|---|---|
| `-f table` (기본) | 터미널 표. 한글 폭 정렬, 긴 값은 60자에서 자름 |
| `-f csv` / `-f tsv` | 헤더 포함 |
| `-f json` / `-f jsonl` | datetime은 ISO 8601, DECIMAL은 숫자 (정밀도가 깨질 때만 문자열) |
| `-o result.csv` | 파일로 저장. 파일 이름만 주면 `output/result.csv`에, 경로를 주면(`-o /tmp/r.csv`) 그곳에 저장. 결과셋이 여러 개면 `result_1.csv`, `result_2.csv`, ... |
| `-n 100` | 결과셋당 최대 행 수 |
| `-v` | 문장별 행 수와 실행 시간 |

데이터는 stdout으로, 진행 상황과 오류는 stderr로 나가므로 `-f csv > result.csv`처럼 리다이렉트해도 됩니다.

### 파라미터

SQL 안에 `%(이름)s`를 쓰고 `-p 이름=값`으로 넘기면 pymysql이 이스케이프해서 바인딩합니다.

```bash
uv run eva-sql run queries/example_params.sql -s dev -p schema=eva -p prefix=device
```

파라미터를 쓰는 문장 안의 리터럴 `%`는 `%%`로 써야 합니다(예: `LIKE 'abc%%'`). `%(`가 없는 문장은 그대로 실행되므로 `LIKE '50%'`를 그대로 써도 됩니다.

### 오류 처리

기본적으로 문장 하나가 실패하면 그 서버에서는 이후 문장을 실행하지 않습니다. `--continue`를 주면 계속 실행합니다.

## 읽기 전용이 기본값

기본 모드에서는 데이터를 바꿀 수 없습니다. 보호 장치는 두 겹입니다.

1. 실행 전에 문장을 분석합니다. `SELECT`, `WITH ... SELECT`, `SHOW`, `DESC`, `EXPLAIN`, `USE` 외의 문장이 있으면 접속하기 전에 거부합니다. `SELECT ... INTO OUTFILE`과 `SELECT ... FOR UPDATE`도 거부합니다.
2. 접속 직후 `SET SESSION TRANSACTION READ ONLY`를 실행합니다. 1단계를 통과한 쓰기도 MySQL이 막습니다(`1792 Cannot execute statement in a READ ONLY transaction`).

데이터를 바꿔야 할 때:

```bash
uv run eva-sql run fix.sql -s dev --write            # 실행한 뒤 ROLLBACK (영향받은 행 수만 확인)
uv run eva-sql run fix.sql -s dev --write --commit   # 실제로 반영
```

- 서버 하나에서 오류가 나면 그 서버는 ROLLBACK합니다. 서버 간에 원자성은 없습니다(A는 커밋, B는 롤백될 수 있음).
- `CREATE`/`ALTER`/`DROP`/`TRUNCATE` 같은 DDL은 MySQL이 바로 커밋하므로 `--commit`이 없어도 ROLLBACK되지 않습니다.
- `--write`는 전체 서버에 잘못 쓰는 일을 막기 위해 `-s`/`-g`/`--all`로 대상을 꼭 지정해야 합니다.
- 설정에서 `read_only: true`로 둔 서버(운영 서버 등)에는 `--write`를 쓸 수 없습니다.

## SSH 점프 호스트 경유

proxy 서버를 거쳐야 하는 DB는 서버 항목에 `via`를 줍니다.

```yaml
ssh:
  bastion: {host: 203.0.113.10, user: ubuntu, identity_file: ~/.ssh/id_ed25519}
  inner:   {host: 10.0.0.5, user: ops, jump: bastion}   # 두 단계: bastion → inner → DB

servers:
  site-a: {host: 10.0.1.10, via: bastion}   # host 는 점프 호스트에서 본 DB 주소
  site-c: {host: 10.0.3.10, via: inner}
  site-d: {host: 10.0.4.10, via: my-alias}  # ~/.ssh/config 의 Host 별칭을 그대로 써도 됨
```

- 연결마다 `ssh -W <DB host>:<port> <점프 호스트>`를 실행하고, 그 stdin/stdout을 MySQL 연결로 씁니다. 로컬 포트를 열지 않습니다.
- 시스템 `ssh`를 그대로 쓰므로 `~/.ssh/config`(ProxyJump, IdentityFile 등), ssh-agent, known_hosts가 모두 적용됩니다.
- 처음 접속하는 호스트라 known_hosts에 없으면 실패합니다(`Host key verification failed`). 먼저 `ssh bastion`으로 한 번 접속하거나 `options: {StrictHostKeyChecking: accept-new}`를 주세요.
### 비밀번호 인증

```yaml
ssh:
  bastion:
    host: 203.0.113.10
    user: ubuntu
    password: "${BASTION_SSH_PASSWORD}"   # 환경변수로
    # ask_password: true                  # 또는 실행할 때 입력 (호스트마다 한 번)
```

```bash
export BASTION_SSH_PASSWORD='...'       # 또는 ask_password: true 로 두고 실행 시 입력
uv run eva-sql ping -s site-a
```

- `sshpass` 없이 OpenSSH의 `SSH_ASKPASS`를 씁니다. ssh가 비밀번호를 물으면 eva-sql이 임시로 만든 헬퍼(권한 0700, 종료 시 삭제)가 환경변수로 받은 비밀번호를 돌려줍니다. 비밀번호는 명령줄 인자에 실리지 않아 `ps`에 보이지 않습니다.
- 틀린 비밀번호로 재시도하며 멈추지 않도록 1회만 시도합니다(`NumberOfPasswordPrompts=1`). 실패하면 `Permission denied`로 바로 끝납니다.
- 호스트 키 확인(yes/no) 질문에는 비밀번호를 보내지 않고 거절합니다.
- 다단계(`jump`)일 때 각 ssh 항목에 비밀번호를 따로 줄 수 있습니다. 프롬프트의 `user@host`로 어느 호스트의 비밀번호인지 구분합니다.
- `ask_password`는 터미널에서만 동작합니다(cron/CI 등에서는 오류). SQL을 stdin으로 넘겨도 비밀번호는 터미널에서 따로 받습니다.
- 키 인증 호스트(`password`/`ask_password` 없음)는 `BatchMode=yes`로 실행해 프롬프트에서 멈추지 않습니다.

### 서버가 많을 때: 공통 ssh 설정 + 서버별 IP

각 서버에 ssh로 들어가서 그 안의 MySQL에 붙는 구조라면 `defaults.via`에 공통 ssh 설정을 두고, 서버에는 IP만 씁니다(`config.prod.yaml` 참고).

```yaml
defaults:
  host: 127.0.0.1          # ssh 로 들어간 서버 자신에서 본 DB 주소
  port: 32060
  via:                     # 서버마다 via: {host: IP} 와 키 단위로 합쳐짐
    user: eva
    password: "${EVA_SSH_PASSWORD:-}"
    ask_password: true     # 환경변수가 없으면 실행 시 입력. 같은 계정(eva)은 한 번만 물음
    jump: proxy

ssh:
  proxy: {host: "${EVA_PROXY_HOST}", user: "${EVA_PROXY_USER}", ask_password: true}

servers:
  seocho:    {via: {host: 10.177.170.2}}
  chiller-a: {via: {host: 10.20.5.60, user: hp, password: "${HP_SSH_PASSWORD:-}"}}   # 계정만 다르게
  direct-1:  {via: {host: 10.0.0.9, jump: null}}                                     # 이 서버만 proxy 없이
```

- `jump`에 `ssh:` 항목 이름을 쓰면, 단계마다 그 항목의 설정(`identity_file`, `options`, 비밀번호)이 적용되도록 `ProxyCommand`로 연결합니다. `-J`는 점프 호스트에 명령줄 옵션을 넘기지 않기 때문입니다. `~/.ssh/config` 별칭이나 `user@host` 문자열은 `-J`로 그대로 넘깁니다.

### 그 밖에

- 경로 확인: `eva-sql servers`의 `route` 컬럼, `eva-sql ping`의 `connect` 시간(ssh 포함).
- 오류 구분: `SSH 경유(...) 실패: ssh 종료 코드 255: ...`는 ssh 문제(인증, 호스트 해석, 점프 호스트에서 DB로 가는 경로)이고, `접속 실패 (ssh ... 경유): (1045) ...`는 MySQL 문제입니다.
- 서버 여러 대가 같은 점프 호스트를 쓰면 연결마다 ssh 로그인이 일어납니다. 느리면 `~/.ssh/config`에 `ControlMaster auto` / `ControlPersist 5m`를 설정하면 재사용됩니다.

## 설정 키

`defaults`에 공통값을 두고 서버마다 덮어씁니다.

| 키 | 기본값 | 설명 |
|---|---|---|
| `host` | (필수) | |
| `port` | 3306 | |
| `user` / `password` | root / "" | |
| `database` | 없음 | `run -d <db>`로 덮어쓸 수 있음 |
| `charset` | utf8mb4 | |
| `connect_timeout` / `read_timeout` | 5 / 60 | 초 |
| `read_only` | false | true면 `--write` 거부 |
| `groups` | [] | `-g`로 선택 |
| `description` | "" | `servers` 목록에 표시 |
| `via` | 없음 | `ssh` 항목 이름, `~/.ssh/config` 별칭, 또는 `{host:, user:, ...}` 직접 지정. `defaults.via`가 dict면 서버의 dict와 합쳐짐 |

`ssh` 항목 키: `host`, `port`, `user`, `password`, `ask_password`, `identity_file`, `jump`, `options`, `command`

환경변수는 `${VAR}`, `${VAR:-기본값}`, `${VAR:기본값}`을 쓸 수 있습니다. 기본값 없는 변수가 비어 있으면 그 서버를 실행 대상으로 골랐을 때만 오류가 납니다(`ping` 전체 실행에서는 해당 서버만 `SKIP`).
