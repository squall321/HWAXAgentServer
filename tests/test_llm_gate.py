# 공용 GLM 관문(llm_gate — LLM_GATE off · shadow · on, HWAXPortal docs/token-saving TS-18) 시험 — 손잡이 읽기 · 역할 상한 · 차례 · 넘침 · 취소 · 기동 배선 · 요청 바이트
#
# 가짜는 LLM 하나(진짜 BaseChatModel — 콜백은 LangChain 이 진짜로 부른다)뿐이다. 실제 LLM · 게이트웨이에 닿지 않는다.
#
#   실행:  .venv/bin/python -m pytest tests/test_llm_gate.py -q
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
import pytest  # noqa: E402
from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage, AIMessageChunk  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult  # noqa: E402
from pydantic import Field  # noqa: E402

import llm_gate  # noqa: E402
import usage_tokens  # noqa: E402


class SlowChat(BaseChatModel):
    """부르면 '열린' 표를 세고 풀어 줄 때까지 기다리는 챗 모델 — 몇 개가 동시에 GLM 에 닿았는지 본다. fail 이면 예외로 끝난다."""

    opened: list = Field(default_factory=list)
    gates: dict = Field(default_factory=dict)
    fail: bool = False

    @property
    def _llm_type(self) -> str:
        return "gate-fake"

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        raise NotImplementedError("비동기 길만 쓴다")

    async def _agenerate(self, messages, stop=None, run_manager=None, **kw):
        tag = messages[-1].content
        self.opened.append(tag)
        ev = self.gates.setdefault(tag, asyncio.Event())
        await ev.wait()
        if self.fail:
            raise RuntimeError("LLM 이 실패했다")
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=f"ok {tag}"))])

    async def _astream(self, messages, stop=None, run_manager=None, **kw):
        tag = messages[-1].content
        self.opened.append(tag)
        ev = self.gates.setdefault(tag, asyncio.Event())
        await ev.wait()
        yield ChatGenerationChunk(message=AIMessageChunk(content=f"ok {tag}"))


def _gated(mode="on", **env) -> SlowChat:
    llm_gate.configure({"LLM_GATE": mode, **{k: str(v) for k, v in env.items()}})
    return llm_gate.gated(SlowChat)()


@pytest.fixture(autouse=True)
def _off_after():
    yield
    llm_gate.configure({})          # 다음 시험은 꺼진 관문에서(모듈 하나를 함께 쓴다)
    assert usage_tokens.current() == ("", "other"), "역할 표지는 태스크 문맥에만 단다 — 시험 프로세스의 문맥에 새면 다른 시험이 흔들린다"


async def _call(llm, kind: str, tag: str, *, stream=False):
    usage_tokens.tag(kind=kind)
    if stream:
        out = ""
        async for ch in llm.astream([("human", tag)]):
            out += ch.content
        return out
    return (await llm.ainvoke([("human", tag)])).content


async def _settle(n: int = 5):
    for _ in range(n):
        await asyncio.sleep(0)


def _kinds() -> dict:
    return llm_gate.health()["kinds"]


# ── 손잡이 ─────────────────────────────────────────────────────────────────────────────────────────────────────
def test_손잡이는_기본이_꺼짐이고_잘못_적은_값은_경고하고_버린다(capsys):
    assert llm_gate.settings({}) == llm_gate.Settings("off", 0, {}, 120.0)
    s = llm_gate.settings({"LLM_GATE": " ON ", "LLM_GATE_TOTAL": "6", "LLM_GATE_WAIT_S": "0",
                           "LLM_GATE_LIMITS": "offload=2, card_review=6 ,nope=3,chat=x,routine=0,think"})
    assert (s.mode, s.total, s.limits, s.wait_s) == ("on", 6, {"offload": 2, "card_review": 6}, 0.0)
    out = capsys.readouterr().out
    for bad in ("'nope=3'", "'chat=x'", "'routine=0'", "'think'"):
        assert bad in out, bad
    s = llm_gate.settings({"LLM_GATE": "always", "LLM_GATE_TOTAL": "많이", "LLM_GATE_WAIT_S": "길게"})
    assert (s.mode, s.total, s.wait_s) == ("off", 0, 120.0), "기동을 죽이지 않고 기본값으로 읽는다"


def test_꺼진_관문은_원래_클래스_그대로다():
    llm_gate.configure({})
    assert llm_gate.gated(SlowChat) is SlowChat
    assert llm_gate.health()["mode"] == "off" and llm_gate.health()["kinds"] == {}


def test_켜면_관문을_두른_하위_클래스로_짓고_스트림이_없는_클래스는_스트림을_두르지_않는다(capsys):
    from langchain_core.language_models.chat_models import BaseChatModel  # noqa: PLC0415

    class NoStream(SlowChat):
        pass
    NoStream._astream = BaseChatModel._astream          # 스트림을 갖지 않는 클래스(LangChain 이 '스트림 없음' 으로 읽는 꼴)
    llm_gate.configure({"LLM_GATE": "shadow", "LLM_GATE_LIMITS": "offload=2"})
    g = llm_gate.gated(SlowChat)
    assert g is llm_gate.gated(SlowChat) and g.__name__ == "GatedSlowChat" and issubclass(g, SlowChat)
    assert isinstance(g(), SlowChat) and g().callbacks is None, "콜백 목록은 건드리지 않는다"
    assert llm_gate.gated(NoStream)._astream is BaseChatModel._astream, "스트림이 있다고 속이지 않는다"
    assert "공용 GLM 관문 shadow" in capsys.readouterr().out


# ── shadow — 세기만 한다 ───────────────────────────────────────────────────────────────────────────────────────
def test_shadow_는_기다리지_않고_한도였다면_기다렸을_수를_센다():
    llm = _gated("shadow", LLM_GATE_LIMITS="offload=1")

    async def go():
        ts = [asyncio.create_task(_call(llm, "offload", f"o{i}")) for i in range(3)]
        ts.append(asyncio.create_task(_call(llm, "chat", "c")))
        await _settle()
        assert sorted(llm.opened) == ["c", "o0", "o1", "o2"], "넷 다 곧바로 GLM 에 닿는다"
        h = llm_gate.health()
        assert h["inflight_total"] == 4 and h["kinds"]["offload"]["inflight"] == 3
        for ev in llm.gates.values():
            ev.set()
        return await asyncio.gather(*ts)

    assert asyncio.run(go()) == ["ok o0", "ok o1", "ok o2", "ok c"]
    k = _kinds()
    assert k["offload"] == {"inflight": 0, "peak": 3, "calls": 3, "waited": 0, "wait_ms_max": 0, "overflow": 0, "would_wait": 2,
                            "waiting": 0}
    assert k["chat"]["would_wait"] == 0 and llm_gate.health()["inflight_total"] == 0


# ── on — 역할 상한 · 차례 ─────────────────────────────────────────────────────────────────────────────────────
def test_역할_상한에_걸린_호출은_기다리고_다른_역할은_막지_않는다():
    llm = _gated(LLM_GATE_LIMITS="offload=1", LLM_GATE_TOTAL="3")

    async def go():
        o1 = asyncio.create_task(_call(llm, "offload", "o1"))
        await _settle()
        o2 = asyncio.create_task(_call(llm, "offload", "o2"))
        c = asyncio.create_task(_call(llm, "chat", "c"))
        await _settle()
        assert llm.opened == ["o1", "c"], "o2 는 제 역할 상한에서 기다리고 챗은 곧바로 간다"
        assert llm_gate.health()["kinds"]["offload"]["waiting"] == 1
        llm.gates["o1"].set()
        await o1
        await _settle()
        assert llm.opened == ["o1", "c", "o2"], "o1 이 끝나면 o2 가 들어간다"
        llm.gates["o2"].set()
        llm.gates["c"].set()
        await asyncio.gather(o2, c)

    asyncio.run(go())
    k = _kinds()
    assert k["offload"]["waited"] == 1 and k["offload"]["peak"] == 1 and k["chat"]["waited"] == 0
    assert llm_gate.health()["inflight_total"] == 0


def test_전체_상한이면_자리가_날_때_앞_차례_역할부터_들인다():
    llm = _gated(LLM_GATE_TOTAL="1")

    async def go():
        first = asyncio.create_task(_call(llm, "card_review", "r0"))
        await _settle()
        order = [("card_review", "r1"), ("offload", "o"), ("routine", "ro"), ("delib", "d"), ("think", "t"), ("chat", "c")]
        rest = []
        for kind, tag in order:                         # 뒤 차례부터 먼저 줄을 선다
            rest.append(asyncio.create_task(_call(llm, kind, tag)))
            await _settle()
        assert llm.opened == ["r0"] and llm_gate.health()["waiting_total"] == 6
        prev = "r0"
        for want in ("c", "t", "d", "ro", "o", "r1"):
            llm.gates[prev].set()
            await _settle(10)
            assert llm.opened[-1] == want, (llm.opened, want)
            prev = want
        llm.gates[prev].set()
        await asyncio.gather(first, *rest)

    asyncio.run(go())
    assert llm_gate.health()["peak_total"] == 1, "한 번에 하나만 GLM 에 닿았다"


def test_같은_역할_안에서는_먼저_온_차례다():
    llm = _gated(LLM_GATE_LIMITS="routine=1")

    async def go():
        ts = []
        for tag in ("a", "b", "c"):
            ts.append(asyncio.create_task(_call(llm, "routine", tag)))
            await _settle()
        for tag in ("a", "b"):
            llm.gates[tag].set()
            await _settle(10)
        llm.gates["c"].set()
        await asyncio.gather(*ts)

    asyncio.run(go())
    assert llm.opened == ["a", "b", "c"]


def test_종류가_없는_호출은_other_로_센다():
    llm = _gated("shadow")

    async def go():
        usage_tokens._SCOPE.set(None)
        t = asyncio.create_task(llm.ainvoke([("human", "x")]))
        await _settle()
        llm.gates["x"].set()
        await t

    asyncio.run(go())
    assert list(_kinds()) == ["other"]


# ── 넘침 · 실패 · 취소 · 스트림 ────────────────────────────────────────────────────────────────────────────────
def test_기다림_상한을_넘으면_자리_없이_보내고_넘침으로_센다(capsys):
    llm = _gated(LLM_GATE_LIMITS="offload=1", LLM_GATE_WAIT_S="0.05")

    async def go():
        o1 = asyncio.create_task(_call(llm, "offload", "o1"))
        await _settle()
        o2 = asyncio.create_task(_call(llm, "offload", "o2"))
        await asyncio.sleep(0.2)
        assert llm.opened == ["o1", "o2"], "관문은 일을 실패시키지 않는다 — 늦출 뿐이다"
        assert llm_gate.health()["kinds"]["offload"]["inflight"] == 2, "넘친 호출도 도는 수에 든다"
        llm.gates["o1"].set()
        llm.gates["o2"].set()
        await asyncio.gather(o1, o2)

    asyncio.run(go())
    assert _kinds()["offload"]["overflow"] == 1 and llm_gate.health()["inflight_total"] == 0
    assert "넘침" in capsys.readouterr().out


def test_LLM_이_실패해도_자리를_돌려준다():
    llm = _gated(LLM_GATE_TOTAL="1")
    llm.fail = True

    async def go():
        a = asyncio.create_task(_call(llm, "delib", "a"))
        await _settle()
        b = asyncio.create_task(_call(llm, "delib", "b"))
        await _settle()
        assert llm.opened == ["a"]
        llm.gates["a"].set()
        with pytest.raises(RuntimeError):
            await a
        await _settle(10)
        assert llm.opened == ["a", "b"], "실패 콜백이 자리를 돌려주고 다음을 들인다"
        llm.gates["b"].set()
        with pytest.raises(RuntimeError):
            await b

    asyncio.run(go())
    assert llm_gate.health()["inflight_total"] == 0


def test_기다리다_취소되면_줄에서_빠지고_도는_중_취소면_자리를_돌려준다():
    llm = _gated(LLM_GATE_TOTAL="1")

    async def go():
        a = asyncio.create_task(_call(llm, "delib", "a"))
        await _settle()
        b = asyncio.create_task(_call(llm, "offload", "b"))
        await _settle()
        assert llm_gate.health()["waiting_total"] == 1
        b.cancel()                                      # 기다리는 중 취소
        await asyncio.gather(b, return_exceptions=True)
        assert llm_gate.health()["waiting_total"] == 0 and llm_gate.health()["inflight_total"] == 1
        a.cancel()                                      # GLM 에 닿은 뒤 취소 — 실패 콜백이 돌려준다
        await asyncio.gather(a, return_exceptions=True)
        await _settle()
        assert llm_gate.health()["inflight_total"] == 0
        c = asyncio.create_task(_call(llm, "chat", "c"))
        await _settle()
        assert llm.opened == ["a", "c"], "b 는 GLM 에 닿지 않았고 자리는 새지 않았다"
        llm.gates["c"].set()
        await c

    asyncio.run(go())


def test_스트림_호출도_같은_관문을_탄다():
    llm = _gated(LLM_GATE_LIMITS="think=1")

    async def go():
        a = asyncio.create_task(_call(llm, "think", "a", stream=True))
        await _settle()
        b = asyncio.create_task(_call(llm, "think", "b", stream=True))
        await _settle()
        assert llm.opened == ["a"]
        llm.gates["a"].set()
        assert await a == "ok a"
        await _settle(10)
        llm.gates["b"].set()
        assert await b == "ok b"

    asyncio.run(go())
    assert _kinds()["think"]["waited"] == 1 and llm_gate.health()["inflight_total"] == 0


def test_한_호출_안에서_스트림으로_넘어가도_두_번_얻지_않는다():
    class StreamingInside(SlowChat):
        async def _agenerate(self, messages, stop=None, run_manager=None, **kw):      # ChatOpenAI(streaming=True) 의 꼴
            from langchain_core.language_models.chat_models import agenerate_from_stream  # noqa: PLC0415
            return await agenerate_from_stream(self._astream(messages, stop=stop, run_manager=run_manager, **kw))

    llm_gate.configure({"LLM_GATE": "on", "LLM_GATE_LIMITS": "think=1", "LLM_GATE_WAIT_S": "0.05"})
    llm = llm_gate.gated(StreamingInside)()

    async def go():
        t = asyncio.create_task(_call(llm, "think", "a"))
        await asyncio.sleep(0.15)
        llm.gates["a"].set()
        return await t

    assert asyncio.run(go()) == "ok a"
    k = _kinds()["think"]
    assert (k["calls"], k["overflow"], k["peak"]) == (1, 0, 1), "제 자리를 다시 기다리지 않는다(그랬다면 넘침이 섰다)"


def test_돌려받지_못한_자리는_오래되면_거둔다(monkeypatch):
    llm_gate.configure({"LLM_GATE": "on", "LLM_GATE_TOTAL": "1"})
    g = llm_gate.GATE

    async def go():
        await g.acquire("lost", "routine")              # 돌려주기가 끝내 오지 않는 자리
        monkeypatch.setattr(llm_gate, "HOLD_MAX_S", 0.0)
        await asyncio.sleep(0.01)
        await asyncio.wait_for(g.acquire("next", "chat"), 1.0)
        g.release("next")

    asyncio.run(go())
    assert llm_gate.health()["reclaimed"] == 1 and llm_gate.health()["inflight_total"] == 0


# ── 기동 배선 ─────────────────────────────────────────────────────────────────────────────────────────────────
def test_기동은_VLLM_길에만_관문을_두르고_챗_전용_서버에는_두르지_않는다(monkeypatch):
    from test_llm_limits import _boot  # noqa: PLC0415 — 기동 절차를 실제로 연다

    st = _boot(monkeypatch)
    off_cbs = []
    for llm in (st.llm, st.delib_llm, st.mk_delib_llm(7200.0)):
        assert not type(llm).__name__.startswith("Gated"), "기본(off)은 원래 클래스로 짓는다"
        off_cbs.append([type(c).__name__ for c in llm.callbacks or []])
    st = _boot(monkeypatch, LLM_GATE="shadow", CHAT_LLM_BASE_URL="http://chat.test/v1", CHAT_LLM_MODEL="qwen-x")
    for llm, before in zip((st.llm, st.delib_llm, st.mk_delib_llm(7200.0)), off_cbs):
        assert type(llm).__name__ == "GatedChatOpenAI"
        # 관문은 콜백을 더하지 않는다 — 늘 붙는 기록기(사람별 토큰 · 서버별 셈 llm_stats)만 off 와 같게 있다
        assert [type(c).__name__ for c in llm.callbacks or []] == before, "콜백 목록은 그대로다"
    primary, (fallback,) = st.chat_llm.runnable, st.chat_llm.fallbacks
    assert type(primary).__name__ == "_ChatServerLLM", "챗 전용 서버는 다른 자원이다"
    assert type(fallback).__name__ == "Gated_VisionGuardLLM", "챗이 GLM 으로 넘길 때는 센다"
    assert llm_gate.health()["mode"] == "shadow"


def test_켜도_LLM_요청은_한_바이트도_바뀌지_않는다(monkeypatch):
    from test_llm_limits import _boot  # noqa: PLC0415

    def sent(llm) -> list:
        seen = []

        async def _send(_self, request, **_kw):
            seen.append((request.method, str(request.url), request.content,
                         sorted((k, v) for k, v in request.headers.items() if k not in ("x-stainless-retry-count",))))
            return httpx.Response(200, json={"id": "x", "object": "chat.completion", "created": 0, "model": "m",
                                             "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                                                          "finish_reason": "stop"}]}, request=request)
        monkeypatch.setattr(httpx.AsyncClient, "send", _send)

        async def go():
            usage_tokens.tag(kind="delib")              # 그 태스크 문맥에만 — 시험 프로세스의 문맥에 남기지 않는다(다른 시험이 '자리 없음' 을 본다)
            await llm.ainvoke([("system", "s"), ("human", "안녕")])
        asyncio.run(go())
        return seen

    off = sent(_boot(monkeypatch).delib_llm)
    on = sent(_boot(monkeypatch, LLM_GATE="on", LLM_GATE_TOTAL="2", LLM_GATE_LIMITS="delib=1").delib_llm)
    assert on == off and json.loads(off[0][2]).get("stream") in (None, False), (off, on)
    assert llm_gate.health()["kinds"]["delib"]["calls"] == 1 and llm_gate.health()["inflight_total"] == 0


def test_health_에_관문이_실린다(monkeypatch):
    import app as a  # noqa: PLC0415
    from fastapi.testclient import TestClient  # noqa: PLC0415

    llm_gate.configure({"LLM_GATE": "shadow", "LLM_GATE_LIMITS": "offload=2"})
    h = TestClient(a.app).get("/health").json()["llm_gate"]
    assert h["mode"] == "shadow" and h["limits"] == {"offload": 2} and h["total"] is None and h["wait_s"] == 120.0
    assert h["priority"] == ["chat", "think", "delib", "other", "pc", "routine", "offload", "card_review"]
