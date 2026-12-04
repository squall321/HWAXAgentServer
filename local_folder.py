# 웹 챗 「내 PC 폴더」 — 브라우저가 실행하는 local_* 도구 여섯과 그 답을 기다리는 호출 표(HWAXPortal docs/local-workspace §2)
"""HWAXPortal docs/local-workspace PLAN §2.2 · §2.3, 결정 LW-2 ~ LW-5 · LW-11 ~ LW-13.

  · 흐름 — 챗 턴의 모델이 local_* 를 부르면 도구가 호출을 표에 걸고 사건(local_call {id, op, args, timeout_s})을 낸다. 챗 스트림이 그 사건을
    SSE local_call 로 곧바로 흘리고(포털 중계 → 브라우저), 브라우저가 고른 폴더에서 실행한 답을 포털이 POST /local/result 로 넘기면(resolve)
    기다리던 도구가 그 글을 모델에 준다. 원본 파일은 서버가 받지 않는다 — 브라우저가 읽은 글만 도구 결과로 온다(LW-3).
  · 묶기 — 포털이 요청에 local_folder 를 실었고(세션 요청 · 권한 · 박스 스위치가 모두 맞을 때만 싣는다) 검증된 사람(user_email)이 있을 때만
    그 턴의 TURN 이 서고, 그 턴의 에이전트에만 도구가 붙는다(bind). 훑기 · 읽기 · 찾기 · 올리기는 늘, 쓰기 · 받기(local_write · local_download)는
    「쓰기 허용」을 켠 턴에만 묶이고, 와도 브라우저가 한 건마다 사람에게 묻는다(LW-4 · LW-11 — 확인 관문 HA-29 는 이 도구를 보지 않는다). 올리기는
    스테이징과 올리기 카드까지이고 목적지를 골라 보내는 것은 사람이다(LW-12). 띵킹 · 심의 · 루틴은 TURN 을 세우지 않는다.
  · 크기 — 상한을 두지 않는다(LW-13 — 사용자 결정 12-01). 모델이 한 번에 보는 양은 챗 루프 맞추기(app._loop_fit_prompt)가 창에 맞춰 줄이고
    화면에 알린다(loop_results_cut). 남는 칸 길이는 결과 창구의 오류 글(ERROR_MAX — 파일 크기가 아니다)과 폴더 이름(NAME_MAX — 계약)뿐이다.
  · 기다림 — op 마다 브라우저 기한(TIMEOUT_S — 사건의 timeout_s)에 GRACE_S 를 더해 기다린다. 기한 끝에 허락한 쓰기의 답이 늦게 와도 '안 썼다' 로
    말하지 않게. 못 받으면 까닭을 도구 결과로 돌려주고 턴은 이어 간다. 그래프를 다시 도는 길(agent.ainvoke — 자동 재시도 · 다시 쓰기)은 사건을
    흘릴 스트림이 없어 live 가 거짓이다 — 기다리지 않고 곧바로 그렇게 말한다.
  · 결과 창구 — 모르는 id · 기한 지남 · 다른 사람의 호출은 같은 답(unknown — 404), 이미 답한 호출은 already(409). 답을 받은 호출은 기한까지 남겨
    두 번째 답을 409 로 가르고, 못 받고 끝난 호출(기한 · 턴 멈춤)은 곧바로 지운다(늦은 답은 404).

이 모듈은 앱(app.py)을 읽지 않는다. 문맥 변수 · 호출 표는 여기 둔다 — 시험이 app 을 다시 읽어도(reload) 같은 변수 · 같은 표다(ui_panels 와 같은 까닭).
"""
from __future__ import annotations

import asyncio
import contextvars
import os
import re
import secrets
import threading
import time
import unicodedata
from dataclasses import dataclass
from typing import Callable

from langchain_core.callbacks.manager import adispatch_custom_event
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

EVENT = "local_call"                 # 챗 SSE 사건 이름 — 포털 중계 · 화면이 받는다(PLAN §2.2)
# 박스 손잡이 — 0 이면 포털이 local_folder 를 실어도 도구를 묶지 않는다(급히 끄는 길). 기동 때 한 번 읽는다(반영은 재기동). 시험은 모듈 속성을 바꾼다.
ON = os.environ.get("CHAT_LOCAL_FOLDER", "1").strip() != "0"
# 브라우저 기한(사건의 timeout_s) — PLAN §2.2 표. 쓰기 · 받기는 사람이 화면 카드에서 허락할 시간이고 지나면 브라우저가 거절로 닫는다.
TIMEOUT_S = {"list": 60, "read": 60, "search": 300, "write": 300, "download": 300, "upload": 300}
GRACE_S = 10                         # 서버는 브라우저 기한보다 이만큼 더 기다린다 — 기한 끝에 허락한 쓰기의 답을 놓치지 않게
NAME_MAX = 200                       # 폴더 이름(ChatRequest.local_folder.name — 계약)
ERROR_MAX = 2_000                    # 결과 창구의 오류 글(파일 크기가 아니다)
FAIL_MARK = "✖"                 # ✖ — app._TOOL_FAIL_MARK 와 같은 글자(실패 결과의 머리 — _result_ok 가 머리로 가른다, 시험이 맞댄다)
NAMES = ("local_list", "local_read", "local_search", "local_upload", "local_write", "local_download")
_WRITE_OPS = ("write", "download")   # 결과를 못 받았을 때 '쓰였는지 모른다' 고 말할 op
OFFLOOP_CHARS = 1_000_000            # 받은 글이 이보다 길면 앱의 손질(정수 뽑기 — app._local_result)을 일꾼 스레드에서 — 큰 로그 하나가 이벤트 루프를 몇 초씩 세웠다(12-04 반대 검토)


class FolderReq(BaseModel):
    """ChatRequest.local_folder — 사람이 고른 폴더 이름과 「쓰기 허용」 스위치. 포털이 세션 요청 · feat:local-folder · LOCAL_FOLDER_ENABLED 일 때만 싣는다."""
    name: str = Field(default="", max_length=NAME_MAX)
    write: bool = False


class ResultReq(BaseModel):
    """POST /local/result 본문 — 포털이 검증된 주체의 이메일을 채운다. text 는 길이 상한이 없다(LW-13). 선언하지 않은 칸은 조용히 버리지 않고
    거절한다(422)."""
    model_config = ConfigDict(extra="forbid")
    id: str = Field(max_length=64)
    user_email: str = Field(default="", max_length=320)
    ok: bool
    text: str = ""
    error: str = Field(default="", max_length=ERROR_MAX)


@dataclass
class Turn:
    """한 챗 턴의 폴더 맥락. 값은 변하는 객체 하나라 도구 작업(복사된 문맥)과 턴이 같은 객체를 본다(live 를 스트림이 켜고 끈다)."""
    user: str                                        # 검증된 사람(소문자) — 결과 창구가 이 사람의 답만 받는다
    name: str                                        # 정리한 폴더 이름(턴 안내에 싣는다)
    write: bool                                      # local_write · local_download 를 묶나
    finish: Callable[[str], str] | None = None       # 받은 글에 앱이 거는 손질(유령 ID 막이의 출처 — app._local_result)
    live: bool = False                               # 지금 사건을 브라우저로 흘리는 흐름 안인가(live() 가 켜고 끈다)


TURN: contextvars.ContextVar = contextvars.ContextVar("local_folder_turn", default=None)


@dataclass
class _Call:
    user: str
    op: str
    deadline: float                                  # time.monotonic() 기준
    fut: asyncio.Future
    loop: asyncio.AbstractEventLoop
    answered: bool = False


# 호출 표 — 프로세스 하나(uvicorn 단일 — 확인 카드 · 루틴 레지스트리와 같은 전제)라 메모리로 충분하다. 재기동하면 사라지고 기다리던 턴도 함께 접힌다.
# /health 는 스레드 풀에서, 도구 · 결과 창구는 이벤트 루프에서 돈다 — 자물쇠로 묶는다.
_LOCK = threading.Lock()
_CALLS: dict[str, _Call] = {}
_STAT = {"calls": 0, "timeouts": 0, "rejected": 0}


def clean_name(name) -> str:
    """턴 안내에 실을 폴더 이름 — 제어 글자 · 줄바꿈 · 안내의 틀을 깨는 괄호 · 따옴표를 빈칸으로, 빈칸을 접고 NAME_MAX 자까지. 비면 '이름 없음'."""
    s = re.sub(r"[\x00-\x1f\x7f-\x9f  「」『』\[\]<>`\"]", " ", str(name or ""))
    return " ".join(s.split())[:NAME_MAX] or "이름 없음"


def turn_for(folder: FolderReq | None, user: str, finish: Callable[[str], str] | None = None) -> Turn | None:
    """이 요청의 폴더 맥락 — 손잡이가 꺼졌거나 폴더 칸이 없으면 None. 사람(user_email)이 비면 묶지 않는다 — 결과 창구가 답한 사람을 맞대지 못한다."""
    if not ON or folder is None:
        return None
    who = (user or "").strip().lower()
    if not who:
        print("[local] 폴더 칸이 왔는데 user_email 이 비었다 — local_* 를 묶지 않는다(결과 창구가 사람을 맞대지 못한다)", flush=True)
        return None
    return Turn(user=who, name=clean_name(folder.name), write=bool(folder.write), finish=finish)


def note(turn: Turn, gateway_down: bool = False) -> str:
    """턴 안내 한 줄(PLAN §2.3) — 앱이 이 턴의 안내(turn_notes)에 잇는다. 게이트웨이 도구를 못 받은 턴이면 이 도구는 그와 상관없다고 덧붙인다
    (바로 앞 '도구가 하나도 없다' 안내와 어긋나지 않게)."""
    tools = "local_list · local_read · local_search · local_upload" + (" · local_write · local_download" if turn.write else "")
    s = (f"\n\n[PC 폴더 — 사람이 열었다]\n사람이 연 PC 폴더 「{turn.name}」 에 {tools} 로 닿는다. 경로는 그 폴더 기준 상대경로다. "
         + ("쓰기 · 받기는 사람이 화면에서 허락해야 한다" if turn.write
            else "쓰기 · 받기는 꺼져 있다 — 파일을 쓰거나 받아야 하면 사람에게 폴더 막대의 「쓰기 허용」을 켜 달라고 말하라")
         + ". 올리기는 사람이 올리기 카드에서 목적지를 골라 보낸다.")
    if gateway_down:
        s += " 이 local_* 도구는 게이트웨이 연결과 상관없이 쓸 수 있다."
    return s


def key_slot() -> tuple:
    """에이전트 캐시 열쇠의 폴더 칸 — 폴더가 열린 턴만 (('local', 쓰기),) 이고 아니면 빈 것(열쇠가 종전 그대로다)."""
    turn = TURN.get()
    return (("local", bool(turn.write)),) if turn is not None else ()


def turn_tools() -> list:
    """이 턴에 묶을 local_* — 폴더가 없으면 빈 목록, 쓰기를 켠 턴만 local_write · local_download 까지."""
    turn = TURN.get()
    if turn is None:
        return []
    return [*_READ_TOOLS, *(_WRITE_TOOLS if turn.write else ())]


def bind(tools: list) -> list:
    """게이트웨이 도구 목록에 이 턴의 local_* 를 덧붙인다. 같은 이름의 게이트웨이 도구가 있으면 그것을 뺀다(이 턴의 안내가 말하는 것은 PC 폴더다).
    폴더가 없는 턴은 받은 목록 그대로다."""
    extra = turn_tools()
    if not extra:
        return tools
    taken = {t.name for t in extra}
    return [t for t in tools if getattr(t, "name", "") not in taken] + extra


async def live(events):
    """챗 흐름(astream_events)을 그대로 흘리며, 흐르는 동안만 이 턴의 live 를 켠다 — 끝나거나 끊기거나 터지면 끈다. 그 뒤의 길(agent.ainvoke)은
    사건을 받을 곳이 없어 local_* 가 기다리지 않는다."""
    turn = TURN.get()
    if turn is not None:
        turn.live = True
    try:
        async for ev in events:
            yield ev
    finally:
        if turn is not None:
            turn.live = False
        aclose = getattr(events, "aclose", None)
        if aclose is not None:
            await aclose()


def health() -> dict:
    """/health.local_folder — 손잡이 · 지금 답을 기다리는 호출 수 · 기동 뒤 낸 호출 · 기한 지남 · 결과 창구가 거절한 답(404 · 409)."""
    now = time.monotonic()
    with _LOCK:
        pending = sum(1 for c in _CALLS.values() if not c.answered and c.deadline > now)
        return {"on": ON, "pending": pending, **_STAT}


# ── 호출 표 ────────────────────────────────────────────────────────────────────────────────────────────────────

def _sweep(now: float) -> None:
    """기한이 지난 호출을 버린다(자물쇠 안에서)."""
    for k in [k for k, c in _CALLS.items() if c.deadline <= now]:
        del _CALLS[k]


def _register(user: str, op: str, wait_s: float) -> tuple[str, asyncio.Future]:
    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    cid = secrets.token_hex(16)                       # 32자 — 추측할 수 없다
    now = time.monotonic()
    with _LOCK:
        _sweep(now)
        _CALLS[cid] = _Call(user=user, op=op, deadline=now + wait_s, fut=fut, loop=loop)
        _STAT["calls"] += 1
    return cid, fut


def _close(cid: str) -> None:
    """도구가 기다림을 끝냈다 — 답을 받은 호출은 기한까지 남기고(두 번째 답을 409 로 가른다), 못 받은 호출은 지운다(늦은 답은 404)."""
    with _LOCK:
        c = _CALLS.get(cid)
        if c is not None and not c.answered:
            del _CALLS[cid]


def _deliver(fut: asyncio.Future, value) -> None:
    if not fut.done():
        fut.set_result(value)


def resolve(cid: str, user: str, ok: bool, text: str = "", error: str = "") -> str:
    """브라우저의 답을 기다리는 도구에 넘긴다 → "ok" · "unknown"(모르는 id · 기한 지남 · 다른 사람의 호출 — 셋을 가르지 않는다) · "already"."""
    now = time.monotonic()
    who = (user or "").strip().lower()
    with _LOCK:
        _sweep(now)
        c = _CALLS.get(str(cid or ""))
        if c is None or not who or c.user != who:
            _STAT["rejected"] += 1
            return "unknown"
        if c.answered:
            _STAT["rejected"] += 1
            return "already"
        c.answered = True
        fut, loop = c.fut, c.loop
    value = (bool(ok), text or "", error or "")
    try:
        here = asyncio.get_running_loop()
    except RuntimeError:
        here = None
    try:
        if here is loop:
            _deliver(fut, value)
        else:
            loop.call_soon_threadsafe(_deliver, fut, value)       # 다른 스레드의 루프(시험 클라이언트 등) — 그 루프에서 넘긴다
    except RuntimeError:                                          # 기다리던 루프가 이미 닫혔다 — 받을 도구가 없다
        return "unknown"
    return "ok"


# ── 도구 ───────────────────────────────────────────────────────────────────────────────────────────────────────

def _refuse(why: str) -> str:
    return f"{FAIL_MARK} PC 폴더 호출을 보내지 않았다 — {why}"


def _rel(path, need: bool) -> tuple[str, str]:
    """(연 폴더 기준 상대경로, 거절 까닭). '\\' 는 '/' 로 읽고 빈 조각 · '.' 은 접는다. 절대경로 · 드라이브 문자 · '~' · '..' · NUL 은 거절한다 —
    브라우저도 다시 거르지만 서버가 먼저 막는다(PLAN §2.2)."""
    if not isinstance(path, str):
        return "", "경로는 글이어야 한다"
    p = path.replace("\\", "/").strip()
    if "\x00" in p:
        return "", "경로에 NUL 글자가 있다"
    if any(unicodedata.category(ch) in ("Cc", "Cf") for ch in p):
        # 제어 · 보이지 않는 글자(방향 바꿈 U+202E · 폭 없는 글자 따위) — 허락 카드에 보이는 이름과 실제 이름이 달라진다(12-04 반대 검토)
        return "", "경로에 보이지 않는 글자(제어 · 방향 바꿈 · 폭 없는 글자)가 있다 — 보이는 글자로만 적어라"
    if p.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", p):
        return "", "절대경로는 받지 않는다 — 연 폴더 기준 상대경로로 적어라"
    parts = [s for s in p.split("/") if s not in ("", ".")]
    if ".." in parts:
        return "", "'..' 는 받지 않는다 — 연 폴더 밖으로 나갈 수 없다"
    rel = "/".join(parts)
    if need and not rel:
        return "", "경로가 비었다 — 파일의 상대경로를 적어라"
    return rel, ""


def _same_origin(url) -> tuple[str, str]:
    """(받을 주소, 거절 까닭) — 포털과 같은 출처의 경로만(LW-11). '/' 하나로 시작해야 하고 '//'(다른 호스트) · 틀(scheme) · '\\' · 빈칸 · 제어 글자는
    거절한다 — 브라우저는 주소의 '\\' 를 '/' 로, 탭 · 줄바꿈을 지워 읽으므로 '/\\host' · '/\\t/host' 도 다른 출처가 된다. 브라우저가 그 사람의
    세션으로 받으므로 다른 출처를 열면 모델이 아무 주소나 브라우저에게 받게 하는 길이 된다."""
    if not isinstance(url, str):
        return "", "주소는 글이어야 한다"
    u = url.strip()
    if not u.startswith("/") or u.startswith("//"):
        return "", "포털과 같은 출처의 경로('/' 하나로 시작하는 주소 — 예: /agent/artifacts/…)만 받는다"
    if "\\" in u or re.search(r"[\s\x00-\x1f\x7f]", u):
        return "", "주소에 '\\' · 빈칸 · 제어 글자가 있다 — 같은 출처를 벗어날 수 있어 받지 않는다"
    return u, ""


async def _ask(op: str, args: dict, config: RunnableConfig) -> str:
    """호출을 표에 걸고 사건을 낸 뒤 브라우저의 답을 기다린다. 못 닿으면 · 못 받으면 · 거절이면 까닭을 실패 머리(✖)와 함께 돌려준다(턴은 이어 간다)."""
    turn = TURN.get()
    if turn is None:
        return f"{FAIL_MARK} PC 폴더가 열려 있지 않다 — 사람에게 웹 챗에서 폴더를 열어 달라고 알려라"
    if not turn.live or (config or {}).get("callbacks") is None:
        return (f"{FAIL_MARK} 이 단계에서는 브라우저에 닿지 못한다(자동 재시도 · 다시 쓰기 길) — PC 폴더에 닿지 않은 채로 답하고, 필요하면 "
                "사람에게 같은 질문을 다시 보내 달라고 알려라")
    timeout = TIMEOUT_S[op]
    cid, fut = _register(turn.user, op, timeout + GRACE_S)
    try:
        await adispatch_custom_event(EVENT, {"id": cid, "op": op, "args": args, "timeout_s": timeout}, config=config)
        try:
            ok, text, error = await asyncio.wait_for(fut, timeout + GRACE_S)
        except asyncio.TimeoutError:
            with _LOCK:
                _STAT["timeouts"] += 1
            if op in _WRITE_OPS:
                return (f"{FAIL_MARK} 브라우저가 답하지 않았다 — 폴더 창이 닫혔거나 탭이 떠났다. 허락 카드는 {timeout}초가 지나면 거절로 닫힌다. "
                        "파일이 쓰였는지 확인하지 못했다고 사람에게 알려라(같은 호출을 되풀이하지 마라)")
            return (f"{FAIL_MARK} 브라우저가 답하지 않았다({timeout}초) — 폴더 창이 닫혔거나 탭이 떠났다. 같은 호출을 되풀이하지 말고 사람에게 "
                    "폴더를 다시 열어 달라고 알려라")
    finally:
        _close(cid)
    if not ok:
        return f"{FAIL_MARK} PC 폴더 {op} 실패: {error or '브라우저가 까닭 없이 거절했다'}"
    text = text or "(빈 결과 — 브라우저가 글 없이 답했다)"
    if turn.finish is None:
        return text
    # 문맥을 복사해 넘긴다 — 손질이 쓰는 턴 상태(유령 ID 출처 집합)는 같은 객체라 스레드에서 더해도 이 턴에 남는다
    return await asyncio.to_thread(turn.finish, text) if len(text) > OFFLOOP_CHARS else turn.finish(text)


# LangChain 은 코루틴에 RunnableConfig 형 인자가 있으면 그 이름으로 실행 설정을 넣는다(사건을 낼 부모 실행이 거기 있다).
# ⚠ 기본값을 None 으로 두지 마라 — 파이썬 3.10 의 get_type_hints 가 Optional[RunnableConfig] 로 읽어 넣지 않는다(app._NO_RC 와 같은 까닭).
_NO_RC: RunnableConfig = {}


class _ListArgs(BaseModel):
    path: str = Field(default="", description="연 폴더 기준 상대경로 — 비우면 맨 위")
    depth: int = Field(default=1, description="몇 단계 아래까지 훑나(1 ~ 3)")


class _ReadArgs(BaseModel):
    path: str = Field(description="읽을 파일의 상대경로")
    offset: int = Field(default=0, description="몇째 줄부터(0 부터)")
    limit: int = Field(default=0, description="몇 줄까지(0 이면 끝까지)")


class _SearchArgs(BaseModel):
    query: str = Field(description="찾을 글(대소문자 무시 부분 문자열)")
    glob: str = Field(default="", description="훑을 파일 이름 꼴 — * ? 만(비우면 전부)")


class _WriteArgs(BaseModel):
    path: str = Field(description="쓸 파일의 상대경로(없으면 새로 만든다)")
    content: str = Field(description="파일에 쓸 글 전체(덮어쓴다)")


class _DownloadArgs(BaseModel):
    url: str = Field(description="받을 주소 — 포털과 같은 출처의 경로만('/' 로 시작, 예: 도구가 준 /agent/artifacts/… 그림 · 산출물 주소)")
    path: str = Field(description="폴더 안에 저장할 상대경로")


class _UploadArgs(BaseModel):
    path: str = Field(description="올릴 파일의 상대경로")
    destination: str = Field(default="", description="올리기 목적지 id — 비우면 사람이 올리기 카드에서 고른다")


async def _list(path: str = "", depth: int = 1, config: RunnableConfig = _NO_RC) -> str:
    rel, why = _rel(path, need=False)
    if why:
        return _refuse(why)
    return await _ask("list", {"path": rel, "depth": max(1, min(3, int(depth)))}, config)


async def _read(path: str, offset: int = 0, limit: int = 0, config: RunnableConfig = _NO_RC) -> str:
    rel, why = _rel(path, need=True)
    if why:
        return _refuse(why)
    return await _ask("read", {"path": rel, "offset": max(0, int(offset)), "limit": max(0, int(limit))}, config)


async def _search(query: str, glob: str = "", config: RunnableConfig = _NO_RC) -> str:
    q = (query or "").strip()
    if not q:
        return _refuse("찾을 글(query)이 비었다")
    return await _ask("search", {"query": q, "glob": (glob or "").strip()}, config)


async def _write(path: str, content: str, config: RunnableConfig = _NO_RC) -> str:
    rel, why = _rel(path, need=True)
    if why:
        return _refuse(why)
    return await _ask("write", {"path": rel, "content": content}, config)


async def _download(url: str, path: str, config: RunnableConfig = _NO_RC) -> str:
    src, why = _same_origin(url)
    if why:
        return _refuse(why)
    rel, why = _rel(path, need=True)
    if why:
        return _refuse(why)
    return await _ask("download", {"url": src, "path": rel}, config)


async def _upload(path: str, destination: str = "", config: RunnableConfig = _NO_RC) -> str:
    rel, why = _rel(path, need=True)
    if why:
        return _refuse(why)
    return await _ask("upload", {"path": rel, "destination": (destination or "").strip()}, config)


def _tool(fn, name: str, desc: str, schema) -> StructuredTool:
    return StructuredTool.from_function(coroutine=fn, name=name, description=desc, args_schema=schema)


# 도구 객체는 하나씩만 짓는다 — 상태가 없다(사람 · 폴더는 TURN 에서 읽는다). 캐시된 에이전트끼리 나눠 써도 된다.
_READ_TOOLS = (
    _tool(_list, "local_list", "사람이 웹 챗에서 연 PC 폴더의 항목을 훑는다 — 디렉터리는 '/' 꼬리, 파일은 크기. path 는 그 폴더 기준 상대경로"
          "(비우면 맨 위), depth 는 1 ~ 3. .git · node_modules · 점으로 시작하는 폴더는 건너뛴다.", _ListArgs),
    _tool(_read, "local_read", "PC 폴더의 글 파일을 읽는다. path 는 상대경로, offset · limit 은 줄 단위(limit 0 = 끝까지). 오피스 · PDF 는 같은 "
          "폴더의 '<이름>.hwax.md'(문서 추출 도우미 산출물)가 있을 때만 그것을 읽는다.", _ReadArgs),
    _tool(_search, "local_search", "PC 폴더의 글 파일에서 query(대소문자 무시 부분 문자열)를 찾는다. glob 은 * ? 만(비우면 전부). '경로:줄번호: 줄' "
          "꼴로 돌려준다.", _SearchArgs),
    _tool(_upload, "local_upload", "PC 폴더의 파일을 챗 올리기에 싣는다 — 브라우저가 스테이징하고 올리기 카드를 띄운다(destination 을 주면 미리 "
          "골라 둔다). 목적지를 골라 보내는 것은 사람이 카드에서 한다 — 결과는 스테이징(파일 이름 · 크기 · 고를 수 있는 목적지)이다.", _UploadArgs),
)
_WRITE_TOOLS = (
    _tool(_write, "local_write", "PC 폴더에 글 파일을 쓴다(새 파일 · 덮어씀). 한 건마다 사람이 화면 카드에서 허락해야 쓰고, 거절 · 기한 지남이면 "
          "오류가 돌아온다.", _WriteArgs),
    _tool(_download, "local_download", "포털과 같은 출처의 주소(도구가 준 그림 · 산출물 · 발표자료 — '/' 로 시작)를 PC 폴더에 받아 저장한다. 한 건마다 "
          "사람이 화면 카드에서 허락해야 받고, 거절 · 기한 지남이면 오류가 돌아온다.", _DownloadArgs),
)
