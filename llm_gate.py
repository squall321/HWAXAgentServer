# 공용 GLM 의 역할별 한도 · 우선순위 관문 — 같은 GLM(VLLM_*)을 챗 넘김 · 띵킹 · 심의 · PC 에이전트 · 루틴 · 서버에 맡긴 일 · 카드 대조가 함께 쓸 때 역할마다 동시 수를 묶고 자리가 나면 앞 차례 역할부터 들인다(LLM_GATE — 기본 꺼짐)
"""HWAXPortal docs/token-saving PLAN §3 「역할별 한도(심의 아래)」 · context-notes TS-18.

**왜.** 지금 GLM 앞의 관문은 심의 입장(잡 수 · 좌석 합 — delib_jobs) · 카드 대조 관문(review_gate — 줄 없이 바쁨) · 호출마다 따로 둔 세마포어뿐이다.
역할을 가로지르는 줄이 없어, 서버에 맡긴 일(토큰 절감 2판 — 위임 · 절 초안 · 변환 · 묻기)이나 루틴 · 카드 대조가 몰리면 사람이 화면 앞에서 기다리는
챗 넘김 · 띵킹과 같은 줄에 선다. 이 관문은 GLM 에 나가는 요청 하나(_agenerate · _astream)를 단위로 역할마다 센다. 역할은 사람별 LLM 토큰의 종류
(usage_tokens — 챗 턴 · 잡 · 엔진이 이미 단다)를 그대로 쓴다 — 새 표지를 달지 않는다.

**세 갈래(LLM_GATE — 기동 때 한 번 읽는다, 바꾸면 재기동).**
  · off(기본) — 아무것도 두르지 않는다. LLM 객체 · 요청 · 콜백 목록이 이 모듈 전과 같다.
  · shadow — 세기만 한다. 역할별 도는 수 · 최고 · 호출 수와, 한도를 걸었다면 기다렸을 호출 수(would_wait)를 /health 의 llm_gate 에 낸다. 기다리지 않는다.
  · on — 한도를 건다. 자리가 없으면 기다리고, 자리가 나면 차례(PRIORITY)가 앞선 역할의 먼저 온 호출부터 들인다(제 역할 한도에 걸린 호출은 건너뛰어
    뒤 역할을 막지 않는다). LLM_GATE_WAIT_S 를 넘게 기다린 호출은 그대로 보낸다(넘침 — overflow 로 세고 1분에 한 줄). 관문은 일을 실패시키지 않는다 —
    늦출 뿐이다. 0 이면 끝없이 기다린다(넘침 없음 — 그때는 바깥 시간 한도가 먼저 걸린다).

**손잡이.** LLM_GATE_TOTAL — 이 프로세스가 GLM 에 동시에 보내는 호출 수 상한(비면 · 0 이면 없음). LLM_GATE_LIMITS — 역할별 상한 `offload=2,card_review=6`
(모르는 역할 · 숫자 아님 · 0 이하는 경고하고 버린다). LLM_GATE_WAIT_S — 기다림 상한 초(기본 120). 잘못 적은 값은 기동을 죽이지 않고 기본값으로 읽는다.

**차례**(앞이 먼저) — chat · think · delib · other · pc · routine · offload · card_review. 사람이 화면 앞에서 기다리는 일(챗 넘김 · 띵킹)이 앞, 심의 잡,
그 밖의 창구(카탈로그 등), PC 의 Claude Code 가 사내 GLM 으로 부르는 호출(pc — 사람이 기다리지만 요청마다 긴 시스템 프롬프트 · 도구 정의를 싣는 무거운
호출이라 웹 챗 · 심의 아래, HWAXPortal docs/local-workspace §3.3 — anthropic_compat 이 상류 요청 하나마다 이 관문에 선다), 루틴, 서버에 맡긴 일(설계안
v1.0 의 'GLM 역할 확대' 는 심의 아래 — PLAN §3), 며칠짜리 원장 호출(카드 대조 — 앱이 바쁨을 받으면 다시 낸다)이 끝. 리스크 앱이 띄운 패널도 delib 이다(종류가 그렇게 달린다 — 가르려면 종류를 새로 달아야 한다).

**시간 층.** 기다림은 실제 요청(_agenerate · _astream) 앞에서 일어나 httpx 의 호출 한도(LLM_TIMEOUT_S · DELIB_TIMEOUT_S)에 들지 않는다 — 논리 호출
한 번의 최악이 LLM_GATE_WAIT_S 만큼 는다. 바깥에서 호출을 asyncio.wait_for 로 감싼 길(서버에 맡긴 일의 동기 호출 540초 등)은 기다림까지 그 상한에
든다 — 관문에서 오래 서면 그 바깥 상한이 먼저 끊는다(그래서 기본 120초). 호출 추적(CALL_TRACE_URL)의 걸린 시간도 기다림을 담는다(시작 콜백이 먼저 돈다).

**대상.** VLLM_* 로 지은 LLM 만(app._mk_llm 이 주소를 따로 받지 않은 것 — 기본 · 심의 · 심의 시간 덮개 · 챗 넘김)과 PC 에이전트 길이 GLM 으로 보내는
요청(anthropic_compat — LangChain 을 거치지 않아 GATE.acquire · release 를 직접 부른다). 챗 전용 서버(CHAT_LLM_*) · 웹 챗 Claude · 외부 응답자는 다른
자원이라 세지 않는다.

**모양.** 켜져 있으면 _mk_llm 이 LLM 클래스 대신 관문을 두른 하위 클래스(gated — Gated<원래 이름>, isinstance 는 그대로)로 짓는다. 그 클래스의
_agenerate · _astream 이 자리를 얻고(기다릴 수 있다) try/finally 로 돌려준다 — 취소 · 실패 · 버려진 스트림에도 샌 자리가 남지 않는다. 역할은 그
요청을 부른 태스크의 usage_tokens 종류다. 기다리는 중에 취소되면 줄에서 빠지고(얻은 직후 취소면 돌려준다), 그래도 돌려받지 못한 자리는 HOLD_MAX_S
뒤 거둔다(reclaimed). 관문은 수만 센다 — 모듈에 asyncio 기본 객체를 두지 않는다(처음 쓴 루프에 묶이지 않게 — review_gate 와 같은 까닭). 깨우는 표는
기다리는 그 루프에서 짓는다. off 면 _mk_llm 이 원래 클래스로 짓는다(객체 · 요청 · 콜백이 이 모듈 전과 같다).
"""
from __future__ import annotations

import asyncio
import contextvars
import os
import threading
import time
from dataclasses import dataclass, field

import usage_tokens

MODES = ("off", "shadow", "on")
PRIORITY = ("chat", "think", "delib", "other", "pc", "routine", "offload", "card_review")
WAIT_DEFAULT = 120.0
HOLD_MAX_S = 4 * 3600.0     # 끝 콜백을 못 받은 자리를 거두는 나이 — LLM 논리 호출 한 번의 최악(기본 2×1800+8초)보다 넉넉히
SAY_EVERY_S = 60.0          # 넘침 알림의 간격
_STAT_KEYS = ("inflight", "peak", "calls", "waited", "wait_ms_max", "overflow", "would_wait")


def _say(msg: str) -> None:
    print(f"[llm-gate] {msg}", flush=True)


@dataclass(frozen=True)
class Settings:
    mode: str = "off"
    total: int = 0                                  # 0 = 전체 상한 없음
    limits: dict = field(default_factory=dict)      # 역할 → 상한(1 이상만)
    wait_s: float = WAIT_DEFAULT                    # 0 = 끝없이 기다린다


def settings(env=os.environ) -> Settings:
    """손잡이 넷을 읽는다 — 잘못 적은 값은 경고하고 기본값(기동을 죽이지 않는다)."""
    raw = str(env.get("LLM_GATE") or "").strip().lower()
    mode = raw or "off"
    if mode not in MODES:
        _say(f"⚠ LLM_GATE={raw[:40]!r} 는 off · shadow · on 가운데 하나가 아니다 — off 로 읽는다")
        mode = "off"
    total = 0
    t = str(env.get("LLM_GATE_TOTAL") or "").strip()
    if t:
        try:
            total = max(0, int(t))
        except ValueError:
            _say(f"⚠ LLM_GATE_TOTAL={t[:40]!r} 정수가 아니다 — 전체 상한 없이 읽는다")
    limits: dict = {}
    for part in str(env.get("LLM_GATE_LIMITS") or "").split(","):
        part = part.strip()
        if not part:
            continue
        k, sep, v = part.partition("=")
        k = k.strip()
        if not sep or k not in PRIORITY:
            _say(f"⚠ LLM_GATE_LIMITS 의 {part[:40]!r} — 역할은 {' · '.join(PRIORITY)} 가운데 하나에 '=수' 다, 버린다")
            continue
        try:
            n = int(v.strip())
        except ValueError:
            _say(f"⚠ LLM_GATE_LIMITS 의 {part[:40]!r} — 수가 아니다, 버린다")
            continue
        if n < 1:
            _say(f"⚠ LLM_GATE_LIMITS 의 {part[:40]!r} — 1 이상만 상한이다(없애려면 지운다), 버린다")
            continue
        limits[k] = n
    wait_s = WAIT_DEFAULT
    w = str(env.get("LLM_GATE_WAIT_S") or "").strip()
    if w:
        try:
            wait_s = max(0.0, float(w))
        except ValueError:
            _say(f"⚠ LLM_GATE_WAIT_S={w[:40]!r} 수가 아니다 — 기본 {WAIT_DEFAULT:g}초로 읽는다")
    return Settings(mode=mode, total=total, limits=limits, wait_s=wait_s)


class _Waiter:
    __slots__ = ("kind", "prio", "seq", "key", "fut", "granted", "t0")

    def __init__(self, kind: str, prio: int, seq: int, key, fut, t0: float):
        self.kind, self.prio, self.seq, self.key, self.fut, self.t0 = kind, prio, seq, key, fut, t0
        self.granted = False


def _wake(fut) -> None:
    if not fut.done():
        fut.set_result(True)


class Gate:
    """프로세스에 하나 — 모든 GLM LLM 의 콜백이 함께 쓴다. 상태는 잠금 하나 아래의 수와 기다리는 줄뿐이다."""

    def __init__(self, s: Settings | None = None):
        self._lock = threading.Lock()
        self.configure(s or Settings())

    # ── 설정 · 셈 ────────────────────────────────────────────────────────────────────────────────────────────────
    def configure(self, s: Settings) -> None:
        """설정을 갈고 셈을 비운다(기동 때 — 도는 호출이 없을 때만 부른다)."""
        with self._lock:
            self.s = s
            self._inflight: dict = {}
            self._total = 0
            self._held: dict = {}          # 열쇠(요청마다 새 객체) → (역할, 얻은 때)
            self._waiters: list = []
            self._seq = 0
            self._stats: dict = {}
            self._peak_total = 0
            self._reclaimed = 0
            self._said = 0.0

    @staticmethod
    def kind_of(raw: str) -> str:
        return raw if raw in PRIORITY else "other"

    def _stat(self, kind: str) -> dict:
        st = self._stats.get(kind)
        if st is None:
            st = self._stats[kind] = dict.fromkeys(_STAT_KEYS, 0)
        return st

    def _fits(self, kind: str) -> bool:
        lim = self.s.limits.get(kind, 0)
        if lim and self._inflight.get(kind, 0) >= lim:
            return False
        return not (self.s.total and self._total >= self.s.total)

    def _take(self, kind: str, key, now: float) -> None:
        n = self._inflight.get(kind, 0) + 1
        self._inflight[kind] = n
        self._total += 1
        self._held[key] = (kind, now)
        st = self._stat(kind)
        st["inflight"] = n
        st["peak"] = max(st["peak"], n)
        self._peak_total = max(self._peak_total, self._total)

    def _drop(self, key) -> bool:
        got = self._held.pop(key, None)
        if got is None:
            return False
        kind = got[0]
        self._inflight[kind] = max(0, self._inflight.get(kind, 0) - 1)
        self._total = max(0, self._total - 1)
        self._stat(kind)["inflight"] = self._inflight[kind]
        return True

    def _grant(self, now: float) -> None:
        """자리가 났다 — 차례 · 먼저 온 순서로 들어갈 수 있는 기다림을 모두 들인다(제 역할 한도에 걸린 것은 건너뛴다)."""
        if not self._waiters:
            return
        keep = []
        for w in sorted(self._waiters, key=lambda x: (x.prio, x.seq)):
            if self._fits(w.kind):
                w.granted = True
                self._take(w.kind, w.key, now)
                try:
                    w.fut.get_loop().call_soon_threadsafe(_wake, w.fut)
                except RuntimeError:        # 그 루프가 닫혔다 — 기다리던 쪽이 없다, 자리를 바로 돌려준다
                    w.granted = False
                    self._drop(w.key)
                    continue
            else:
                keep.append(w)
        self._waiters = keep

    def _sweep(self, now: float) -> None:
        old = [rid for rid, (_k, t0) in self._held.items() if now - t0 > HOLD_MAX_S]
        for rid in old:
            self._drop(rid)
            self._reclaimed += 1
        if old:
            self._grant(now)

    # ── 얻기 · 돌려주기 ───────────────────────────────────────────────────────────────────────────────────────────
    async def acquire(self, key, kind: str) -> None:
        """자리 하나를 얻는다 — off 면 아무것도 하지 않고, shadow 면 세기만, on 이면 자리가 날 때까지(넘침 상한까지) 기다린다."""
        s = self.s
        if s.mode == "off":
            return
        kind = self.kind_of(kind)
        now = time.monotonic()
        with self._lock:
            self._sweep(now)
            st = self._stat(kind)
            st["calls"] += 1
            fits = self._fits(kind)
            if s.mode == "shadow" or fits:
                if not fits:
                    st["would_wait"] += 1
                self._take(kind, key, now)
                return
            self._seq += 1
            w = _Waiter(kind, PRIORITY.index(kind), self._seq, key, asyncio.get_running_loop().create_future(), now)
            self._waiters.append(w)
        try:
            if s.wait_s > 0:
                await asyncio.wait_for(asyncio.shield(w.fut), s.wait_s)
            else:
                await asyncio.shield(w.fut)
        except asyncio.TimeoutError:
            over, say, line = False, False, ""
            with self._lock:
                if not w.granted:               # 막 들어온 표가 기다림 끝과 겹쳤으면 얻은 것으로 친다(아래로 간다)
                    over = True
                    self._waiters = [x for x in self._waiters if x is not w]
                    st["overflow"] += 1
                    self._take(kind, key, time.monotonic())      # 넘친 호출도 도는 수에 든다(GLM 은 그만큼 바쁘다)
                    if time.monotonic() - self._said >= SAY_EVERY_S:
                        self._said, say = time.monotonic(), True
                        line = f"지금 도는 수 {self._total}, 역할 {dict(self._inflight)}"
            if over:
                if say:
                    _say(f"{kind} 호출이 {s.wait_s:g}초를 기다려 자리 없이 보냈다(넘침 — {line}) — 늘 이러면 LLM_GATE_LIMITS · "
                         "LLM_GATE_TOTAL 을 다시 본다")
                return
        except BaseException:
            with self._lock:
                if w.granted:
                    self._drop(key)          # 얻은 직후 취소 — 자리를 돌려주고 다음을 들인다
                    self._grant(time.monotonic())
                else:
                    self._waiters = [x for x in self._waiters if x is not w]
            raise
        with self._lock:
            st["waited"] += 1
            st["wait_ms_max"] = max(st["wait_ms_max"], int((time.monotonic() - w.t0) * 1000))

    def release(self, key) -> None:
        if self.s.mode == "off":
            return
        with self._lock:
            if self._drop(key):
                self._grant(time.monotonic())

    # ── 보이기 ──────────────────────────────────────────────────────────────────────────────────────────────────
    def health(self) -> dict:
        """/health.llm_gate — 설정 · 지금 도는 수 · 역할별 셈(이번 기동 뒤). 사람 · 글은 싣지 않는다."""
        with self._lock:
            s = self.s
            waiting: dict = {}
            for w in self._waiters:
                waiting[w.kind] = waiting.get(w.kind, 0) + 1
            kinds = {k: {**self._stats[k], "waiting": waiting.get(k, 0)} for k in PRIORITY if k in self._stats}
            return {"mode": s.mode, "total": s.total or None, "limits": dict(s.limits), "wait_s": s.wait_s,
                    "priority": list(PRIORITY), "inflight_total": self._total, "peak_total": self._peak_total,
                    "waiting_total": len(self._waiters), "reclaimed": self._reclaimed, "kinds": kinds}


GATE = Gate()
_TOLD = {"done": False}


def configure(env=os.environ) -> Settings:
    """기동 때 한 번 — 손잡이를 읽어 관문을 갈고 셈을 비운다(app.lifespan 이 LLM 을 짓기 전에 부른다)."""
    s = settings(env)
    GATE.configure(s)
    _TOLD["done"] = False
    return s


class _GateMixin:
    """관문을 두른 LLM 의 실제 요청 자리 — _agenerate · _astream 을 자리 얻기 · 돌려주기로 감싼다. try/finally 라 취소 · 실패 · 버려진 스트림(asyncio 가
    닫는다)에도 돌려준다. 콜백으로 하지 않은 까닭 — LangChain 1.x 의 비스트리밍 agenerate 는 바깥 태스크가 취소되면 끝 · 실패 콜백을 부르지 않는다
    (gather 를 기다리던 자리에서 CancelledError 가 그대로 올라간다 — 시험으로 확인, TS-18). 한 호출 안에서 _agenerate 가 _astream 을 부르면
    (streaming=True) 두 번 얻지 않는다(_IN)."""

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        if _IN.get() or GATE.s.mode == "off":
            return await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
        key = object()
        await GATE.acquire(key, usage_tokens.current()[1])
        tok = _IN.set(True)
        try:
            return await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
        finally:
            _IN.reset(tok)
            GATE.release(key)

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        if _IN.get() or GATE.s.mode == "off":
            async for chunk in super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs):
                yield chunk
            return
        key = object()
        await GATE.acquire(key, usage_tokens.current()[1])
        try:
            async for chunk in super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs):
                yield chunk
        finally:
            GATE.release(key)


_IN: contextvars.ContextVar = contextvars.ContextVar("hwax_llm_gate_in", default=False)
_CLASSES: dict = {}


def gated(cls):
    """off 면 cls 그대로. 켜져 있으면 관문을 두른 하위 클래스(이름 Gated<원래 이름> — isinstance 는 그대로) — 클래스마다 한 번 짓는다. 원래 클래스가
    _astream 을 갖지 않으면 감싸지 않는다(LangChain 이 '스트림을 지원한다' 로 읽지 않게)."""
    if GATE.s.mode == "off":
        return cls
    got = _CLASSES.get(cls)
    if got is None:
        from langchain_core.language_models.chat_models import BaseChatModel  # noqa: PLC0415

        body: dict = {"__module__": cls.__module__, "__doc__": cls.__doc__}
        if cls._astream is BaseChatModel._astream:
            body["_astream"] = cls._astream
        got = _CLASSES[cls] = type(f"Gated{cls.__name__}", (_GateMixin, cls), body)
    if not _TOLD["done"]:
        _TOLD["done"] = True
        s = GATE.s
        lim = ", ".join(f"{k}={v}" for k, v in s.limits.items()) or "없음"
        _say(f"공용 GLM 관문 {s.mode} — 전체 상한 {s.total or '없음'} · 역할 상한 {lim} · 기다림 "
             f"{f'{s.wait_s:g}초' if s.wait_s > 0 else '끝없이'} · 차례 {' > '.join(PRIORITY)}"
             + (" (세기만 — 기다리지 않는다)" if s.mode == "shadow" else ""))
    return got


def health() -> dict:
    return GATE.health()


__all__ = ["MODES", "PRIORITY", "Settings", "settings", "Gate", "GATE", "configure", "gated", "health"]
