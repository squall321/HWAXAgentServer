# 웹 챗 「내 PC 폴더」(HWAXPortal docs/local-workspace §2) — local_* 가 사건을 내고 POST /local/result 의 답을 기다렸다 모델에 주는 왕복과 그 둘레를 본다
"""받아들이는 기준(PLAN §2.2 · §2.3, LW-2 ~ LW-5 · LW-11 ~ LW-13).

  · 왕복 — 도구가 SSE local_call {id, op, args, timeout_s} 를 내고(자기검증 감싸개를 켜도 곧바로), 결과 창구의 답이 그 도구의 결과가 된다. 기다리는
    동안 ping 이 흐른다. 못 받으면 기한 뒤 까닭을 결과로 주고 턴은 이어 간다.
  · 결과 창구 — 모르는 id · 기한 지남 · 다른 사람의 호출은 같은 404 unknown_call, 두 번째 답은 409 already. 글 길이 상한이 없다.
  · 묶기 — 폴더가 있는 턴만. 쓰기를 끈 턴은 local_write · local_download 가 없고 local_upload 는 늘 있다. 폴더 없는 턴의 에이전트 캐시 열쇠는 종전
    그대로다. 띵킹 · 심의 · 루틴은 폴더 맥락을 세우지 않는다. 확인 관문(HA-29)은 local_* 를 막지 않는다.
  · 크기 — 상한을 두지 않는다. 창을 넘는 결과는 루프 맞추기(_loop_fit_prompt)가 줄이고 loop_results_cut 으로 알린다.

게이트웨이는 붙이지 않는다(연결 없음 — local_* 는 게이트웨이 도구가 아니다). 모델은 대본대로 부르는 가짜다(tests/test_ui_host_ha20 의 꼴).
"""
import asyncio
import hashlib
import json
import re
import sys
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult  # noqa: E402
from pydantic import Field  # noqa: E402

import app as a  # noqa: E402
import deliberation as d  # noqa: E402
import local_folder as lf  # noqa: E402

_REAL_AGENT_FOR = a._agent_for
USER = "u1@corp.example"
READ_FOUR = {"local_list", "local_read", "local_search", "local_upload"}
WRITE_TWO = {"local_write", "local_download"}


@pytest.fixture(autouse=True)
def _iso(monkeypatch):
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CHAT_AUTO_RETRY", "0")
    monkeypatch.setattr(lf, "ON", True)
    monkeypatch.setattr(lf, "_CALLS", {})
    monkeypatch.setattr(lf, "_STAT", {"calls": 0, "timeouts": 0, "rejected": 0})
    monkeypatch.setattr(a, "_ctx_cache", {"n": 1_048_576, "src": "server"})
    # 도구 지도는 받아 둔 것으로 — 떠 있는 게이트웨이(/tools-map)에 묻지 않게
    monkeypatch.setattr(a, "_TOOLS_MAP_CACHE", {"at": time.time(), "routine_read": None, "areas": {}, "area_meta": {},
                                                "map": {"plain_lookup": "fake-app"}})
    d._evid_cache.clear()
    yield
    d._evid_cache.clear()


class _Script(BaseChatModel):
    """대본대로 부르는 모델 — steps 원소는 [(도구, 인자) …] 이거나 글. 받은 메시지 · 묶인 도구 이름을 적는다."""

    steps: list = Field(default_factory=list)
    seen: list = Field(default_factory=list)
    bound: list = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "local-folder-script"

    def bind_tools(self, tools, **_kw):
        self.bound.append({getattr(t, "name", "") for t in tools})
        return self

    def _generate(self, messages, stop=None, run_manager=None, **_kw):
        self.seen.append(list(messages))
        step = self.steps[min(len(self.seen), len(self.steps)) - 1]
        msg = (AIMessage(content=step) if isinstance(step, str) else
               AIMessage(content="", tool_calls=[{"name": n, "args": ar, "id": f"c{len(self.seen)}_{i}"} for i, (n, ar) in enumerate(step)]))
        return ChatResult(generations=[ChatGeneration(message=msg)])

    def _stream(self, messages, stop=None, run_manager=None, **kw):
        msg = self._generate(messages, stop, run_manager, **kw).generations[0].message
        yield ChatGenerationChunk(message=AIMessageChunk(content=msg.content, tool_call_chunks=[
            {"name": c["name"], "args": json.dumps(c["args"], ensure_ascii=False), "id": c["id"], "index": i}
            for i, c in enumerate(msg.tool_calls)]))


def _state(llm, connections=None):
    return types.SimpleNamespace(llm=llm, connections=connections or {}, agent_cache={}, tool_degraded={}, tool_load_error={},
                                 tool_snapshot={})


def _wire(monkeypatch, llm):
    """앱이 실제로 만드는 길(_agent_for)로 에이전트를 짓는다 — 게이트웨이 연결만 없다."""
    state = _state(llm)

    async def built(_app, groups, *args, **kw):
        return await _REAL_AGENT_FOR(types.SimpleNamespace(state=state), groups, *args, **kw)

    monkeypatch.setattr(a, "_agent_for", built)
    return state


def _req(write=False, folder=True, **kw):
    kw.setdefault("message", "폴더의 docs/a.txt 를 읽어줘")
    return a.ChatRequest(groups=["portal-admin"], history=[], user_email="U1@corp.example",
                         local_folder={"name": "내 프로젝트", "write": write} if folder else None, **kw)


def _post(client, data, **over):
    body = {"id": data["id"], "user_email": USER, "ok": True, "text": "", "error": ""}
    body.update(over)
    return client.post("/local/result", json=body)


async def _drive(req, answer=None, ping=False):
    """챗 한 턴을 돌리며 local_call 이 오면 answer(client, data) 로 결과 창구를 부른다 — 같은 이벤트 루프(httpx ASGI)라 도구의 Future 를 그 자리에서
    넘긴다. 답은 따로 태스크로 돌린다 — 브라우저처럼 스트림을 계속 읽는 동안 답한다(그래야 기다리는 동안의 ping 이 보인다)."""
    stream = a._agent_stream(a.app, req)
    if ping:
        stream = a._pinged_stream(stream)
    out, jobs = [], []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=a.app), base_url="http://agent") as client:
        async for chunk in stream:
            ev, data = a._sse_parse(chunk)
            out.append((ev, data))
            if ev == "local_call" and answer is not None:
                jobs.append(asyncio.create_task(answer(client, data)))
        await asyncio.gather(*jobs)
    return out


def _tool_msgs(llm) -> list:
    return [m for m in llm.seen[-1] if isinstance(m, ToolMessage)]


# ── 왕복 ───────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("self_check", ["0", "1"])
def test_왕복_사건을_내고_결과_창구의_답이_도구_결과가_된다(monkeypatch, self_check):
    """자기검증 감싸개를 켜도 local_call 은 붙잡히지 않고 곧바로 나간다 — 붙잡혔다면 답을 넣을 수 없어 이 시험이 기한까지 걸린다."""
    monkeypatch.setenv("CHAT_SELF_CHECK", self_check)
    monkeypatch.setattr(a, "_self_check_skip", lambda *_a, **_k: True)       # 검토자 호출은 이 시험의 몫이 아니다(감싸개는 그대로 돈다)
    llm = _Script(steps=[[("local_read", {"path": "docs\\a.txt"})], "읽었습니다."])
    _wire(monkeypatch, llm)
    got = []

    async def answer(client, data):
        r = await _post(client, data, text="FILE BODY 4242")
        got.append((r.status_code, r.json()))

    evs = asyncio.run(_drive(_req(), answer))
    calls = [dd for ev, dd in evs if ev == "local_call"]
    assert len(calls) == 1, evs
    c = calls[0]
    assert set(c) == {"id", "op", "args", "timeout_s"} and re.fullmatch(r"[0-9a-f]{32}", c["id"]), c
    assert (c["op"], c["args"], c["timeout_s"]) == ("read", {"path": "docs/a.txt", "offset": 0, "limit": 0}, 60), "'\\' 는 '/' 로 읽는다"
    assert got == [(200, {"ok": True})]
    assert _tool_msgs(llm)[-1].content == "FILE BODY 4242"
    names = [ev for ev, _ in evs]
    done = next(i for i, (ev, dd) in enumerate(evs) if ev == "status" and dd.get("step") == "도구 완료: local_read")
    assert names.index("local_call") < done < names.index("result"), "사건은 도구가 끝나기 전에 나간다"
    assert next(dd for ev, dd in evs if ev == "result")["content"].startswith("읽었습니다.")
    assert lf.health() == {"on": True, "pending": 0, "calls": 1, "timeouts": 0, "rejected": 0}
    # 턴 안내 한 줄 — 쓰기를 끈 턴(올리기는 있다 · 쓰기 · 받기는 꺼져 있다고 말한다)
    head = "\n".join(str(m.content) for m in llm.seen[0])
    assert "[PC 폴더 — 사람이 열었다]" in head and "「내 프로젝트」" in head and "local_upload" in head
    assert "local_write" not in head and "쓰기 · 받기는 꺼져 있다" in head and "올리기 카드" in head


def test_기다리는_동안_ping_이_흐른다(monkeypatch):
    """중계의 침묵 한도(포털 AGENT_CHAT_IDLE_TIMEOUT_S)에 걸리지 않게 — 브라우저가 늦게 답하는 동안에도 ping 이 나간다(LW-2)."""
    monkeypatch.setattr(a, "DELIB_HEARTBEAT_S", 0.05)
    llm = _Script(steps=[[("local_list", {"depth": 9})], "훑었습니다."])
    _wire(monkeypatch, llm)

    async def answer(client, data):
        await asyncio.sleep(0.4)
        await _post(client, data, text="a.txt 12\nsub/")

    evs = asyncio.run(_drive(_req(), answer, ping=True))
    names = [ev for ev, _ in evs]
    lc = names.index("local_call")
    assert next(dd for ev, dd in evs if ev == "local_call")["args"] == {"path": "", "depth": 3}, "depth 는 1 ~ 3 으로 묶는다"
    done = next(i for i, (ev, dd) in enumerate(evs) if ev == "status" and dd.get("step") == "도구 완료: local_list")
    assert "ping" in names[lc:done], names


def test_기한이_지나면_까닭을_결과로_주고_턴은_이어_간다(monkeypatch):
    monkeypatch.setattr(lf, "TIMEOUT_S", {**lf.TIMEOUT_S, "read": 0.2})
    monkeypatch.setattr(lf, "GRACE_S", 0)
    llm = _Script(steps=[[("local_read", {"path": "a.txt"})], "브라우저가 답하지 않았습니다."])
    _wire(monkeypatch, llm)
    seen_id = []

    async def answer(_client, data):
        seen_id.append(data["id"])          # 답하지 않는다(탭이 떠났다)

    evs = asyncio.run(_drive(_req(), answer))
    tm = _tool_msgs(llm)[-1].content
    assert tm.startswith(lf.FAIL_MARK) and "브라우저가 답하지 않았다" in tm and "폴더 창이 닫혔거나 탭이 떠났다" in tm, tm
    fail = [dd for ev, dd in evs if ev == "status" and dd.get("step") == "도구 완료: local_read"]
    assert fail and fail[0]["ok"] is False, "실패 머리(✖)라 화면이 실패로 그린다"
    assert next(dd for ev, dd in evs if ev == "result")["content"].startswith("브라우저가 답하지 않았습니다.")
    assert (lf.health()["timeouts"], lf.health()["pending"]) == (1, 0)
    # 늦은 답은 모르는 호출이다
    r = TestClient(a.app).post("/local/result", json={"id": seen_id[0], "user_email": USER, "ok": True, "text": "late"})
    assert (r.status_code, r.json()) == (404, {"code": "unknown_call"}) and lf.health()["rejected"] == 1


def test_다른_사람_모르는_id_두_번째_답(monkeypatch):
    """다른 사람의 호출 · 모르는 id 는 같은 404(있는지 가르지 않는다), 두 번째 답은 409. 거절한 답은 rejected 로 센다."""
    llm = _Script(steps=[[("local_search", {"query": "  Torque ", "glob": "*.py"})], "찾았습니다."])
    _wire(monkeypatch, llm)
    got = []

    async def answer(client, data):
        for over in ({"user_email": "u2@corp.example", "text": "남의 답"}, {"id": "0" * 32, "text": "엉뚱한 id"},
                     {"user_email": " U1@CORP.example ", "text": "src/a.py:3: torque = 1"}, {"text": "두 번째"}):
            r = await _post(client, data, **over)
            got.append((r.status_code, r.json()))

    evs = asyncio.run(_drive(_req(), answer))
    assert got == [(404, {"code": "unknown_call"}), (404, {"code": "unknown_call"}), (200, {"ok": True}), (409, {"code": "already"})]
    c = next(dd for ev, dd in evs if ev == "local_call")
    assert (c["op"], c["args"], c["timeout_s"]) == ("search", {"query": "Torque", "glob": "*.py"}, 300)
    assert _tool_msgs(llm)[-1].content == "src/a.py:3: torque = 1", "사람이 맞는 첫 답만 도구에 간다"
    assert lf.health()["rejected"] == 3


def test_기한이_지난_호출은_모르는_호출이다():
    async def go():
        cid, _fut = lf._register(USER, "read", 0.01)
        await asyncio.sleep(0.05)
        return lf.resolve(cid, USER, True, "t")
    assert asyncio.run(go()) == "unknown"


def test_브라우저가_거절하면_그_까닭이_도구_결과다(monkeypatch):
    llm = _Script(steps=[[("local_read", {"path": "report.pptx"})], "못 읽었습니다."])
    _wire(monkeypatch, llm)

    async def answer(client, data):
        await _post(client, data, ok=False, error="브라우저가 못 읽는 형식 — 문서 추출 도우미로 .hwax.md 를 만들면 읽는다")

    asyncio.run(_drive(_req(), answer))
    tm = _tool_msgs(llm)[-1].content
    assert tm.startswith(lf.FAIL_MARK) and "PC 폴더 read 실패" in tm and ".hwax.md" in tm, tm


def test_결과_창구는_글_길이를_묻지_않고_선언하지_않은_칸은_거절한다():
    c = TestClient(a.app)
    r = c.post("/local/result", json={"id": "a" * 32, "user_email": USER, "ok": True, "text": "x" * 2_500_000})
    assert (r.status_code, r.json()) == (404, {"code": "unknown_call"}), "길이로 422 를 내지 않는다(LW-13) — 모르는 id 라 404"
    assert c.post("/local/result", json={"id": "a" * 32, "user_email": USER, "ok": True, "extra": 1}).status_code == 422


# ── 묶기 · 캐시 열쇠 ──────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("write", [False, True])
def test_쓰기를_끈_턴은_쓰기_받기가_없고_올리기는_늘_있다(monkeypatch, write):
    llm = _Script(steps=["답"])
    _wire(monkeypatch, llm)
    asyncio.run(_drive(_req(write=write)))
    local = {n for n in llm.bound[-1] if n.startswith("local_")}
    assert local == (READ_FOUR | WRITE_TWO if write else READ_FOUR), local


def test_폴더_없는_턴은_local_도구가_없고_안내도_없다(monkeypatch):
    llm = _Script(steps=["답"])
    _wire(monkeypatch, llm)
    asyncio.run(_drive(_req(folder=False)))
    assert not [n for b in llm.bound for n in b if n.startswith("local_")], "묶을 도구가 없으면 bind_tools 도 불리지 않는다(게이트웨이 없음)"
    assert "PC 폴더" not in "\n".join(str(m.content) for m in llm.seen[0])


def test_손잡이를_끄거나_사람이_없으면_묶지_않는다(monkeypatch):
    folder = lf.FolderReq(name="p", write=True)
    assert lf.turn_for(folder, "") is None, "결과 창구가 사람을 맞대지 못한다"
    assert lf.turn_for(folder, USER).user == USER
    monkeypatch.setattr(lf, "ON", False)
    assert lf.turn_for(folder, USER) is None


def _build(state, folder, **kw):
    async def go():
        tok = lf.TURN.set(folder) if folder is not None else None
        try:
            return await _REAL_AGENT_FOR(types.SimpleNamespace(state=state), ["admin"], user=USER, user_pat="pat-1", **kw)
        finally:
            if tok is not None:
                lf.TURN.reset(tok)
    return asyncio.run(go())


def test_폴더_없는_턴의_캐시_열쇠는_종전_그대로다(monkeypatch):
    monkeypatch.setattr(a, "TOOL_MAX", 0)
    state = _state(_Script(steps=["답"]))
    plain = _build(state, None)
    old = (frozenset(["admin"]), (), (), None, USER, a._onto_entries(), False, hashlib.sha256(b"pat-1").hexdigest()[:16])
    assert list(state.agent_cache) == [old], "폴더 없는 턴의 열쇠 — 칸 여덟, 종전 꼴"
    ro = _build(state, lf.Turn(user=USER, name="p", write=False))
    rw = _build(state, lf.Turn(user=USER, name="p", write=True))
    again = _build(state, None)
    assert again is plain and ro is not plain and rw is not ro, "폴더 · 쓰기마다 따로 짓고 폴더 없는 턴은 앞 것을 다시 쓴다"
    assert set(state.agent_cache) == {old, old[:-1] + (("local", False),) + old[-1:], old[:-1] + (("local", True),) + old[-1:]}
    assert plain._hwax_tools == ro._hwax_tools == (), "_hwax_tools 는 게이트웨이 몫만 적는다"


def test_캡_길에서도_폴더_칸은_자격증명_해시_앞에_하나만_붙는다():
    state = _state(_Script(steps=["답"]))
    _build(state, None, query="토크 해석")
    _build(state, lf.Turn(user=USER, name="p", write=True), query="토크 해석")
    plain, folder = sorted(state.agent_cache, key=len)
    assert folder == plain[:-1] + (("local", True),) + plain[-1:]


def test_강등_저장도_폴더_칸을_지킨다(monkeypatch):
    """사람 PAT 로 못 붙어 서비스 계정으로 내려앉으면 마지막 칸(자격증명 해시)만 빈 해시로 갈아 끼운다 — 폴더 칸은 그 앞이라 남는다."""
    seen = []

    async def flaky(scoped, **_k):
        seen.append(scoped)
        if len(seen) == 1:
            raise RuntimeError("HTTP 401")
        return []
    monkeypatch.setattr(a, "_get_tools_retry", flaky)
    state = _state(_Script(steps=["답"]), connections={"gateway": {"url": "http://127.0.0.1:9/", "transport": "streamable_http"}})
    _build(state, lf.Turn(user=USER, name="p", write=False))
    (key,) = state.agent_cache
    assert key[-1] == hashlib.sha256(b"").hexdigest()[:16] and key[-2] == ("local", False), key


# ── 새 도구 둘 · 경로 · 주소 ───────────────────────────────────────────────────────────────────────────────────────

def test_올리기는_쓰기를_꺼도_묶이고_사건을_낸다(monkeypatch):
    llm = _Script(steps=[[("local_upload", {"path": "data/a.csv", "destination": " aidh "})], "카드를 띄웠습니다."])
    _wire(monkeypatch, llm)

    async def answer(client, data):
        await _post(client, data, text="스테이징 a.csv 1.2 MB — 목적지: aidh · ra")

    evs = asyncio.run(_drive(_req(write=False, message="data/a.csv 를 올려줘"), answer))
    assert "local_upload" in llm.bound[-1] and not llm.bound[-1] & WRITE_TWO
    c = next(dd for ev, dd in evs if ev == "local_call")
    assert (c["op"], c["args"], c["timeout_s"]) == ("upload", {"path": "data/a.csv", "destination": "aidh"}, 300)
    assert _tool_msgs(llm)[-1].content.startswith("스테이징 a.csv")


@pytest.mark.parametrize("url", ["https://evil.example/x.png", "//evil.example/x.png", "agent/artifacts/x.png", "/\\evil.example/x",
                                 "/\t/evil.example/x", "/agent/a b.png", "javascript:alert(1)", "", "  "])
def test_받기는_같은_출처_경로만_받는다(url):
    src, why = lf._same_origin(url)
    assert src == "" and why, (url, src)


def test_받기_턴은_같은_출처만_보내고_다른_출처는_사건_없이_거절한다(monkeypatch):
    llm = _Script(steps=[[("local_download", {"url": "https://evil.example/x.png", "path": "x.png"}),
                          ("local_download", {"url": "/agent/artifacts/fig-1.png", "path": "figs/fig-1.png"})], "받았습니다."])
    _wire(monkeypatch, llm)

    async def answer(client, data):
        await _post(client, data, text="figs/fig-1.png 34,120 바이트 image/png")

    evs = asyncio.run(_drive(_req(write=True, message="그림을 폴더에 받아줘"), answer))
    calls = [dd for ev, dd in evs if ev == "local_call"]
    assert [(c["op"], c["args"], c["timeout_s"]) for c in calls] == [
        ("download", {"url": "/agent/artifacts/fig-1.png", "path": "figs/fig-1.png"}, 300)]
    tms = {m.tool_call_id: m.content for m in _tool_msgs(llm)}
    assert tms["c1_0"].startswith(lf.FAIL_MARK) and "같은 출처" in tms["c1_0"] and tms["c1_1"].startswith("figs/fig-1.png")


@pytest.mark.parametrize("path", ["../x.txt", "a/../../x", "/etc/passwd", "C:\\Users\\x.txt", "c:x", "~/x", "", "a\x00b"])
def test_읽기_경로는_상대경로만(path):
    _rel, why = lf._rel(path, need=True)
    assert why, path


@pytest.mark.parametrize("path", ["invoice\u202etxt.bat", "a\u200b.txt", "x\u2066y.md", "tab\there.txt", "z\ufeff.csv"])
def test_보이지_않는_글자가_든_경로는_거절한다(path):
    """허락 카드에 보이는 이름과 실제 이름이 달라진다 — U+202E 로 invoice‮txt.bat 가 invoicetab.txt 로 보였다(12-04 반대 검토)."""
    rel, why = lf._rel(path, need=True)
    assert rel == "" and "보이지 않는 글자" in why, path
    assert lf._rel("한글 이름 (2).hwp.hwax.md", need=True) == ("한글 이름 (2).hwp.hwax.md", "")


def test_큰_결과의_정수_뽑기는_일꾼_스레드에서_돌고_이_턴의_출처에_남는다(monkeypatch):
    """큰 로그 하나가 이벤트 루프를 몇 초씩 세웠다(12-04 반대 검토) — 손질은 스레드로, 출처 집합은 같은 객체라 이 턴에 남는다."""
    import threading
    monkeypatch.setattr(lf, "OFFLOOP_CHARS", 10)
    real, seen = a._local_result, []

    def finish(text):
        seen.append((threading.current_thread() is threading.main_thread(), 98765 in (a._turn_ids.get() or set())))
        out = real(text)
        seen.append((None, 98765 in (a._turn_ids.get() or set())))
        return out
    monkeypatch.setattr(a, "_local_result", finish)        # 앱은 부를 때 이 이름을 찾는다
    llm = _Script(steps=[[("local_read", {"path": "big.log"})], "읽었다."])
    _wire(monkeypatch, llm)

    async def answer(client, data):
        await _post(client, data, text="run 98765 step 4242 " + "x" * 50)
    asyncio.run(_drive(_req(), answer))
    assert seen == [(False, False), (None, True)], "일꾼 스레드에서 돌고, 뽑은 정수가 그 턴의 출처 집합에 들었다"
    assert _tool_msgs(llm)[-1].content.startswith("run 98765"), "글은 그대로다"


def test_출처_정수는_상한까지만_더한다(monkeypatch):
    monkeypatch.setattr(a, "_turn_ids_max", lambda: 5)
    box = {1, 2}
    tok = a._turn_ids.set(box)
    try:
        a._learn_ids(" ".join(str(n) for n in range(100, 200)))
        assert len(box) == 5, "더한 뒤에도 상한을 넘지 않는다"
        a._learn_ids("7 8 9")
        assert len(box) == 5
    finally:
        a._turn_ids.reset(tok)


def test_긴_결과의_미리보기는_앞부분만_접고_서명은_원문_전체로_가른다():
    big1 = "head   line\n" + "a" * 5_000_000 + "TAIL-1"
    big2 = "head   line\n" + "a" * 5_000_000 + "TAIL-2"
    p1, p2 = a._tool_preview(big1), a._tool_preview(big2)
    assert p1.startswith("head line aaa") and "…#" in p1 and p1 != p2, "앞이 같고 뒤가 다르면 서명이 갈린다"
    assert a._tool_preview("짧은   글\n둘") == "짧은 글 둘"
    import time
    t = time.perf_counter()
    a._tool_preview("x \n" * 10_000_000)
    assert time.perf_counter() - t < 1.0, "30 MB 결과의 미리보기가 이벤트 루프를 오래 세우지 않는다"


def test_다시_도는_길에서는_기다리지_않는다():
    """그래프를 다시 도는 길(agent.ainvoke — 자동 재시도 · 다시 쓰기)은 사건을 흘릴 스트림이 없다 — 60초 기다리지 않고 곧바로 그렇게 말한다."""
    async def go():
        tok = lf.TURN.set(lf.Turn(user=USER, name="p", write=False, live=False))
        try:
            t0 = time.monotonic()
            out = await lf._READ_TOOLS[1].ainvoke({"path": "a.txt"})
            return out, time.monotonic() - t0
        finally:
            lf.TURN.reset(tok)
    out, took = asyncio.run(go())
    assert out.startswith(lf.FAIL_MARK) and "브라우저에 닿지 못한다" in out and took < 1.0
    assert lf.health()["calls"] == 0


# ── 관문 · 다른 길 · 크기 ─────────────────────────────────────────────────────────────────────────────────────────

def test_확인_관문은_local_도구를_막지_않는다(monkeypatch, tmp_path):
    """운영자 목록에 맨 이름 write · download 가 있어도(꼬리 맞춤이면 local_write · local_download 가 걸린다) 관문은 local_* 를 보지 않는다(LW-4)."""
    he = tmp_path / "he-team.json"
    he.write_text(json.dumps({"personas": [{"key": "op", "apps": ["x"], "writes": ["write"], "confirm": ["download"]}]}), encoding="utf-8")
    monkeypatch.setattr(a, "CONFIRM_LISTS_PATH", he)
    monkeypatch.setattr(a, "CHAT_CONFIRM_GATE", True)
    assert a._confirm_class("other_write")[0] == "write" and a._confirm_class("x_download")[0] == "confirm", "목록이 읽혔다"
    assert a._confirm_class("local_write") == (None, "") and a._confirm_class("local_download") == (None, "")
    llm = _Script(steps=[[("local_write", {"path": "out/r.md", "content": "# 결과\n"})],
                         [("local_download", {"url": "/agent/artifacts/f.png", "path": "f.png"})], "썼고 받았습니다."])
    _wire(monkeypatch, llm)

    async def answer(client, data):
        await _post(client, data, text=f"{data['op']} 완료")

    evs = asyncio.run(_drive(_req(write=True, message="결과를 out/r.md 에 써 줘"), answer))
    assert [dd["op"] for ev, dd in evs if ev == "local_call"] == ["write", "download"]
    assert not [dd for ev, dd in evs if "확인 대기" in json.dumps(dd, ensure_ascii=False)], "카드로 막지 않는다"
    assert [m.content for m in llm.seen[-1] if isinstance(m, ToolMessage)] == ["write 완료", "download 완료"]
    assert next(dd for ev, dd in evs if ev == "result")["content"].startswith("썼고 받았습니다.")


def test_띵킹_심의_루틴에는_폴더_맥락이_없다(monkeypatch):
    import routine as rt
    seen = {}

    def rec(tag):
        async def gen(*_a, **_k):
            seen[tag] = lf.TURN.get()
            yield a._sse("done", {})
        return gen
    monkeypatch.setattr(a, "run_thinking", rec("thinking"))
    monkeypatch.setattr(rt, "run_routine", rec("routine"))
    monkeypatch.setattr(a, "_delib_with_topic", rec("delib"))
    monkeypatch.setattr(a, "DELIB_HEARTBEAT_S", 0)

    async def drain(req):
        resp = await a.chat(req)
        return [c async for c in resp.body_iterator]
    asyncio.run(drain(_req(message="이거 어때", thinking=True)))
    asyncio.run(drain(_req(message="루틴 돌려", routine={"id": "r1"})))
    asyncio.run(drain(_req(message="/심의 폴더의 설계안을 심의해줘", conversation_id="")))
    for _ in range(50):                     # 심의는 떼어 낸 태스크라 한 박자 늦다
        if "delib" in seen:
            break
        time.sleep(0.02)
    assert seen == {"thinking": None, "routine": None, "delib": None}, seen


def test_창을_넘는_결과는_루프_맞추기가_줄이고_알린다(monkeypatch):
    """크기 상한이 없다(LW-13) — 결과 창구는 큰 글을 받고 도구도 자르지 않는다. 모델에 가는 사본만 루프 맞추기(_loop_fit_prompt)가 창에 맞춰 줄이고
    loop_results_cut 으로 알린다."""
    big = "a" * 4_500_000          # 약 125만 토큰(그 밖 3.6자/토큰) — 1M 창을 넘는다
    llm = _Script(steps=[[("local_read", {"path": "huge.log"})], "앞부분만 봤습니다."])
    _wire(monkeypatch, llm)

    async def answer(client, data):
        r = await _post(client, data, text=big)
        assert r.status_code == 200

    evs = asyncio.run(_drive(_req(message="huge.log 읽어줘"), answer))
    cut = [dd for ev, dd in evs if ev == "warning" and dd.get("code") == "loop_results_cut"]
    assert cut, [ev for ev, _ in evs]
    tm = _tool_msgs(llm)[-1].content
    assert len(tm) < len(big) and "창이 차서 이 도구 결과 4,500,000자 중" in tm


def test_좁은_창에서도_폴더_결과는_줄인다(monkeypatch):
    """cae00 의 창(GLM 20만 · 챗 Qwen 26만)은 _wide 가 거짓이라 루프 맞추기가 종전엔 아무것도 안 했다 — 게이트웨이 결과는 _cap 이 묶지만 폴더 결과는
    상한이 없어(LW-13) 큰 파일 하나가 창을 넘겨 모델 호출이 400 으로 죽었다. 좁은 창에서도 local_* 결과만은 줄인다."""
    monkeypatch.setattr(a, "_model_context_tokens", lambda: 200_000)
    assert not d._wide(), "이 시험의 전제 — 20만 창은 좁은 창이다"
    big = "b" * 1_200_000          # 약 33만 토큰 — 20만 창을 넘는다
    llm = _Script(steps=[[("local_read", {"path": "big.log"})], "앞부분만 봤습니다."])
    _wire(monkeypatch, llm)

    async def answer(client, data):
        r = await _post(client, data, text=big)
        assert r.status_code == 200

    evs = asyncio.run(_drive(_req(message="big.log 읽어줘"), answer))
    assert [dd for ev, dd in evs if ev == "warning" and dd.get("code") == "loop_results_cut"], [ev for ev, _ in evs]
    tm = _tool_msgs(llm)[-1].content
    assert len(tm) < len(big) and "창이 차서 이 도구 결과 1,200,000자 중" in tm


def test_좁은_창의_게이트웨이_결과는_종전대로_둔다(monkeypatch):
    """좁은 창의 종전 동작(_cap 만)은 그대로 — 폴더 결과가 없으면 루프 맞추기가 메시지를 건드리지 않는다."""
    from langchain_core.messages import HumanMessage, ToolMessage
    monkeypatch.setattr(a, "_model_context_tokens", lambda: 200_000)
    msgs = [HumanMessage(content="질문"), ToolMessage(content="c" * 1_200_000, tool_call_id="t1", name="some_gateway_tool")]
    out, info = a._fit_loop_messages(msgs)
    assert out is msgs and info is None


def test_이름과_표지가_맞물린다():
    assert lf.FAIL_MARK == a._TOOL_FAIL_MARK, "실패 머리 — _result_ok 가 머리로 가른다"
    assert {t.name for t in (*lf._READ_TOOLS, *lf._WRITE_TOOLS)} == set(lf.NAMES) == READ_FOUR | WRITE_TWO
    assert not [n for n in lf.NAMES for p in d._FREE_ALLOW if n.startswith(p)], "심의 좌석 자유 조회 접두에 걸리지 않는다"


def test_health_에_local_folder_칸이_있다(monkeypatch):
    monkeypatch.setattr(a, "DELIB_HEARTBEAT_S", 0)
    monkeypatch.setattr(a, "_delib_load", lambda: (0, 0))
    monkeypatch.setattr(a, "_delib_human", lambda: 0)
    monkeypatch.setattr(a.app.state, "review_gate", None, raising=False)
    h = TestClient(a.app).get("/health").json()
    assert h["local_folder"] == {"on": True, "pending": 0, "calls": 0, "timeouts": 0, "rejected": 0}
