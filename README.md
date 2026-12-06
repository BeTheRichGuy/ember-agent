# ember-agent

[Claude Agent SDK](https://docs.claude.com/en/api/agent-sdk/overview) 위에서 **Claude Code CLI처럼** 쓰는 터미널 코딩 에이전트예요.
요금은 Claude 구독이 아니라 **Anthropic Console의 API 키(크레딧)** 로 나가요.

- Claude Code에 설정해 둔 스킬, 플러그인, 슬래시 명령, MCP 서버, 훅, `CLAUDE.md`를 그대로 불러와요
- 일의 무게에 맞춰 서브에이전트(light / worker / deep)를 골라 맡겨요
- **자율 모드**: 할 일을 스스로 찾아 구현 → 확인 → 로컬 커밋까지 여러 번 이어서 해요
- 비용 표시, 실행당 예산 한도, 위험한 명령 차단

> English guide is [below](#english).

> 이 프로젝트는 Anthropic의 공식 제품이 아니에요. Claude Agent SDK를 쓰는 개인 도구예요.

---

## 설치

필요한 것: Python 3.10 이상, Anthropic Console API 키.

```powershell
pip install git+https://github.com/BeTheRichGuy/ember-agent
ember-agent setup      # API 키 붙여넣기 (OS 키 저장소에 암호화돼 저장)
ember-agent doctor     # 설치 점검
```

- 키는 Windows 자격 증명 관리자, macOS 키체인, Linux Secret Service 같은 OS 키 저장소에 들어가요. 파일에 평문으로 남지 않아요.
- 환경 변수 `ANTHROPIC_API_KEY`가 있으면 그걸 먼저 써요.
- 키는 ember-agent 프로세스 안에서만 쓰고, 전역 환경 변수로 바꾸지 않아요.

## 빠른 시작

```powershell
cd 내프로젝트
ember-agent                  # 대화 시작 (기본 모델 sonnet)
ember-agent -c               # 지난 대화 이어서
ember-agent --test           # 아주 짧은 요청 1번 (과금 확인용, 1센트 미만)
```

처음 쓸 때는 `--test`를 돌린 뒤 몇 분 지나 Console의 Billing / Usage에서 어느 크레딧이 줄었는지 확인하세요.

## 사용법

### 대화

입력창에 할 일을 적으면 돼요. 에이전트가 파일을 읽고 고치고 명령을 실행해요.

| 키 | 하는 일 |
|---|---|
| Enter | 보내기 |
| Alt+Enter | 줄바꿈 (줄 끝에 `\`를 붙여도 돼요) |
| ↑ ↓ | 지난 입력 불러오기 |
| Tab | 슬래시 명령·스킬 자동완성 |
| Shift+Tab | 권한 모드 바꾸기 |
| Ctrl+C | 답변 중이면 그 답변만 멈춤, 입력창이면 종료 |

화면 아래 상태줄에 모델, 권한 모드, 문맥 사용량, 이번 실행 비용이 보여요.

### 명령

| 명령 | 하는 일 |
|---|---|
| `/help` | 도움말 |
| `/model opus` | 모델 바꾸기 (opus, sonnet, haiku) |
| `/mode 계획` | 권한 모드 바꾸기 (묻기 / 수정허락 / 계획 / 자동) |
| `/auto 3 목표` | 자율 모드 3회 |
| `/resume` | 지난 대화 골라 이어가기 |
| `/new` `/clear` | 새 대화 |
| `/context` | 문맥 사용량 |
| `/mcp` | MCP 서버 상태 |
| `/cost` | 비용 (이번 실행 / 지금까지 / 크레딧 남은 추정) |
| `/skills 검색어` | 스킬 찾기 |
| `/tasks` | 돌고 있는 서브에이전트·백그라운드 작업과 마지막 소식 시각 |
| `/stop 2` | `/tasks`의 2번 작업 멈추기 |
| `/exit` | 끝내기 |
| `/compact`, `/init`, `/스킬이름` … | Claude Code 슬래시 명령·스킬로 그대로 전달 |
| `!git status` | 셸 명령을 바로 실행하고, 결과를 다음 질문에 붙여 보냄 |

### 권한 모드

| 모드 | 파일 수정 | 명령 실행 |
|---|---|---|
| 묻기 | 물어봄 | 물어봄 |
| 수정허락 (기본) | 바로 함 | 물어봄 |
| 계획 | 안 함. 계획을 보여 주고 승인받음 | 안 함 |
| 자동 | 바로 함 | 바로 함 |

명령을 물어볼 때 `y`는 이번만, `a`는 이 도구를 계속 허락, `n`은 거절이에요. 다른 글을 적으면 거절하면서 그 말을 에이전트에게 전해요.

다음 명령은 **어떤 모드에서든 막혀 있어요**: `git push`, `git reset --hard`, `git clean`, `git rebase`, `branch -D`, `--no-verify`, `rm -r`, `Remove-Item -Recurse`, `stash drop/clear` 등.

### 서브에이전트

에이전트가 일의 무게를 보고 알아서 골라요. 모델과 effort는 설정에서 바꿀 수 있어요.

| 이름 | 기본 모델 · effort | 맡는 일 |
|---|---|---|
| light | haiku · low | 파일 찾기, 조회, 반복 점검 (읽기만) |
| worker | sonnet · medium | 일반 구현, 테스트, 리서치 정리 |
| deep | opus · high | 기획, 설계, 어려운 디버깅 |

### 작업 상태와 멈춤 감지

서브에이전트나 백그라운드 명령이 돌면 화면에 `▶ 작업 시작`, `■ 작업 끝`이 나오고, 아래 상태줄에 `작업 N개 (가장 조용한 것 X분)`이 보여요. 입력을 기다리는 동안에도 결과를 계속 받아요.

- 작업이 `warn_min`(기본 5분) 동안 아무 소식이 없으면 한 번 알려 줘요.
- `abort_min`(기본 20분) 동안 없으면 그 작업을 자동으로 멈춰요 (`auto_abort`).
- 앞에서 바로 도는 셸 명령은 `tool_timeout_min`(기본 10분)을 넘지 못해요.
- `serial_commands`에 적은 패턴(정규식)에 맞는 명령은 한 번에 하나만 돌아요. Unity 테스트처럼 같은 잠금 파일을 쓰는 무거운 명령에 쓰세요.

### 자율 모드

```powershell
ember-agent --auto 5 --budget 10
ember-agent --auto 3 --goal "로그인 화면 버그 정리"
```

대화 중에는 `/auto 3 목표`로 시작해요. 한 번 돌 때마다 이렇게 해요.

1. 인계 문서(`handoff_file`)나 README, TODO를 보고 다음 할 일을 하나 골라요
2. 구현하고, 테스트나 빌드로 확인하고, **로컬 커밋**까지 해요 (push는 하지 않아요)
3. 인계 문서에 한 일과 다음 할 일을 남겨요
4. 마지막 줄에 `[계속]` 또는 `[멈춤] 이유`를 써요

이럴 때 멈춰요.
- 정한 횟수를 다 했을 때
- `--budget`을 다 썼을 때
- 에이전트가 사람 판단이 필요하다고 할 때
- Ctrl+C를 눌렀을 때
- 크레딧 남은 추정액이 `reserve` 아래로 내려갔을 때

진행 기록은 `~/.ember-agent/logs/`에 남아요.

### 비용

- 답변마다 그 답변 비용, 지금까지 쓴 금액, 크레딧 남은 추정액(설정했을 때)이 나와요.
- `--budget`(기본 $5)은 한 번 실행에서 쓸 수 있는 최대 금액이에요. 넘으면 멈춰요.
- 스킬과 플러그인을 많이 깔아 두었다면 대화를 시작할 때마다 기본 문맥이 커요. 이 부분은 캐시돼서 두 번째 질문부터는 싸져요. 스킬이 필요 없는 일은 `--lite`로 돌리면 더 싸요.
- 크레딧 남은 추정액은 ember-agent로 쓴 금액만 빼서 계산해요. 정확한 값은 Console에서 확인하세요.

## 설정

`~/.ember-agent/config.json` (`ember-agent config`로 위치 확인). 모든 값은 선택이에요. 예시는 [config.example.json](config.example.json)에 있어요.

| 키 | 뜻 |
|---|---|
| `project` | 기본 작업 폴더. 비우면 실행한 폴더 (`-p`로 덮어씀) |
| `model` | 기본 모델 |
| `budget` | 실행당 최대 금액 (USD) |
| `mode` | 시작 권한 모드: `default` / `acceptEdits` / `plan` / `bypass` |
| `prompt_label` | 입력창 앞 글자 |
| `handoff_file` | 작업 인계 문서. 있으면 시작 전에 읽고, 자율 모드가 갱신해요 |
| `instructions` | 시스템 프롬프트에 덧붙일 말 |
| `credit.total` / `expires` / `reserve` | 크레딧 남은 추정용. `reserve` 아래면 자율 모드가 멈춰요 |
| `agents.light/worker/deep` | 서브에이전트별 `model`, `effort` |
| `watchdog.warn_min` / `abort_min` / `auto_abort` | 조용한 작업 알림·자동 중단 시간(분) |
| `watchdog.tool_timeout_min` | 앞에서 도는 셸 명령의 최대 시간(분) |
| `serial_commands` | 동시에 하나만 돌릴 명령 정규식 목록 |

`EMBER_AGENT_HOME` 환경 변수로 설정 폴더를 바꿀 수 있어요.

## Claude Code CLI와 다른 점

- 이미지 붙여넣기와 `/rewind`는 없어요.
- 답변을 멈출 때는 Esc 대신 Ctrl+C를 써요.
- 화면 글자는 한국어예요.

---

<a id="english"></a>

## English

**ember-agent** is a terminal coding agent that feels like the Claude Code CLI, built on the
[Claude Agent SDK](https://docs.claude.com/en/api/agent-sdk/overview). Usage is billed to your
**Anthropic Console API key**, not to a Claude subscription. *Not an official Anthropic product.*

**Features**
- Loads your Claude Code skills, plugins, slash commands, MCP servers, hooks and `CLAUDE.md`
- Picks subagents by task weight: `light` (haiku/low), `worker` (sonnet/medium), `deep` (opus/high)
- **Autonomous mode**: finds the next task by itself, implements it, verifies it and commits locally, round after round
- Cost display, per-run budget cap, and dangerous commands blocked (`git push`, `reset --hard`, recursive delete, …)

**Install**
```bash
pip install git+https://github.com/BeTheRichGuy/ember-agent
ember-agent setup     # stores your API key in the OS keyring
ember-agent doctor    # checks the install
```

**Use**
```bash
ember-agent                         # chat in the current folder (default model: sonnet)
ember-agent -c                      # continue the last conversation
ember-agent --auto 5 --budget 10    # autonomous mode, 5 rounds, $10 cap
ember-agent --lite                  # without ~/.claude skills/plugins (cheaper)
ember-agent --test                  # one tiny request to check where it is billed
```

Keys: Enter sends, Alt+Enter adds a newline, Tab completes slash commands, Shift+Tab cycles the
permission mode (ask → accept edits → plan → auto), Ctrl+C stops the current answer (or exits at the prompt).

Commands: `/help /model /mode /auto /resume /new /context /mcp /cost /skills /exit`. Any other
`/command` is passed to Claude Code (e.g. `/compact`). `!cmd` runs a shell command and attaches its
output to your next message.

Config lives in `~/.ember-agent/config.json`. See the table above and [config.example.json](config.example.json).
The UI text is Korean, and the agent replies in your language.

### Task status and stall detection (0.2)

Subagent and background-task events are shown live (`/tasks`, `/stop N`). Messages are read continuously, even while you are typing, so background work never blocks on an unread buffer. Silent tasks are reported after `watchdog.warn_min` and stopped after `watchdog.abort_min`. Foreground shell commands are capped at `watchdog.tool_timeout_min`, and commands matching `serial_commands` run one at a time.

## License

[MIT](LICENSE)
