# LLM 서버마다(설정 주소 · 라우터 뒤의 실제 서버) 이 서버가 부른 호출의 지연(첫 조각 · 끝까지) · 오류 · 지금 도는 수를 최근 창으로 쥐고 /health 에 낸다(HWAXPortal docs/ops-dashboard M5)
"""수집기(HWAXPortal infra/llm-status)는 LLM 서버의 /metrics 를 바로 읽는다 — 서버 안의 줄 · 첫 토큰 · 끝까지다. 그 숫자에 없는 것이 이쪽에 있다:
연결 거부 · 시간 초과 · 400(창이 모자라다) 같은 **부르는 쪽에서만 보이는 실패**, 묶음 주소 · 라우터를 지나는 동안의 기다림, 그리고 HWAX 가 지금 그 서버에
몇 건을 걸어 두었나. 그래서 에이전트 서버가 부른 호출을 서버마다 셈해 둔다(늘 켜져 있다 — 요청은 한 바이트도 바뀌지 않는다).

  · 서버 — 그 LLM 의 설정 주소의 호스트:포트(call_trace.server_label). LLM 라우터를 지나면 라우터가 단 응답 머리(x-hwax-llm-upstream)의 서버로
    옮겨 적고 via 에 라우터를 남긴다. 머리는 LangChain 이 만든 httpx 클라이언트에 응답 고리만 달아 읽는다(call_trace 와 같은 자리 · 새 클라이언트 없음).
  · 호출 — LangChain 콜백(run_inline)으로 시작 · 첫 조각(흘려 받는 호출만) · 끝 · 오류를 본다. 프롬프트 · 답 글은 열지 않는다. 끝 콜백 없이 버려진
    호출(바깥 취소 — agenerate 는 그때 on_llm_error 를 부르지 않는다)은 그 태스크가 끝날 때 '취소' 로 닫는다(call_trace 의 _abandon 과 같은 까닭).
  · 창 — LLM_STATS_WINDOW_S(기본 900초) 안에 끝난 호출만 센다. 서버마다 끝난 호출 RING_MAX 건까지(넘치면 오래된 것부터). 서버 수는 SERVERS_MAX.
  · 셈 비용 — 호출마다 사전 몇 번 · 잠금 한 번, 첫 조각은 조각마다 사전 조회 한 번. 분위수는 /health 가 물을 때만 잰다.
  · 오류 종류 — timeout · connect · http_4xx · http_5xx · other. 취소(cancelled)는 오류로 세지 않는다(사람이 멈춤 · 좌석 시간 초과 · 연결 끊김).
    마지막 오류는 종류 · HTTP 상태 · 예외 이름 · 시각만(문구는 싣지 않는다 — 주소 · 본문이 들 수 있다).

이 모듈은 표준 라이브러리만 맨 위에서 읽는다 — langchain_core 는 기록기를 지을 때 읽는다(call_trace · usage_tokens 와 같다).
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import math
import os
import re
import threading
import time
from collections import deque

UPSTREAM_HEADER = "x-hwax-llm-upstream"   # LLM 라우터가 실제로 보낸 서버를 알리는 응답 머리(call_trace.UPSTREAM_HEADER 와 같다)
RING_MAX = 2048                           # 서버마다 끝난 호출 기록의 상한
SERVERS_MAX = 32                          # 서버 수 상한 — 넘치면 '(other)' 한 칸에 모은다
OPEN_MAX = 4096                           # 끝을 못 본 호출 기록의 상한(태스크 없이 도는 동기 호출이 끊기면 남는다 — 오래된 것부터 버린다)
OTHER = "(other)"
_ID = re.compile(r"[A-Za-z0-9_.:\[\]-]{1,120}")
_CUR: contextvars.ContextVar = contextvars.ContextVar("hwax_llm_stats_call", default=None)
_LOCK = threading.Lock()                  # 콜백(이벤트 루프) · 동기 호출 스레드 · /health 가 함께 만진다
_SRV: dict[str, dict] = {}                # 서버 → {"ring": deque[(끝 monotonic, 종류|None, 첫 조각 ms|None, 끝까지 ms)], "inflight", "via", "last_error"}


def _window() -> float:
    try:
        w = float(os.environ.get("LLM_STATS_WINDOW_S", "") or 900)
    except ValueError:
        w = 900.0
    return min(max(w, 60.0), 86400.0) if math.isfinite(w) else 900.0


WINDOW_S = _window()


def _clean(v) -> str | None:
    return v if isinstance(v, str) and _ID.fullmatch(v) else None


def _bucket(server: str) -> dict:
    """그 서버의 칸(잠금 안에서 부른다)."""
    b = _SRV.get(server)
    if b is None:
        if len(_SRV) >= SERVERS_MAX and server != OTHER:
            return _bucket(OTHER)
        b = _SRV[server] = {"ring": deque(maxlen=RING_MAX), "inflight": 0, "via": set(), "last_error": None}
    return b


class _Call:
    __slots__ = ("server", "at", "t0", "first", "done", "task", "cb", "owner", "run_id")

    def __init__(self, server: str):
        self.server = self.at = server        # at — 지금 도는 수를 쥔 서버(라우터 머리가 오면 실제 서버로 옮긴다)
        self.t0 = time.monotonic()
        self.first = None
        self.done = False
        self.task = self.cb = self.owner = self.run_id = None


def _inner(exc: BaseException) -> BaseException:
    """anyio TaskGroup 이 싼 예외는 안쪽 첫 예외로(call_trace._inner 와 같다)."""
    for _ in range(8):
        inner = getattr(exc, "exceptions", None)
        if not isinstance(inner, (list, tuple)) or not inner or not isinstance(inner[0], BaseException):
            break
        exc = inner[0]
    return exc


def _status(exc: BaseException) -> int | None:
    for v in (getattr(exc, "status_code", None), getattr(getattr(exc, "response", None), "status_code", None)):
        if isinstance(v, int) and not isinstance(v, bool):
            return v
    return None


def classify(exc: BaseException | None) -> tuple[str | None, int | None, str | None]:
    """(종류, HTTP 상태, 예외 이름). 종류 None 은 성공 · 'cancelled' 는 오류가 아니다. 이름으로만 가른다(openai · httpx · anthropic 을 읽어 들이지 않는다)."""
    if exc is None:
        return None, None, None
    e = _inner(exc)
    name = type(e).__name__
    if isinstance(e, (asyncio.CancelledError, GeneratorExit, KeyboardInterrupt)):
        return "cancelled", None, name
    st = _status(e)
    if st is not None:
        return ("http_5xx" if st >= 500 else "http_4xx"), st, name
    low = name.lower()
    if isinstance(e, TimeoutError) or "timeout" in low:
        return "timeout", None, name
    if isinstance(e, ConnectionError) or "connect" in low:
        return "connect", None, name
    return "other", None, name


def _finish(c: _Call, exc: BaseException | None) -> None:
    if c.done:
        return
    c.done = True
    if c.task is not None and c.cb is not None:
        try:
            c.task.remove_done_callback(c.cb)
        except Exception:  # noqa: BLE001
            pass
    c.task = c.cb = None
    if c.owner is not None:
        c.owner._open.pop(c.run_id, None)
    try:
        now = time.monotonic()
        kind, st, name = classify(exc)
        total = (now - c.t0) * 1000.0
        first = None if c.first is None else (c.first - c.t0) * 1000.0
        with _LOCK:
            b = _bucket(c.at)
            b["inflight"] = max(0, b["inflight"] - 1)
            b["ring"].append((now, kind, first, total))
            if kind not in (None, "cancelled"):
                b["last_error"] = {"kind": kind, "status": st, "error": name, "at": time.time()}
    except Exception:  # noqa: BLE001 — 셈이 LLM 호출을 건드리지 않는다
        pass


def _task_done(c: _Call, _task) -> None:
    _finish(c, asyncio.CancelledError())


def on_response(response) -> None:
    """httpx 응답 고리 — 라우터가 단 실제 서버로 지금 도는 수를 옮긴다. 이 문맥의 호출이 없거나 끝났으면 아무것도 하지 않는다."""
    c = _CUR.get()
    if c is None or c.done:
        return
    try:
        up = _clean(response.headers.get(UPSTREAM_HEADER))
        if up is None or up == c.at:
            return
        with _LOCK:
            old = _bucket(c.at)
            old["inflight"] = max(0, old["inflight"] - 1)
            nb = _bucket(up)
            nb["inflight"] += 1
            nb["via"].add(c.server)
        c.at = up
    except Exception:  # noqa: BLE001
        pass


async def aon_response(response) -> None:
    on_response(response)


@functools.lru_cache(maxsize=None)
def _recorder_class():
    """기록기(LangChain 콜백) — 처음 쓸 때 짓는다. 스트리밍 콜백이 아니다(붙여도 비스트리밍 호출은 비스트리밍 그대로다). 글은 열지 않는다."""
    from langchain_core.callbacks import BaseCallbackHandler

    class LlmStatsRecorder(BaseCallbackHandler):
        run_inline = True       # 부른 태스크 안에서 곧바로 — 지금 호출(_CUR)이 그 태스크의 문맥이다
        raise_error = False

        def __init__(self, server: str):
            self.server = server
            self._open: dict = {}

        def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs):
            try:
                prev = _CUR.get()
                if prev is not None and not prev.done:
                    _finish(prev, asyncio.CancelledError())   # 같은 문맥의 호출은 차례로 돈다 — 앞 호출이 끝나지 않았으면 버려진 것이다
                c = _Call(self.server)
                c.owner, c.run_id = self, run_id
                if len(self._open) >= OPEN_MAX:
                    old = self._open.pop(next(iter(self._open)), None)
                    if old is not None:
                        _finish(old, asyncio.CancelledError())
                self._open[run_id] = c
                with _LOCK:
                    _bucket(c.at)["inflight"] += 1
                _CUR.set(c)
                try:
                    task = asyncio.current_task()
                except RuntimeError:        # 이벤트 루프 밖(동기 호출)
                    task = None
                if task is not None:
                    c.task, c.cb = task, functools.partial(_task_done, c)
                    task.add_done_callback(c.cb)
            except Exception:  # noqa: BLE001
                pass

        def on_llm_new_token(self, token, *, run_id, **kwargs):
            c = self._open.get(run_id)
            if c is not None and c.first is None:
                c.first = time.monotonic()

        def on_llm_end(self, response, *, run_id, **kwargs):
            c = self._open.get(run_id)
            if c is not None:
                _finish(c, None)

        def on_llm_error(self, error, *, run_id, **kwargs):
            c = self._open.get(run_id)
            if c is not None:
                _finish(c, error if isinstance(error, BaseException) else RuntimeError(str(error)[:40]))

    return LlmStatsRecorder


def _hook_client(client, hook) -> None:
    hooks = getattr(client, "event_hooks", None)
    if not isinstance(hooks, dict) or hook in (hooks.get("response") or []):
        return
    client.event_hooks = {"request": list(hooks.get("request") or []), "response": [*(hooks.get("response") or []), hook]}


def instrument(llm, server: str):
    """그 LLM 에 기록기(콜백)를 붙이고 그 LLM 의 httpx 클라이언트에 응답 고리를 단다 — 요청은 바뀌지 않는다. 붙이지 못하면 그대로 돌려준다."""
    if llm is None:
        return llm
    try:
        cbs = getattr(llm, "callbacks", None)
        if cbs is None or isinstance(cbs, list):
            llm.callbacks = [*(cbs or []), _recorder_class()(_clean(server) or "?")]
        else:
            return llm
        _hook_client(getattr(getattr(llm, "root_async_client", None), "_client", None), aon_response)
        _hook_client(getattr(getattr(llm, "root_client", None), "_client", None), on_response)
    except Exception as exc:  # noqa: BLE001
        print(f"[llm-stats] ⚠ LLM 에 기록기를 붙이지 못했다({type(exc).__name__}) — 그 LLM 의 호출은 서버별 현황에 들지 않는다", flush=True)
    return llm


class Failed(Exception):
    """직접 부르는 길이 받은 실패 — HTTP 상태를 classify 가 읽게 status_code 를 단다."""

    def __init__(self, status_code: int | None = None, name: str = "Failed"):
        super().__init__(name)
        self.status_code = status_code


def begin(server: str) -> _Call:
    """LangChain 밖에서 httpx 로 직접 부르는 호출 하나(PC 에이전트 GLM 길 — anthropic_compat, HWAXPortal docs/local-workspace)를 연다 — 지금 도는 수를
    올린다. 끝은 반드시 end 로 닫는다(두 번 불려도 한 번만 센다). 콜백 기록기와 같은 칸 · 같은 창에 든다."""
    c = _Call(_clean(server) or "?")
    try:
        with _LOCK:
            _bucket(c.at)["inflight"] += 1
    except Exception:  # noqa: BLE001 — 셈이 호출을 건드리지 않는다
        pass
    return c


def first(c: _Call | None) -> None:
    """첫 조각을 받았다(흘려 받는 호출만)."""
    if c is not None and c.first is None and not c.done:
        c.first = time.monotonic()


def moved(c: _Call | None, response) -> None:
    """응답 머리 — 라우터가 단 실제 서버로 지금 도는 수를 옮긴다(on_response 와 같은 셈)."""
    if c is None or c.done:
        return
    try:
        up = _clean(response.headers.get(UPSTREAM_HEADER))
        if up is None or up == c.at:
            return
        with _LOCK:
            old = _bucket(c.at)
            old["inflight"] = max(0, old["inflight"] - 1)
            nb = _bucket(up)
            nb["inflight"] += 1
            nb["via"].add(c.server)
        c.at = up
    except Exception:  # noqa: BLE001
        pass


def end(c: _Call | None, exc: BaseException | None = None) -> None:
    """호출을 닫는다 — exc 없음은 성공, CancelledError 는 취소(오류로 세지 않는다), Failed(status_code) 는 HTTP 오류."""
    if c is not None:
        _finish(c, exc)


def _q(xs: list[float], p: float) -> int | None:
    """가장 가까운 순위의 분위수(ms 정수). 비면 None."""
    if not xs:
        return None
    return int(round(xs[min(len(xs) - 1, max(0, math.ceil(p * len(xs)) - 1))]))


def _dist(xs: list[float]) -> dict:
    xs = sorted(xs)
    return {"n": len(xs), "p50": _q(xs, 0.5), "p95": _q(xs, 0.95)}


def health(now: float | None = None) -> dict:
    """/health.llm_servers — 창(초)과 서버마다 지금 도는 수 · 창 안에 끝난 호출(성공 · 오류 · 취소) · 오류 종류 · 첫 조각과 끝까지(성공한 호출, ms) ·
    마지막 오류(종류 · 상태 · 예외 이름 · 시각 — 창과 상관없이 마지막 것). 오래된 기록은 여기서 걷는다."""
    t = time.monotonic() if now is None else now
    cut = t - WINDOW_S
    out = {}
    with _LOCK:
        for server, b in _SRV.items():
            ring = b["ring"]
            while ring and ring[0][0] < cut:
                ring.popleft()
            rows = list(ring)
            kinds: dict[str, int] = {}
            for _t, k, _f, _tot in rows:
                if k is not None:
                    kinds[k] = kinds.get(k, 0) + 1
            ok = [r for r in rows if r[1] is None]
            cancelled = kinds.pop("cancelled", 0)
            out[server] = {"inflight": b["inflight"], "via": sorted(b["via"]) or None, "calls": len(rows), "ok": len(ok),
                           "errors": sum(kinds.values()), "cancelled": cancelled, "error_kinds": kinds,
                           "first_ms": _dist([r[2] for r in ok if r[2] is not None]), "total_ms": _dist([r[3] for r in ok]),
                           "last_error": dict(b["last_error"]) if b["last_error"] else None}
    return {"window_s": WINDOW_S, "servers": out}


def _reset_for_tests() -> None:
    with _LOCK:
        _SRV.clear()


__all__ = ["instrument", "health", "classify", "on_response", "aon_response", "WINDOW_S", "UPSTREAM_HEADER"]
