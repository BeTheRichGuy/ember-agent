"""ember-agent: Claude Agent SDK 위에서 Claude Code CLI 처럼 쓰는 터미널 에이전트.

API 키는 환경 변수 ANTHROPIC_API_KEY 또는 OS 키 저장소(keyring)에서 읽어
이 프로세스와 자식 프로세스에만 넣는다. 화면이나 파일에 쓰지 않는다.
"""
import argparse
import asyncio
import getpass
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from claude_agent_sdk import (
    AgentDefinition,
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TaskNotificationMessage,
    TaskProgressMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TextBlock,
    ToolUseBlock,
    list_sessions,
    query,
)
from prompt_toolkit import PromptSession
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.patch_stdout import patch_stdout

from . import __version__

HOME = Path(os.environ.get("EMBER_AGENT_HOME", Path.home() / ".ember-agent"))
CONFIG_FILE = HOME / "config.json"
SPEND_FILE = HOME / "spend.json"
HISTORY_FILE = HOME / "history.txt"
LOG_DIR = HOME / "logs"
KEYRING_SERVICE = "ember-agent"
KEYRING_USER = "anthropic_api_key"

DEFAULT_CONFIG = {
    "project": None,            # 작업 폴더. 비우면 실행한 폴더
    "model": "sonnet",
    "budget": 5.0,              # 한 번 실행에 쓸 최대 금액 (USD)
    "mode": "acceptEdits",      # 시작 권한 모드: default / acceptEdits / plan / bypass
    "prompt_label": "> ",       # 입력창 앞 글자
    "handoff_file": None,       # 작업 인계 문서 (예: docs/HANDOFF.md). 있으면 시작 전에 읽게 한다
    "instructions": "",         # 시스템 프롬프트에 덧붙일 말
    "credit": {"total": None, "expires": None, "reserve": 3.0},  # 크레딧 잔액 추정용 (선택)
    "agents": {
        "light": {"model": "haiku", "effort": "low"},
        "worker": {"model": "sonnet", "effort": "medium"},
        "deep": {"model": "opus", "effort": "high"},
    },
    # 멈춤 감지: 서브에이전트·답변이 warn_min 분 동안 소식이 없으면 경고, abort_min 분이면 중단
    "watchdog": {"warn_min": 5, "abort_min": 20, "auto_abort": True, "tool_timeout_min": 10},
    # 동시에 하나만 돌릴 셸 명령 (정규식). 예: Unity 배치 테스트 ["agent_tests\\.ps1", "-batchmode"]
    "serial_commands": [],
}


# ---------- 설정 ----------
def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_FILE.exists():
        user = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return cfg


def get_api_key():
    if os.environ.get("ANTHROPIC_API_KEY"):
        return os.environ["ANTHROPIC_API_KEY"]
    try:
        import keyring
        return keyring.get_password(KEYRING_SERVICE, KEYRING_USER)
    except Exception:
        return None


def cmd_setup():
    import keyring
    HOME.mkdir(parents=True, exist_ok=True)
    print("Anthropic Console 의 API 키를 붙여넣고 Enter (화면에 표시되지 않음).")
    print("Paste your Anthropic Console API key and press Enter (input hidden).")
    key = sys.stdin.readline().strip() if not sys.stdin.isatty() else getpass.getpass("> ").strip()
    if not key:
        print("빈 값이라 저장하지 않았습니다. / Nothing saved.")
        return 1
    keyring.set_password(KEYRING_SERVICE, KEYRING_USER, key)
    print(f"OS 키 저장소에 저장했습니다 ({keyring.get_keyring().__class__.__name__}). / Saved to OS keyring.")
    if not CONFIG_FILE.exists():
        CONFIG_FILE.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"설정 파일을 만들었습니다 / Config created: {CONFIG_FILE}")
    return 0


def cmd_doctor(cfg):
    ok = True

    def line(good, text):
        nonlocal ok
        ok = ok and good
        print(f"  {'OK ' if good else 'NG '} {text}")

    print(f"ember-agent {__version__}")
    line(sys.version_info >= (3, 10), f"Python {sys.version.split()[0]}")
    key = get_api_key()
    src = "환경 변수" if os.environ.get("ANTHROPIC_API_KEY") else "keyring"
    line(bool(key), f"API 키 ({src})" if key else "API 키 없음 → ember-agent setup")
    project = Path(cfg["project"] or os.getcwd())
    line(project.is_dir(), f"작업 폴더 {project}")
    if cfg.get("handoff_file"):
        line((project / cfg["handoff_file"]).exists(), f"인계 문서 {cfg['handoff_file']}")
    line(True, f"설정 파일 {CONFIG_FILE}" + ("" if CONFIG_FILE.exists() else " (없음, 기본값 사용)"))
    claude_dir = Path.home() / ".claude"
    line(True, f"Claude Code 설정 폴더 {claude_dir}" + ("" if claude_dir.exists() else " (없음: 스킬·플러그인 없이 동작)"))
    return 0 if ok else 1


# ---------- 상태 ----------
class State:
    def __init__(self):
        self.cfg = DEFAULT_CONFIG
        self.project = os.getcwd()
        self.model = "sonnet"
        self.mode = "acceptEdits"
        self.run_cost = 0.0
        self.session_cost = 0.0
        self.busy = False
        self.auto = False
        self.stop_auto = False
        self.streamed = False
        self.last_text = ""
        self.last_result = None
        self.skills = []
        self.slash = []
        self.ctx_pct = None
        self.pending_shell = []
        self.log = None
        self.client = None
        self.loop = None
        self.sdk_mode = None       # SDK 쪽에 마지막으로 반영된 권한 모드
        self.turn_done = None      # asyncio.Event: 지금 턴의 ResultMessage 가 오면 켜짐
        self.last_msg = time.time()  # 런타임에서 마지막으로 무엇이든 받은 시각
        self.tasks = {}            # task_id -> 서브에이전트·백그라운드 작업 상태
        self.serial_running = {}   # tool_use_id -> (정규식, 시작 시각, 명령) 동시 실행 제한 명령


class Task:
    def __init__(self, task_id, desc, kind, tool_use_id):
        self.id, self.desc, self.kind, self.tool_use_id = task_id, desc or "", kind or "", tool_use_id
        self.start = self.last = time.time()
        self.last_tool = ""
        self.status = "running"
        self.tokens = 0
        self.warned = False


S = State()

MODES = {"default": ("묻기", "default"), "acceptEdits": ("수정허락", "acceptEdits"),
         "plan": ("계획", "plan"), "bypass": ("자동", "acceptEdits")}
MODE_ORDER = ["default", "acceptEdits", "plan", "bypass"]
MODE_BY_NAME = {v[0]: k for k, v in MODES.items()} | {k: k for k in MODES}

READ_TOOLS = {"Read", "Glob", "Grep", "TodoWrite", "WebSearch", "WebFetch", "Skill",
              "Task", "Agent", "ToolSearch", "LS"}
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
ALWAYS = set()

# 어떤 모드에서도 실행하지 않는 명령
BLOCKED = [r"git\s+push", r"reset\s+--hard", r"git\s+clean", r"branch\s+-D", r"checkout\s+--\s",
           r"--no-verify", r"rm\s+-[a-z]*r", r"Remove-Item.*-Recurse", r"\brd\s+/s", r"\bdel\s+/s",
           r"\bformat\s+[a-z]:", r"stash\s+(drop|clear)", r"git\s+rebase"]


# ---------- 프롬프트 ----------
def guide():
    g = """
- 사용자가 쓰는 언어로 답하고 진행을 보고한다.
- 이 대화는 API 크레딧으로 과금된다. 파일은 필요한 부분만 읽고, 큰 파일 전체 읽기나 불필요한 검색을 피한다.
- 일의 무게에 맞춰 서브에이전트를 고른다 (Agent 도구):
  light  = 단순 조회·파일 찾기·반복 점검·로그 훑기
  worker = 일반 구현·리서치 요약·테스트 작성
  deep   = 기획·설계·어려운 디버깅 (비싸니 꼭 필요할 때만)
  가벼운 일은 직접 하거나 light 에 맡기고, 서로 독립인 일만 나눠 맡긴다. 최종 판단과 결과 검증은 직접 한다.
- 서브에이전트를 쓸 때는 어떤 에이전트에 무엇을 맡기는지 한 줄로 밝힌다.
- 서브에이전트·백그라운드 작업의 진행 상태는 ember-agent 가 자동으로 보여 준다. 하트비트·상태판 스크립트를 따로 만들지 않는다.
- 오래 걸리는 명령(빌드·테스트)은 끝나는 시간을 정해 돌리고, 같은 무거운 명령을 여러 에이전트가 동시에 돌리지 않게 나눈다.
"""
    if S.cfg.get("handoff_file"):
        g += f"- 작업을 시작하기 전에 {S.cfg['handoff_file']} 를 읽고 현재 상태와 규칙을 따른다.\n"
    if S.cfg.get("instructions"):
        g += S.cfg["instructions"].strip() + "\n"
    return g


def make_agents():
    a = S.cfg["agents"]
    return {
        "light": AgentDefinition(
            description="가벼운 일: 파일·코드 찾기, 단순 조회, 반복 점검, 로그 훑기, 짧은 요약. 싸고 빠르다.",
            prompt="맡은 조회·점검만 빠르게 하고 결과를 짧게 보고한다. 파일은 고치지 않는다.",
            tools=["Read", "Glob", "Grep", "WebSearch", "WebFetch"],
            model=a["light"]["model"], effort=a["light"]["effort"], background=False),
        "worker": AgentDefinition(
            description="일반 일: 기능 구현, 버그 수정, 테스트 작성, 리서치 정리. 기본 작업자.",
            prompt="맡은 일을 끝까지 하고 바꾼 파일과 확인한 내용을 보고한다. 범위 밖은 건드리지 않는다.",
            model=a["worker"]["model"], effort=a["worker"]["effort"], background=False),
        "deep": AgentDefinition(
            description="어려운 일: 기획·설계, 원인이 안 잡히는 디버깅, 큰 구조 결정. 비싸니 꼭 필요할 때만.",
            prompt="깊게 생각해서 근거와 함께 결론을 보고한다. 선택지가 있으면 추천안을 하나 고른다.",
            model=a["deep"]["model"], effort=a["deep"]["effort"], background=False),
    }


def auto_first(goal):
    src = S.cfg.get("handoff_file") or "README, TODO, 이슈 목록 같은 프로젝트 문서"
    g = f"\n   이번 목표: {goal}" if goal else ""
    note = S.cfg.get("handoff_file") or "마지막 보고"
    return f"""[자율 모드] 사람은 자리에 없다. 스스로 다음 할 일을 찾아 진행한다.
1. {src} 와 남은 작업 목록을 보고 가장 가치 있는 다음 일 하나를 고른다.{g}
2. 그 한 덩어리를 끝까지 한다: 구현 → 테스트·빌드로 확인 → 로컬 커밋 (push 는 하지 않는다).
3. {note} 에 한 일과 다음 할 일을 남긴다.
4. 사람에게 묻지 않는다. 사람의 판단이 꼭 필요하면 거기서 멈춘다.
마지막 줄은 반드시 둘 중 하나: `[계속]` 또는 `[멈춤] 이유`"""


AUTO_NEXT = "좋아. 같은 방식으로 다음 할 일 하나를 골라 진행해. 마지막 줄은 `[계속]` 또는 `[멈춤] 이유`."

LOCAL_COMMANDS = {
    "/help": "도움말",
    "/cost": "비용 (이번 실행 / 전체 / 크레딧 남은 추정)",
    "/context": "문맥 사용량",
    "/mcp": "MCP 서버 상태",
    "/model": "모델 바꾸기: /model opus|sonnet|haiku",
    "/mode": "권한 모드: /mode 묻기|수정허락|계획|자동 (Shift+Tab 으로도 바뀜)",
    "/budget": "이번 실행 예산 보기",
    "/auto": "자율 모드: /auto [횟수] [목표]",
    "/tasks": "서브에이전트·백그라운드 작업 상태",
    "/stop": "작업 멈추기: /stop 번호 (번호는 /tasks 에서)",
    "/resume": "지난 대화 골라 이어가기",
    "/new": "새 대화 (=/clear)",
    "/clear": "새 대화",
    "/skills": "스킬 찾기: /skills 검색어",
    "/exit": "끝내기",
}

HELP = "\n".join(f"  {k:<10} {v}" for k, v in LOCAL_COMMANDS.items()) + """
  그 밖의 /명령  Claude Code 슬래시 명령·스킬로 그대로 보냄 (/compact, /init … Tab 으로 자동완성)
  !명령         셸 명령을 직접 실행하고 결과를 다음 질문에 붙여 보냄
키: Enter 보내기 · Alt+Enter 줄바꿈 · ↑↓ 입력 기록 · Tab 자동완성 · Shift+Tab 권한 모드 바꾸기
    답변 중 Ctrl+C 는 그 답변(자율 모드 포함)만 멈춤 · 입력창에서 Ctrl+C/Ctrl+D 는 종료"""


# ---------- 비용 ----------
def load_spend():
    try:
        return json.loads(SPEND_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {"total": 0.0}


def add_spend(delta):
    data = load_spend()
    data["total"] = data.get("total", 0.0) + delta
    data["updated"] = datetime.now().isoformat(timespec="seconds")
    HOME.mkdir(parents=True, exist_ok=True)
    SPEND_FILE.write_text(json.dumps(data), encoding="utf-8")


def credit_left():
    total = S.cfg["credit"].get("total")
    return None if total is None else total - load_spend()["total"]


def cost_line():
    s = f"이번 실행 ${S.run_cost:.3f} · 지금까지 ${load_spend()['total']:.2f}"
    left = credit_left()
    if left is not None:
        exp = S.cfg["credit"].get("expires")
        s += f" · 크레딧 남은 추정 ${left:.2f}" + (f" (만료 {exp})" if exp else "")
    return s


def say(text="", end="\n"):
    print(text, end=end, flush=True)
    if S.log:
        S.log.write(re.sub(r"\033\[[0-9;]*m", "", text) + end)
        S.log.flush()


# ---------- 입력창 ----------
class SlashCompleter(Completer):
    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if not text.startswith("/") or " " in text:
            return
        seen = set()
        for name, desc in LOCAL_COMMANDS.items():
            if name.startswith(text):
                seen.add(name)
                yield Completion(name, -len(text), display_meta=desc)
        for name in S.slash:
            cmd = "/" + name
            if cmd.startswith(text) and cmd not in seen:
                yield Completion(cmd, -len(text))


kb = KeyBindings()


@kb.add("s-tab")
def _(event):
    S.mode = MODE_ORDER[(MODE_ORDER.index(S.mode) + 1) % len(MODE_ORDER)]


@kb.add("escape", "enter")
def _(event):
    event.current_buffer.insert_text("\n")


def toolbar():
    ctx = f" · 문맥 {S.ctx_pct:.0f}%" if S.ctx_pct is not None else ""
    left = credit_left()
    cr = f" · 크레딧 ~${left:.2f}" if left is not None else ""
    run = [t for t in S.tasks.values() if t.status == "running"]
    tk = ""
    if run:
        quiet = max(time.time() - t.last for t in run)
        tk = f" · 작업 {len(run)}개 (가장 조용한 것 {fmt_age(quiet)}, /tasks)"
    busy = " · 답변 중" if S.busy else ""
    return f" {S.model} · 모드 {MODES[S.mode][0]} (Shift+Tab){busy}{tk}{ctx} · 이번 실행 ${S.run_cost:.2f}{cr}"


def fmt_age(sec):
    sec = int(sec)
    return f"{sec}초" if sec < 60 else f"{sec // 60}분" if sec < 3600 else f"{sec // 3600}시간 {sec % 3600 // 60}분"


SESSION = None
ASK = None


def make_prompts():
    global SESSION, ASK
    HOME.mkdir(parents=True, exist_ok=True)
    SESSION = PromptSession(history=FileHistory(str(HISTORY_FILE)), completer=SlashCompleter(),
                            complete_while_typing=True, key_bindings=kb, bottom_toolbar=toolbar)
    ASK = PromptSession()


async def ask_line(prompt):
    return (await ASK.prompt_async(prompt)).strip()


# ---------- 권한 ----------
async def ask_permission(tool_name, tool_input, context):
    cmd = str(tool_input.get("command", ""))
    if cmd and any(re.search(p, cmd, re.I) for p in BLOCKED):
        say(f"\033[31m[차단] {cmd[:200]}\033[0m")
        return PermissionResultDeny(message="이 명령은 ember-agent 가 막아 둔 위험 명령입니다(push·강제 삭제·되돌리기 등). 다른 방법을 쓰거나 사람에게 넘기세요.")

    if tool_name == "ExitPlanMode":
        if S.auto:
            return PermissionResultAllow()
        say(f"\n\033[35m[계획 승인]\033[0m\n{tool_input.get('plan', '')}\n")
        ans = await ask_line("  이 계획대로 진행할까요? (y 진행 / 그 밖의 글 = 고칠 점) > ")
        if ans.lower() in ("y", "yes", "ㅛ"):
            S.mode = "acceptEdits"
            return PermissionResultAllow()
        return PermissionResultDeny(message=f"계획을 고쳐 주세요: {ans or '사용자가 승인하지 않음'}")

    if tool_name == "AskUserQuestion":
        if S.auto:
            return PermissionResultDeny(message="자율 모드라 사람이 없습니다. 판단이 필요하면 `[멈춤] 이유` 로 끝내세요.")
        for q in tool_input.get("questions", []):
            say(f"\n\033[35m[질문] {q.get('question', '')}\033[0m")
            for n, o in enumerate(q.get("options", []), 1):
                say(f"  {n}. {o.get('label', '')} - {o.get('description', '')}")
        ans = await ask_line("  답 (번호나 글) > ")
        return PermissionResultDeny(message=f"질문 창 대신 사용자가 터미널에서 답함: {ans}")

    # 포그라운드 셸 명령은 끝나는 시간을 정해 둔다 (멈춘 명령이 턴 전체를 붙잡지 않게)
    upd = None
    if tool_name in ("Bash", "PowerShell") and not tool_input.get("run_in_background"):
        cap = int(S.cfg["watchdog"].get("tool_timeout_min", 10) * 60000)
        if not tool_input.get("timeout") or tool_input["timeout"] > cap:
            upd = {**tool_input, "timeout": cap}
    allow = PermissionResultAllow(updated_input=upd)

    if tool_name in READ_TOOLS or tool_name in ALWAYS:
        return allow
    if tool_name in EDIT_TOOLS and S.mode in ("acceptEdits", "bypass"):
        return allow
    if S.auto or S.mode == "bypass":
        return allow

    detail = cmd or tool_input.get("file_path") or tool_input.get("description") or str(tool_input)[:300]
    say(f"\n\033[33m[허락 필요] {tool_name}: {detail}\033[0m")
    ans = await ask_line("  실행할까요? (y 이번만 / a 이 도구 계속 허락 / n 거절, 또는 하고 싶은 말) > ")
    if ans.lower() == "a":
        ALWAYS.add(tool_name)
        return allow
    if ans.lower() in ("y", "yes", "ㅛ", ""):
        return allow
    msg = "사용자가 거절했습니다." if ans.lower() in ("n", "no", "ㅜ") else f"사용자가 거절하며 말함: {ans}"
    return PermissionResultDeny(message=msg)


# ---------- 훅: 권한 설정과 무관하게 항상 적용 ----------
def _deny(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": "deny", "permissionDecisionReason": reason}}


async def pre_shell_hook(data, tool_use_id, context):
    cmd = str((data.get("tool_input") or {}).get("command", ""))
    if any(re.search(p, cmd, re.I) for p in BLOCKED):
        say(f"\033[31m[차단] {cmd[:200]}\033[0m")
        return _deny("ember-agent 가 막아 둔 위험 명령입니다(push·강제 삭제·되돌리기 등). 다른 방법을 쓰거나 사람에게 넘기세요.")
    for pat in S.cfg.get("serial_commands") or []:
        if re.search(pat, cmd, re.I):
            for tid, (p, started, other) in S.serial_running.items():
                if p == pat:
                    say(f"\033[33m[대기 필요] 같은 종류 명령이 {fmt_age(time.time() - started)}째 실행 중이라 막음: {cmd[:120]}\033[0m")
                    return _deny(f"같은 종류의 무거운 명령이 이미 {fmt_age(time.time() - started)}째 돌고 있습니다"
                                 f"({other[:120]}). 동시에 하나만 돌릴 수 있습니다. 다른 일을 먼저 하고 나중에 다시 시도하세요.")
            if tool_use_id:  # 포그라운드는 PostToolUse, 백그라운드는 작업 끝(TaskNotification)에서 푼다
                S.serial_running[tool_use_id] = (pat, time.time(), cmd)
            break
    return {}


async def post_shell_hook(data, tool_use_id, context):
    if tool_use_id in S.serial_running and not (data.get("tool_input") or {}).get("run_in_background"):
        S.serial_running.pop(tool_use_id, None)
    return {}


def make_hooks():
    m = "Bash|PowerShell"
    return {
        "PreToolUse": [HookMatcher(matcher=m, hooks=[pre_shell_hook])],
        "PostToolUse": [HookMatcher(matcher=m, hooks=[post_shell_hook])],
        "PostToolUseFailure": [HookMatcher(matcher=m, hooks=[post_shell_hook])],
    }


# ---------- 출력 ----------
def tool_summary(b):
    i = b.input
    if b.name == "Skill":
        return f"스킬 {i.get('skill', '')}"
    if b.name in ("Task", "Agent"):
        return f"서브에이전트[{i.get('subagent_type', '')}] {i.get('description', '')}"
    if b.name == "TodoWrite":
        marks = {"completed": "✓", "in_progress": "✱", "pending": "○"}
        return "할 일\n" + "\n".join(f"      {marks.get(t.get('status'), '○')} {t.get('content', '')}"
                                     for t in i.get("todos", []))
    arg = i.get("file_path") or i.get("pattern") or i.get("command") or i.get("url") or i.get("query") or ""
    return f"{b.name} {str(arg)[:120]}"


def task_by_tool_use(tool_use_id):
    for t in S.tasks.values():
        if t.tool_use_id == tool_use_id:
            return t
    return None


def track(msg):
    """서브에이전트·백그라운드 작업의 시작/진행/끝을 SDK 이벤트로 기록한다 (에이전트의 자기 보고에 기대지 않음)."""
    now = time.time()
    S.last_msg = now
    if isinstance(msg, TaskStartedMessage):
        S.tasks[msg.task_id] = Task(msg.task_id, msg.description, msg.task_type, msg.tool_use_id)
        say(f"\033[90m  ▶ 작업 시작: {msg.description}\033[0m")
        return
    if isinstance(msg, TaskProgressMessage):
        t = S.tasks.get(msg.task_id)
        if t:
            t.last, t.warned = now, False
            t.last_tool = msg.last_tool_name or t.last_tool
            if msg.usage:
                t.tokens = msg.usage.get("total_tokens", t.tokens)
        return
    if isinstance(msg, (TaskNotificationMessage, TaskUpdatedMessage)):
        t = S.tasks.get(msg.task_id)
        if isinstance(msg, TaskUpdatedMessage):
            status = msg.status or (msg.patch or {}).get("status")
        else:
            status = msg.status
        if t and status and status not in ("running", "pending"):
            if t.status == "running":
                summary = getattr(msg, "summary", "") or ""
                say(f"\033[90m  ■ 작업 끝({status}, {fmt_age(now - t.start)}): {t.desc}"
                    + (f" - {summary[:150]}" if summary else "") + "\033[0m")
            t.status = status
            S.serial_running.pop(t.tool_use_id, None)  # 백그라운드 무거운 명령이 끝남
        return
    parent = getattr(msg, "parent_tool_use_id", None)
    if parent:
        t = task_by_tool_use(parent)
        if t:
            t.last, t.warned = now, False
            if isinstance(msg, AssistantMessage):
                for b in msg.content:
                    if isinstance(b, ToolUseBlock):
                        t.last_tool = b.name


def show(msg):
    if isinstance(msg, (TaskStartedMessage, TaskProgressMessage, TaskNotificationMessage, TaskUpdatedMessage)):
        return
    if isinstance(msg, StreamEvent):
        if msg.parent_tool_use_id:
            return
        ev = msg.event
        t = ev.get("type")
        if t == "content_block_start" and ev.get("content_block", {}).get("type") == "thinking":
            say("\033[90m  ✻ 생각 중…\033[0m")
        elif t == "content_block_delta" and ev.get("delta", {}).get("type") == "text_delta":
            say(ev["delta"]["text"], end="")
            S.streamed = True
        return
    if isinstance(msg, SystemMessage):
        if msg.subtype == "init":
            S.skills = msg.data.get("skills", []) or []
            S.slash = msg.data.get("slash_commands", []) or []
        elif msg.subtype == "compact_boundary":
            say("\033[90m  · 대화를 요약해 문맥을 줄였습니다\033[0m")
        return
    if isinstance(msg, AssistantMessage):
        sub = bool(msg.parent_tool_use_id)
        for b in msg.content:
            if isinstance(b, TextBlock):
                if not sub:
                    S.last_text = b.text
                    say() if S.streamed else say(b.text)
            elif isinstance(b, ToolUseBlock):
                say(f"\033[90m  {'    ↳ ' if sub else '· '}{tool_summary(b)}\033[0m")
        S.streamed = False
        return
    if isinstance(msg, ResultMessage):
        S.last_result = msg
        new = msg.total_cost_usd or 0.0
        delta = new - S.session_cost if new >= S.session_cost else new
        S.session_cost = new
        S.run_cost += delta
        add_spend(delta)
        say(f"\n\033[36m[비용] 이번 답변 ${delta:.3f} · {cost_line()}\033[0m")


def quiet_stderr(line):
    if "connectors are disabled" not in line:
        sys.stderr.write(line + "\n")


# ---------- 실행 ----------
async def run_test(model):
    print("[시험] 아주 짧은 요청 1번을 보냅니다 (도구 없음).")
    opts = ClaudeAgentOptions(model=model, max_turns=1, tools=[], setting_sources=[],
                              system_prompt="한 문장으로만 답한다.", stderr=quiet_stderr)
    async for msg in query(prompt="안녕이라고만 답해줘.", options=opts):
        show(msg)


def make_options(resume, cont, budget, lite):
    return ClaudeAgentOptions(
        model=S.model,
        cwd=S.project,
        system_prompt={"type": "preset", "preset": "claude_code", "append": guide()},
        # user: ~/.claude 의 스킬·플러그인·CLAUDE.md·훅·MCP / project: 저장소 .claude 설정
        setting_sources=["project"] if lite else ["user", "project"],
        agents=make_agents(),
        permission_mode=MODES[S.mode][1],
        can_use_tool=ask_permission,
        hooks=make_hooks(),
        continue_conversation=cont and not resume,
        resume=resume,
        max_budget_usd=budget,
        include_partial_messages=True,
        stderr=quiet_stderr,
    )


async def control(make_call, what, timeout=15, tries=2):
    """Claude Code 런타임에 보내는 제어 요청. 응답이 늦거나 실패해도 세션을 죽이지 않는다.
    (서브에이전트가 뒤에서 돌고 있으면 런타임이 제어 요청에 늦게 답할 수 있다)
    성공하면 (True, 결과), 실패하면 (False, None)."""
    for n in range(tries):
        try:
            return True, await asyncio.wait_for(make_call(), timeout)
        except Exception as e:  # 시간 초과, 연결 오류 등
            err = e
            if n + 1 < tries:
                await asyncio.sleep(1)
    say(f"\033[90m  · {what} 요청이 응답하지 않아 건너뜁니다 ({type(err).__name__}: {str(err)[:80]})\033[0m")
    return False, None


async def update_context():
    ok, u = await control(S.client.get_context_usage, "문맥 사용량", timeout=5, tries=1)
    if ok and u:
        S.ctx_pct = u["percentage"]


async def ask(text):
    if S.pending_shell:
        text = "[사용자가 직접 실행한 명령과 결과]\n" + "\n\n".join(S.pending_shell) + "\n\n" + text
        S.pending_shell = []
    S.busy = True
    S.last_text = ""
    S.last_result = None
    S.turn_done.clear()
    try:
        want = MODES[S.mode][1]
        if want != S.sdk_mode:  # 모드가 바뀌었을 때만 보낸다
            ok, _ = await control(lambda: S.client.set_permission_mode(want), "권한 모드 변경")
            if ok:
                S.sdk_mode = want
        S.last_msg = time.time()
        await S.client.query(text)
        await S.turn_done.wait()  # 메시지는 reader() 가 계속 읽어서 화면에 낸다
    except Exception as e:  # 한 답변이 실패해도 세션은 살려 둔다
        say(f"\n\033[31m[오류] 이번 답변이 실패했습니다: {type(e).__name__}: {str(e)[:200]}\033[0m")
        say("\033[90m  같은 말을 다시 보내거나, 계속 안 되면 /new 로 새 대화를 여세요.\033[0m")
    finally:
        S.busy = False
        S.streamed = False
    await update_context()


async def reader():
    """런타임이 내보내는 메시지를 쉬지 않고 읽는다.
    입력을 기다리는 동안에도 읽어야 한다. 읽지 않으면 SDK 버퍼(100개)가 차서
    런타임 전체가 멈추고, 백그라운드 서브에이전트도 같이 멈춘다 (0.1.1 까지의 버그)."""
    try:
        async for msg in S.client.receive_messages():
            track(msg)
            show(msg)
            if isinstance(msg, ResultMessage):
                S.turn_done.set()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        say(f"\n\033[31m[연결 끊김] 런타임과의 연결이 끊겼습니다: {type(e).__name__}: {str(e)[:200]}\033[0m")
        say("\033[90m  /new 로 새 대화를 열거나 ember-agent -c 로 다시 시작하세요.\033[0m")
    finally:
        S.turn_done.set()


async def watchdog():
    """조용해진 서브에이전트·답변을 찾아 경고하고, 너무 오래면 멈춘다."""
    while True:
        await asyncio.sleep(20)
        await check_stalls()


async def check_stalls():
    w = S.cfg["watchdog"]
    warn, abort = w.get("warn_min", 5) * 60, w.get("abort_min", 20) * 60
    now = time.time()
    for n, t in enumerate(list(S.tasks.values()), 1):
        if t.status != "running":
            continue
        idle = now - t.last
        if idle > abort and w.get("auto_abort", True):
            say(f"\n\033[31m[멈춤 감지] '{t.desc}' 가 {fmt_age(idle)}째 소식이 없어 중단합니다.\033[0m")
            ok, _ = await control(lambda: S.client.stop_task(t.id), "작업 중단")
            t.status = "stopped(멈춤 감지)" if ok else t.status
            t.last = now  # 중단이 안 먹혀도 20초마다 반복하지 않게
        elif idle > warn and not t.warned:
            t.warned = True
            say(f"\n\033[33m[조용함] '{t.desc}' 가 {fmt_age(idle)}째 소식이 없습니다"
                f" (마지막 도구 {t.last_tool or '-'}). /tasks 로 보고 /stop {n} 으로 멈출 수 있어요.\033[0m")
    if S.busy and now - S.last_msg > abort and w.get("auto_abort", True):
        say(f"\n\033[31m[멈춤 감지] 답변이 {fmt_age(now - S.last_msg)}째 아무 소식이 없어 중단합니다.\033[0m")
        S.last_msg = now
        await control(S.client.interrupt, "중단", tries=1)


def print_tasks():
    if not S.tasks:
        print("서브에이전트·백그라운드 작업이 없습니다.")
        return
    now = time.time()
    for n, t in enumerate(S.tasks.values(), 1):
        mark = "▶" if t.status == "running" else "■"
        tok = f" · {t.tokens:,}토큰" if t.tokens else ""
        print(f"  {n:>2}. {mark} {t.desc[:60]}  [{t.kind}] {t.status} · 시작 {fmt_age(now - t.start)} 전"
              f" · 마지막 활동 {fmt_age(now - t.last)} 전 · 마지막 도구 {t.last_tool or '-'}{tok}")
    if S.serial_running:
        for p, started, cmd in S.serial_running.values():
            print(f"  동시 실행 제한 중: {cmd[:80]} ({fmt_age(now - started)}째)")


def run_shell(cmd):
    if os.name == "nt":
        args = ["powershell", "-NoProfile", "-Command", cmd]
    else:
        args = [os.environ.get("SHELL", "/bin/sh"), "-c", cmd]
    r = subprocess.run(args, cwd=S.project, capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = (r.stdout + r.stderr).strip()
    print(out)
    S.pending_shell.append(f"> {cmd}\n{out[-4000:]}")


async def run_auto(rounds, goal):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / f"auto-{datetime.now():%Y%m%d-%H%M}.log"
    S.log = open(path, "a", encoding="utf-8")
    S.auto, S.stop_auto = True, False
    reserve = S.cfg["credit"].get("reserve") or 0
    say(f"\n\033[35m[자율 모드] 최대 {rounds}회 · 기록 {path} · Ctrl+C 로 멈춤\033[0m")
    reason = f"{rounds}회를 다 했습니다."
    try:
        for n in range(1, rounds + 1):
            left = credit_left()
            if left is not None and left < reserve:
                reason = f"크레딧 남은 추정액이 ${reserve} 아래라 멈춥니다."
                break
            say(f"\n\033[35m── 자율 {n}/{rounds} ({datetime.now():%H:%M}) ──\033[0m")
            await ask(auto_first(goal) if n == 1 else AUTO_NEXT)
            r = S.last_result
            if S.stop_auto:
                reason = "Ctrl+C 로 멈췄습니다."
                break
            if r is not None and r.subtype == "error_max_budget_usd":
                reason = "이번 실행 예산(--budget)을 다 써서 멈춥니다."
                break
            if r is not None and r.is_error:
                reason = f"오류로 멈춥니다: {r.subtype}"
                break
            tail = S.last_text.strip().splitlines()[-1] if S.last_text.strip() else ""
            if "[멈춤]" in tail:
                reason = f"에이전트가 멈춤: {tail}"
                break
    finally:
        S.auto = False
        say(f"\n\033[35m[자율 모드 끝] {reason} · {cost_line()}\033[0m\a")
        S.log.close()
        S.log = None


async def pick_session():
    sessions = list_sessions(directory=S.project, limit=15)
    if not sessions:
        print("이어갈 대화가 없습니다.")
        return None
    for n, s in enumerate(sessions, 1):
        when = datetime.fromtimestamp(s.last_modified / 1000).strftime("%m-%d %H:%M") if s.last_modified else ""
        title = (s.custom_title or s.summary or s.first_prompt or "").replace("\n", " ")[:70]
        print(f"  {n:>2}. {when}  {title}")
    ans = await ask_line("  번호 (Enter 취소) > ")
    if ans.isdigit() and 1 <= int(ans) <= len(sessions):
        return sessions[int(ans) - 1].session_id
    return None


async def handle_command(text, lite, budget):
    """로컬 명령이면 처리하고 True. 대화를 다시 열어야 하면 ('restart', resume_id)."""
    cmd = text.split()
    head = cmd[0]
    if head in ("/exit", "/quit", "exit"):
        if await confirm_exit():
            print(f"\n끝. {cost_line()}")
            os._exit(0)
        return True
    if head == "/help":
        print(HELP)
    elif head == "/tasks":
        print_tasks()
    elif head == "/stop":
        items = list(S.tasks.values())
        if len(cmd) == 2 and cmd[1].isdigit() and 1 <= int(cmd[1]) <= len(items):
            t = items[int(cmd[1]) - 1]
            ok, _ = await control(lambda: S.client.stop_task(t.id), "작업 중단")
            if ok:
                print(f"[중단 요청] {t.desc}")
        else:
            print("쓰는 법: /stop 번호  (번호는 /tasks 에서)")
    elif head == "/cost":
        print(cost_line())
    elif head == "/budget":
        print(f"이번 실행 예산 ${budget} (다음 실행에서 --budget 으로 바꿈)")
    elif head == "/context":
        ok, u = await control(S.client.get_context_usage, "문맥 사용량")
        if not ok:
            return True
        S.ctx_pct = u["percentage"]
        print(f"문맥 {u['totalTokens']:,} / {u['maxTokens']:,} 토큰 ({u['percentage']:.0f}%)")
        for c in u["categories"]:
            print(f"  {c.get('name', '')}: {c.get('tokens', 0):,}")
    elif head == "/mcp":
        ok, st = await control(S.client.get_mcp_status, "MCP 상태")
        for s in [] if not ok else st.get("mcpServers", []):
            print(f"  {s.get('name')}: {s.get('status')}")
    elif head == "/model" and len(cmd) == 2:
        ok, _ = await control(lambda: S.client.set_model(cmd[1]), "모델 변경")
        if ok:
            S.model = cmd[1]
            print(f"[모델] {S.model}")
    elif head == "/mode":
        if len(cmd) == 2 and cmd[1] in MODE_BY_NAME:
            S.mode = MODE_BY_NAME[cmd[1]]
        print(f"[모드] {MODES[S.mode][0]}  (묻기 / 수정허락 / 계획 / 자동)")
    elif head == "/auto":
        n = int(cmd[1]) if len(cmd) > 1 and cmd[1].isdigit() else 5
        goal = " ".join(cmd[2:] if len(cmd) > 1 and cmd[1].isdigit() else cmd[1:])
        await run_auto(n, goal)
    elif head in ("/new", "/clear"):
        print("[새 대화]")
        return ("restart", None)
    elif head == "/resume":
        sid = await pick_session()
        if sid:
            return ("restart", sid)
    elif head == "/skills":
        if lite:
            print("가벼운 모드에선 스킬을 불러오지 않습니다.")
        else:
            key = cmd[1].lower() if len(cmd) > 1 else ""
            hits = [s for s in S.skills if key in s.lower()]
            print(f"{len(hits)}개: " + ", ".join(hits[:80]) + (" …" if len(hits) > 80 else ""))
    else:
        return False
    return True


async def run_chat(cont, budget, lite, auto):
    S.loop = asyncio.get_running_loop()
    make_prompts()

    def on_ctrl_c(*_):
        if S.busy and S.client:
            say("\n\033[33m[중단] 이번 답변을 멈춥니다.\033[0m")
            S.stop_auto = True
            asyncio.run_coroutine_threadsafe(control(S.client.interrupt, "중단", tries=1), S.loop)
        else:
            print(f"\n끝. {cost_line()}")
            os._exit(0)

    signal.signal(signal.SIGINT, on_ctrl_c)

    mode = "가벼운 모드(스킬 없음)" if lite else "스킬·플러그인 포함"
    print(f"[ember-agent {__version__}] {S.project} · {mode} · 실행당 한도 ${budget}")
    print(f"  {cost_line()}")
    print("  /help 로 명령 보기 · Tab 자동완성 · Shift+Tab 모드\n")

    resume = None
    with patch_stdout(raw=True):  # 입력을 기다리는 동안 들어온 출력도 입력줄 위로 찍는다
        while True:
            async with ClaudeSDKClient(options=make_options(resume, cont, budget, lite)) as client:
                S.client = client
                S.sdk_mode = MODES[S.mode][1]
                S.session_cost = 0.0
                S.tasks.clear()
                S.serial_running.clear()
                S.turn_done = asyncio.Event()
                bg = [asyncio.create_task(reader()), asyncio.create_task(watchdog())]
                cont = False
                if resume:
                    print("[이어가기] 지난 대화를 불러왔습니다.")
                try:
                    if auto:
                        await run_auto(*auto)
                        auto = None
                    restart = None
                    while restart is None:
                        try:
                            text = (await SESSION.prompt_async(S.cfg.get("prompt_label") or "> ")).strip()
                        except (EOFError, KeyboardInterrupt):
                            if await confirm_exit():
                                print(f"\n끝. {cost_line()}")
                                return
                            continue
                        if text.endswith("\\"):
                            more = await SESSION.prompt_async("   … ")
                            text = text[:-1] + "\n" + more
                        if not text:
                            continue
                        if text.startswith("!"):
                            run_shell(text[1:].strip())
                            continue
                        r = await handle_command(text, lite, budget) if text.startswith("/") or text == "exit" else False
                        if isinstance(r, tuple):
                            restart = r
                        elif not r:
                            await ask(text)
                finally:
                    for t in bg:
                        t.cancel()
                resume = restart[1]


async def confirm_exit():
    run = [t for t in S.tasks.values() if t.status == "running"]
    if not run:
        return True
    print(f"\n아직 돌고 있는 작업이 {len(run)}개 있어요. 끝내면 같이 멈춥니다.")
    print_tasks()
    return (await ask_line("  그래도 끝낼까요? (y 끝내기 / Enter 계속) > ")).lower() in ("y", "yes", "ㅛ")


def main(argv=None):
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")
    if os.name == "nt":
        os.system("")  # Windows 콘솔 색 켜기

    cfg = load_config()
    p = argparse.ArgumentParser(prog="ember-agent",
                                description="Claude Agent SDK 기반 터미널 코딩 에이전트 (API 키 과금)")
    p.add_argument("command", nargs="?", choices=["chat", "setup", "doctor", "config"], default="chat",
                   help="chat(기본) / setup: API 키 저장 / doctor: 점검 / config: 설정 파일 위치")
    p.add_argument("--project", "-p", help="작업 폴더 (기본: 설정의 project, 없으면 지금 폴더)")
    p.add_argument("--model", "-m", default=cfg["model"])
    p.add_argument("--continue", "-c", dest="cont", action="store_true", help="지난 대화 이어서")
    p.add_argument("--budget", type=float, default=cfg["budget"], help="한 번 실행 최대 금액(USD)")
    p.add_argument("--lite", action="store_true", help="~/.claude 스킬·플러그인 없이 싸게")
    p.add_argument("--mode", default=cfg["mode"], choices=list(MODES), help="시작 권한 모드")
    p.add_argument("--auto", type=int, metavar="N", help="자율 모드로 시작: 할 일을 스스로 찾아 N회 진행")
    p.add_argument("--goal", default="", help="자율 모드 목표")
    p.add_argument("--test", action="store_true", help="아주 짧은 시험 요청 1번 (과금 확인용)")
    p.add_argument("--version", action="version", version=f"ember-agent {__version__}")
    a = p.parse_args(argv)

    if a.command == "setup":
        return cmd_setup()
    if a.command == "config":
        print(CONFIG_FILE if CONFIG_FILE.exists() else f"{CONFIG_FILE} (없음: ember-agent setup 으로 만들기)")
        return 0
    if a.command == "doctor":
        return cmd_doctor(cfg)

    key = get_api_key()
    if not key:
        print("API 키가 없습니다. 먼저 `ember-agent setup` 을 실행하거나 ANTHROPIC_API_KEY 를 설정하세요.")
        return 1
    os.environ["ANTHROPIC_API_KEY"] = key  # 이 프로세스와 자식(Claude Code 런타임)에만

    S.cfg = cfg
    S.project = str(Path(a.project or cfg["project"] or os.getcwd()).resolve())
    S.model, S.mode = a.model, a.mode
    if a.test:
        asyncio.run(run_test(a.model))
        return 0
    auto = (a.auto, a.goal) if a.auto else None
    asyncio.run(run_chat(a.cont, a.budget, a.lite, auto))
    return 0


if __name__ == "__main__":
    sys.exit(main())
