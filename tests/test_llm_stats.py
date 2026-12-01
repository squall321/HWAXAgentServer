# LLM 서버별 지연 · 오류 · 도는 수 고리(llm_stats.py) — 서버마다 바르게 가르나 · 라우터 뒤 실제 서버로 옮기나 · 요청은 그대로인가 · 글은 안 싣나
"""HWAXPortal docs/ops-dashboard M5. 수집기는 LLM 서버의 /metrics 를 바로 읽으므로, 이 고리는 부르는 쪽에서만 보이는 것(연결 거부 · 시간 초과 · 400 ·
라우터 뒤 어느 서버가 받았나 · 지금 HWAX 가 몇 건을 걸었나)을 낸다. 망은 이 시험이 루프백 빈 포트에 띄운 가짜 OpenAI 꼴 서버뿐이다.

  실행:  .venv/bin/python -m pytest tests/test_llm_stats.py -q
"""
import asyncio
import http.server
import json
import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from langchain_openai import ChatOpenAI  # noqa: E402

import llm_stats as ls  # noqa: E402

CANARY = "CANARY-llm-stats-3f9a"       # 오류 본문에만 심는 표식 — 건강 칸에 있으면 실패다
ROUTER = "198.51.100.1:8730"           # 설정 주소(라우터) — 문서용 대역의 지어낸 주소
UPSTREAM = "203.0.113.7:8000"          # 라우터가 알려 주는 실제 서버


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Fake(http.server.BaseHTTPRequestHandler):
    """가짜 OpenAI 호환 서버 — mode: ok(라우터 머리 있음) · plain(머리 없음) · 500 · 400 · slow(머리 앞에서 오래 쉰다)."""
    mode = "ok"

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)))
        mode = type(self).mode
        if mode == "slow":
            time.sleep(3)
        if mode in ("500", "400"):
            raw = json.dumps({"error": {"message": f"실패 {CANARY}", "type": "x"}}).encode()
            self.send_response(int(mode))
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if body.get("stream"):
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            if mode == "ok":
                self.send_header(ls.UPSTREAM_HEADER, UPSTREAM)
            self.end_headers()
            for piece, fin in (("조각", None), (" 끝", None), ("", "stop")):
                ch = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "fake-model",
                      "choices": [{"index": 0, "delta": {"content": piece} if piece else {}, "finish_reason": fin}]}
                self.wfile.write(f"data: {json.dumps(ch)}\n\n".encode())
                self.wfile.flush()
                time.sleep(0.02)
            self.wfile.write(b"data: [DONE]\n\n")
            return
        raw = json.dumps({"id": "x", "object": "chat.completion", "created": 0, "model": "fake-model",
                          "choices": [{"index": 0, "message": {"role": "assistant", "content": "답"}, "finish_reason": "stop"}]}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        if mode == "ok":
            self.send_header(ls.UPSTREAM_HEADER, UPSTREAM)
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


@pytest.fixture
def fake():
    _Fake.mode = "ok"
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Fake)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


@pytest.fixture(autouse=True)
def _clean():
    ls._reset_for_tests()
    yield
    ls._reset_for_tests()


def _llm(port: int, timeout: float = 30) -> ChatOpenAI:
    return ChatOpenAI(base_url=f"http://127.0.0.1:{port}/v1", api_key="EMPTY", model="fake-model",
                      timeout=httpx.Timeout(timeout, connect=5), max_retries=0)


def _srv(name: str) -> dict:
    return ls.health()["servers"][name]


def test_라우터_뒤_실제_서버로_옮겨_적고_첫_조각_끝까지를_센다(fake):
    llm = ls.instrument(_llm(fake), ROUTER)

    async def go():
        return [c async for c in llm.astream("질문")], await llm.ainvoke("두 번째")
    asyncio.run(go())
    up = _srv(UPSTREAM)
    assert up["via"] == [ROUTER] and up["inflight"] == 0 and up["calls"] == 2 and up["ok"] == 2 and up["errors"] == 0
    assert up["first_ms"]["n"] == 1 and up["first_ms"]["p50"] is not None, "흘려 받는 호출만 첫 조각이 있다"
    assert up["total_ms"]["n"] == 2 and up["total_ms"]["p95"] >= up["total_ms"]["p50"] >= 0
    r = _srv(ROUTER)
    assert r["inflight"] == 0 and r["calls"] == 0, "라우터 칸에 도는 수가 남지 않는다(실제 서버로 옮겼다)"


def test_머리가_없으면_설정_주소의_서버로_센다(fake):
    _Fake.mode = "plain"
    llm = ls.instrument(_llm(fake), "192.0.2.5:18800")
    asyncio.run(llm.ainvoke("질문"))
    s = _srv("192.0.2.5:18800")
    assert s["via"] is None and s["ok"] == 1 and s["first_ms"]["n"] == 0 and s["total_ms"]["n"] == 1


@pytest.mark.parametrize("mode,kind,status", [("500", "http_5xx", 500), ("400", "http_4xx", 400)])
def test_HTTP_오류는_종류_상태만_남기고_문구는_싣지_않는다(fake, mode, kind, status):
    _Fake.mode = mode
    llm = ls.instrument(_llm(fake), "192.0.2.5:18800")
    with pytest.raises(Exception):
        asyncio.run(llm.ainvoke("질문"))
    s = _srv("192.0.2.5:18800")
    assert s["errors"] == 1 and s["ok"] == 0 and s["error_kinds"] == {kind: 1} and s["inflight"] == 0
    assert s["last_error"]["kind"] == kind and s["last_error"]["status"] == status and s["last_error"]["at"] > 0
    assert s["total_ms"]["n"] == 0, "끝까지 지연은 성공한 호출만"
    assert CANARY not in json.dumps(ls.health(), ensure_ascii=False), "오류 본문 · 문구는 싣지 않는다"


def test_연결_거부와_시간_초과를_가른다(fake):
    refused = ls.instrument(_llm(_free_port()), "192.0.2.9:1")
    with pytest.raises(Exception):
        asyncio.run(refused.ainvoke("질문"))
    assert _srv("192.0.2.9:1")["error_kinds"] == {"connect": 1}
    _Fake.mode = "slow"
    slow = ls.instrument(_llm(fake, timeout=0.3), "192.0.2.5:18800")
    with pytest.raises(Exception):
        asyncio.run(slow.ainvoke("질문"))
    s = _srv("192.0.2.5:18800")
    assert s["error_kinds"] == {"timeout": 1} and s["inflight"] == 0


def test_취소는_오류가_아니고_도는_수는_호출_중에만_보인다(fake):
    """LangChain 의 agenerate 는 바깥에서 취소되면 끝 · 오류 콜백을 부르지 않는다 — 그 태스크가 끝날 때 취소로 닫는다(도는 수가 남지 않는다)."""
    _Fake.mode = "slow"
    llm = ls.instrument(_llm(fake), "192.0.2.5:18800")
    seen = []

    async def go():
        t = asyncio.create_task(llm.ainvoke("느린 질문"))
        for _ in range(100):
            await asyncio.sleep(0.02)
            if _srv("192.0.2.5:18800")["inflight"] == 1:
                seen.append(1)
                break
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
    asyncio.run(go())
    s = _srv("192.0.2.5:18800")
    assert seen == [1], "도는 동안 1"
    assert s["inflight"] == 0 and s["cancelled"] == 1 and s["errors"] == 0 and s["calls"] == 1 and s["last_error"] is None


def test_창_밖의_호출은_세지_않고_마지막_오류는_남는다(fake):
    _Fake.mode = "500"
    llm = ls.instrument(_llm(fake), "192.0.2.5:18800")
    with pytest.raises(Exception):
        asyncio.run(llm.ainvoke("질문"))
    later = ls.health(now=time.monotonic() + ls.WINDOW_S + 1)["servers"]["192.0.2.5:18800"]
    assert later["calls"] == 0 and later["errors"] == 0 and later["last_error"]["status"] == 500


def test_서버_칸은_상한을_넘으면_한_칸에_모은다():
    rec = ls._recorder_class()
    for i in range(ls.SERVERS_MAX + 5):
        r = rec(f"192.0.2.{i}:1")

        async def one():
            r.on_chat_model_start({}, [[]], run_id=f"r{i}")
            r.on_llm_end(None, run_id=f"r{i}")
        asyncio.run(one())
    names = set(ls.health()["servers"])
    assert len(names) == ls.SERVERS_MAX + 1 and ls.OTHER in names and ls.health()["servers"][ls.OTHER]["ok"] == 5


def test_붙여도_LLM_요청은_한_바이트도_바뀌지_않는다(monkeypatch):
    def sent(llm) -> list:
        seen = []

        async def _send(_self, request, **_kw):
            seen.append((request.method, str(request.url), request.content,
                         sorted((k, v) for k, v in request.headers.items() if k not in ("x-stainless-retry-count",))))
            return httpx.Response(200, json={"id": "x", "object": "chat.completion", "created": 0, "model": "m",
                                             "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                                                          "finish_reason": "stop"}]}, request=request)
        monkeypatch.setattr(httpx.AsyncClient, "send", _send)
        asyncio.run(llm.ainvoke([("system", "s"), ("human", "안녕")]))
        return seen
    port = _free_port()
    off = sent(_llm(port))
    on = sent(ls.instrument(_llm(port), ROUTER))
    assert on == off
    assert json.loads(off[0][2]).get("stream") in (None, False), "스트리밍 콜백이 아니다 — 비스트리밍 호출은 그대로"


def test_기동_절차가_만든_LLM_에_서버별_기록기가_붙고_건강_칸에_실린다(monkeypatch):
    import app as a  # noqa: PLC0415
    from test_llm_limits import _boot  # noqa: PLC0415 — 기동 절차를 실제로 연다(그 시험의 도우미)
    st = _boot(monkeypatch)
    for llm in (st.llm, st.delib_llm, st.mk_delib_llm(7200.0)):
        assert "LlmStatsRecorder" in [type(c).__name__ for c in llm.callbacks or []]
        assert ls.aon_response in llm.root_async_client._client.event_hooks["response"]
    h = TestClient(a.app).get("/health").json()["llm_servers"]
    assert h["window_s"] == ls.WINDOW_S and isinstance(h["servers"], dict)
