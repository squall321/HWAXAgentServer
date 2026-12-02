# 심의 의장 해설(W3) — 결정문 뒤에 배경지식을 덧붙인 논리 설명 절을 붙이되 결정은 바꾸지 않는지, 누구의 해설이 Claude 로 가는지
"""HWAXPortal docs/delib-breadth W3 · DB-3 · DB-4.

고정하는 것.
  · 모델 고르기 — 박스 Claude 켜짐 × feat:chat-claude × 손잡이(auto · llm · off) 열두 칸. Claude 는 셋이 다 맞을 때만, off 는 짓지 않음, 나머지는
    이 심의의 LLM. 박스 기본 모델 · 생각 깊이 high(박스 목록에 없으면 박스 기본) · 넘김 사슬을 뗀 날 Claude.
  · 단계와 절 — 쉬운 설명(explain) 뒤 · 보고(report) 앞의 commentary 단계, 결정문 끝의 「■ 의장 해설 — <모델> · 배경지식 포함(결정의 근거가
    아니다)」 절(사건 · 결과 · 잡 원장이 같은 글), 사건 delib {kind: commentary, text, model, by}. 절을 빼면 끈 심의의 결정문과 글자까지 같다.
  · 실패 — Claude 가 실패하면 이 심의의 LLM 으로(경고 commentary_claude_failed), 둘 다 실패하면 결정문은 그대로(경고 commentary_skipped).
  · 짓지 않는 곳 — 리스크 심사 계열(risk-review · 앱이 띄운 패널) · 의장 실패 · off.
  · 입력 — 질문 · 결정문(쉬운 설명 뺌) · 라운드별 좌석 입장(일반지식 칸은 있을 때만) · 소수 의견 · 근거 제목(본문은 싣지 않는다), 창에 맞춤.

실제 LLM · Anthropic API 는 부르지 않는다 — 엔진의 텍스트 호출(_llm_text)을 대역으로 바꾼다.
"""
import asyncio
import json
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest  # noqa: E402
from langchain_core.language_models.fake_chat_models import FakeListChatModel  # noqa: E402

import app as a  # noqa: E402
import delib_commentary as dc  # noqa: E402
import delib_jobs  # noqa: E402
import deliberation as d  # noqa: E402

from test_delib_silent_drops import _cards, _pin_context, _Tool  # noqa: E402, F401 — _pin_context 는 autouse(창 고정)

_SEATS = [{"key": "mech-a", "role": "기구"}, {"key": "rel-b", "role": "신뢰성"}, {"key": "mat-c", "role": "재료"}]
CLAUDE_MODEL = "claude-opus-5-5"


class _Claude:
    """Claude 자리의 대역 — 엔진의 텍스트 호출이 이 객체로 오면 해설 호출이다."""
    model_name = CLAUDE_MODEL


class _Llm:
    """이 심의의 LLM 대역 — 좌석 · 의장 · 요약 · 쉬운 설명 · 해설을 시스템 글로 가른다. 해설 · Claude 호출의 사람 메시지를 적는다."""

    request_timeout = None
    max_retries = 1
    max_tokens = None
    model_name = "glm-test"

    def __init__(self, *, general=True, dissent=False, chair_fail=False, llm_fail=False, claude_fail=False):
        self.general, self.dissent = general, dissent
        self.chair_fail, self.llm_fail, self.claude_fail = chair_fail, llm_fail, claude_fail
        self.llm_cm, self.claude_cm, self.chair = [], [], 0

    async def text(self, obj, system, human, images=None):
        if isinstance(obj, _Claude):
            self.claude_cm.append((system, human))
            if self.claude_fail:
                raise RuntimeError("Claude 대역 — 529 과부하")
            return "### 1. 결론까지의 논리\nClaude 해설 본문이다.\n### 2. 배경지식으로 본 설명\n[배경지식] 일반적으로 그렇다."
        seat = d.re.search(r"당신은 '([^']+)' 전문가", system)
        if seat:
            k = seat.group(1)
            o = {"lens": f"{k} 관점", "reads": [f"{k} 해석 하나"], "recommendation": "권장", "concerns": [f"{k} 우려 하나", "둘"],
                 "position_short": f"{k} 한 줄", "final_position": f"{k} 최종 입장", "non_negotiable": "", "vote": "진행",
                 "stance": "반대" if (self.dissent and k == "rel-b") else "동의"}
            if self.general:
                o["general"] = [f"{k} 일반지식 메모"]
            return json.dumps(o, ensure_ascii=False)
        if "엔지니어링 톤" in system:
            self.chair += 1
            if self.chair_fail:
                raise RuntimeError("의장 대역 — 실패")
            return "결정 항목 1 — 보스 뿌리 R 을 키운다 [R2·mech-a]."
        if system == dc.SYSTEM:
            self.llm_cm.append((system, human))
            if self.llm_fail:
                raise RuntimeError("심의 LLM 대역 — 실패")
            return "### 1. 결론까지의 논리\nGLM 해설 본문이다.\n### 2. 배경지식으로 본 설명\n[배경지식] 일반적으로 그렇다."
        if "비전문가" in system:
            return "### 한마디로\n뿌리 R 을 키운다.\n"
        return "- 요약 한 줄"


def _run(monkeypatch, knob="auto", *, claude=None, llm=None, **req):
    """심의를 끝까지 돌려 (사건, 대역)을 받는다. claude 를 주면 웹 입구가 건 것처럼 해설 Claude 자리를 건다."""
    monkeypatch.setenv(dc.KNOB, knob)
    llm = llm or _Llm()

    async def _tools(*_a, **_k):
        return {"agent_search": _Tool("agent_search")}

    monkeypatch.setattr(d, "_tools_by_name", _tools)
    monkeypatch.setattr(d, "_llm_text", llm.text)
    stub = types.SimpleNamespace(state=types.SimpleNamespace(llm=llm, delib_llm=None))
    opts = {"personas": _SEATS, "rounds": 2, "free_tools": 0, "voc": "off", "rescreen": 0, "persona_knowledge": 0,
            "save_report": 0, **req}

    async def go():
        tok = dc.CLAUDE.set(claude)
        try:
            return [delib_jobs._parse_sse(c) async for c in d.run_deliberation(stub, "힌지 크랙 원인", [], opts)]
        finally:
            dc.CLAUDE.reset(tok)

    return asyncio.run(go()), llm


def _stages(events):
    return [x.get("stage") for ev, x in events if ev == "delib" and x.get("kind") == "stage"]


def _one(events, ev_name, **match):
    got = [x for ev, x in events if ev == ev_name and all(x.get(k) == v for k, v in match.items())]
    assert len(got) == 1, (ev_name, match, got)
    return got[0]


def _none(events, ev_name, **match):
    return not [x for ev, x in events if ev == ev_name and all(x.get(k) == v for k, v in match.items())]


def _claude_slot():
    return {"llm": _Claude(), "model": CLAUDE_MODEL, "effort": "high", "ctx": 1_000_000, "max_tokens": 64000}


# ── 모델 고르기 — 박스 Claude × 권한 × 손잡이 ─────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("knob", ["auto", "llm", "off"])
@pytest.mark.parametrize("feat", [True, False])
@pytest.mark.parametrize("box_on", [True, False])
def test_모델_고르기_열두_칸(monkeypatch, box_on, feat, knob):
    monkeypatch.setenv(dc.KNOB, knob)
    primary = FakeListChatModel(responses=["x"])
    chain = primary.with_fallbacks([FakeListChatModel(responses=["넘김"])])    # 웹 챗 Claude 처럼 넘김 사슬을 단 꼴
    got_pair = []

    class _Picker:
        def get(self, m, e):
            got_pair.append((m, e))
            return chain

    st = types.SimpleNamespace(claude_chat=chain if box_on else None, claude_chat_pick=_Picker(),
                               claude_chat_info={"enabled": box_on, "for": "feat:chat-claude", "model": CLAUDE_MODEL,
                                                 "effort": "medium", "efforts": ["low", "medium", "high"],
                                                 "ctx_tokens": 1_000_000, "max_tokens": 64000})
    req = a.ChatRequest(message="/심의 x", user_email="kim@corp.test",
                        entitlements=["feat:deliberation"] + (["feat:chat-claude"] if feat else []))
    slot = a._delib_commentary_claude(types.SimpleNamespace(state=st), req)
    box_llm = _Llm()
    tok = dc.CLAUDE.set(slot)
    try:
        path = dc.choose(types.SimpleNamespace(chair_template="default", started_by="human"), box_llm, chair_failed=False)
    finally:
        dc.CLAUDE.reset(tok)
    if knob == "off":
        assert path is None, "off 는 짓지 않는다"
    elif box_on and feat and knob == "auto":
        assert path["by"] == "claude" and path["model"] == CLAUDE_MODEL and path["effort"] == "high"
        assert path["llm"] is primary, "넘김 사슬(챗 기본 길)은 떼고 날 Claude 만 — 실패하면 엔진이 심의 LLM 의 창에 다시 맞춘다"
        assert got_pair == [(CLAUDE_MODEL, "high")], "박스 기본 모델 · 생각 깊이 high"
        assert path["ctx"] == 1_000_000 and path["out"] == 64000
        assert path["fallback"]["by"] == "llm" and path["fallback"]["llm"] is box_llm
    else:
        assert path["by"] == "llm" and path["llm"] is box_llm and path["model"] == "glm-test" and "fallback" not in path
        assert got_pair == [], "Claude 로 가지 않는 요청에서 Claude 쌍을 짓지 않는다"


def test_high_가_박스_목록에_없으면_박스_기본_생각_깊이(monkeypatch):
    monkeypatch.setenv(dc.KNOB, "auto")
    claude = object()
    st = types.SimpleNamespace(claude_chat=claude, claude_chat_pick=None,
                               claude_chat_info={"enabled": True, "for": "all", "model": CLAUDE_MODEL, "effort": "medium",
                                                 "efforts": ["low", "medium"], "ctx_tokens": 1_000_000, "max_tokens": 64000})
    slot = a._delib_commentary_claude(types.SimpleNamespace(state=st), a.ChatRequest(message="/심의 x", user_email="k@c.t", entitlements=[]))
    assert slot["effort"] == "medium" and slot["llm"] is claude, "운영자가 비용으로 좁힌 목록을 넘지 않는다"


def test_권한을_모르는_요청은_Claude_로_가지_않는다(monkeypatch):
    """권한 칸이 없는 옛 호출 · 사람 신원이 없는 호출(MCP 잡 · 리스크 앱 러너와 같은 처지)은 허가받았는지 모른다 — 사외로 보내지 않는다."""
    monkeypatch.setenv(dc.KNOB, "auto")
    st = types.SimpleNamespace(claude_chat=object(), claude_chat_pick=None,
                               claude_chat_info={"enabled": True, "for": "all", "model": CLAUDE_MODEL, "effort": "medium"})
    app_ = types.SimpleNamespace(state=st)
    assert a._delib_commentary_claude(app_, a.ChatRequest(message="/심의 x", user_email="k@c.t", entitlements=None)) is None
    assert a._delib_commentary_claude(app_, a.ChatRequest(message="/심의 x", user_email="", entitlements=["feat:chat-claude"])) is None
    assert dc.CLAUDE.get() is None, "기본은 걸려 있지 않다 — 웹 입구가 걸지 않은 심의(MCP 잡)는 이 심의의 LLM"


def test_모르는_손잡이_값은_llm_으로_읽는다(monkeypatch, capsys):
    monkeypatch.setenv(dc.KNOB, "Claude-please")
    assert dc.mode() == "llm"
    assert "DELIB_COMMENTARY" in capsys.readouterr().out
    tok = dc.CLAUDE.set(_claude_slot())
    try:
        path = dc.choose(types.SimpleNamespace(chair_template="default"), _Llm(), chair_failed=False)
    finally:
        dc.CLAUDE.reset(tok)
    assert path["by"] == "llm", "모르는 값으로 사외에 보내지 않는다"


@pytest.mark.parametrize("opts, failed", [
    (types.SimpleNamespace(chair_template="risk-review", started_by="human"), False),
    (types.SimpleNamespace(chair_template="default", started_by="app"), False),
    (types.SimpleNamespace(chair_template="default", started_by="human"), True),
])
def test_리스크_심사_계열과_의장_실패는_짓지_않는다(monkeypatch, opts, failed):
    monkeypatch.setenv(dc.KNOB, "auto")
    tok = dc.CLAUDE.set(_claude_slot())
    try:
        assert dc.choose(opts, _Llm(), chair_failed=failed) is None
    finally:
        dc.CLAUDE.reset(tok)


# ── 단계 · 절 · 사건 ────────────────────────────────────────────────────────────────────────────────────────────
def test_쉬운_설명_뒤에_절로_붙고_절을_빼면_끈_심의와_같다(monkeypatch):
    off, _ = _run(monkeypatch, "off")
    on, llm = _run(monkeypatch, "auto")
    assert "commentary" not in _stages(off) and _none(off, "delib", kind="commentary"), "off 는 단계도 사건도 없다"
    st = _stages(on)
    assert st.index("decide") < st.index("explain") < st.index("commentary") < st.index("report"), st
    ev = _one(on, "delib", kind="commentary")
    assert set(ev) == {"kind", "text", "model", "by"} and ev["by"] == "llm" and ev["model"] == "glm-test"
    assert ev["text"].startswith("### 1. 결론까지의 논리") and "GLM 해설 본문" in ev["text"]
    sec = dc.section(ev["text"], "glm-test")
    assert sec.startswith("\n\n---\n\n■ 의장 해설 — glm-test · 배경지식 포함(결정의 근거가 아니다)\n")
    dec_on = _one(on, "delib", kind="decision")["text"]
    dec_off = _one(off, "delib", kind="decision")["text"]
    assert sec in dec_on and dec_on.replace(sec, "") == dec_off, "해설은 결정문 끝에 덧붙을 뿐 결정은 그대로다"
    assert sec in _one(on, "result")["content"], "대화 사본 · 포털이 받는 결과에도 같은 절"
    assert len(llm.llm_cm) == 1


def test_잡_원장이_해설_칸과_단계를_받는다():
    job = {"turns": []}
    delib_jobs._apply(job, "delib", {"kind": "stage", "stage": "commentary"})
    delib_jobs._apply(job, "delib", {"kind": "commentary", "text": "해설", "model": "glm-test", "by": "llm"})
    assert job["stage"] == "commentary" and job["commentary"] == {"text": "해설", "model": "glm-test", "by": "llm"}
    assert delib_jobs.resume_info({"status": "interrupted", "stage": "commentary", "total_rounds": 3, "id": "x",
                                   "seat_resume": {"ok": False}})["rounds_done"] == 3, "의장 결정 뒤 단계 — 라운드는 다 끝났다"


def test_Claude_허가면_Claude_로_짓고_심의_LLM_은_해설을_부르지_않는다(monkeypatch):
    events, llm = _run(monkeypatch, "auto", claude=_claude_slot())
    ev = _one(events, "delib", kind="commentary")
    assert ev["by"] == "claude" and ev["model"] == CLAUDE_MODEL and "Claude 해설 본문" in ev["text"]
    assert len(llm.claude_cm) == 1 and llm.llm_cm == []
    assert f"■ 의장 해설 — {CLAUDE_MODEL} · 배경지식 포함(결정의 근거가 아니다)" in _one(events, "delib", kind="decision")["text"]


def test_llm_손잡이면_허가가_있어도_Claude_로_가지_않는다(monkeypatch):
    events, llm = _run(monkeypatch, "llm", claude=_claude_slot())
    assert _one(events, "delib", kind="commentary")["by"] == "llm" and llm.claude_cm == []


def test_Claude_가_실패하면_심의_LLM_으로_짓고_알린다(monkeypatch):
    events, llm = _run(monkeypatch, "auto", claude=_claude_slot(), llm=_Llm(claude_fail=True))
    ev = _one(events, "delib", kind="commentary")
    assert ev["by"] == "llm" and ev["model"] == "glm-test" and len(llm.claude_cm) == 1 and len(llm.llm_cm) == 1
    w = _one(events, "warning", code="commentary_claude_failed")
    assert CLAUDE_MODEL in w["message"] and "glm-test" in w["message"] and "RuntimeError" in w["message"]
    assert "■ 의장 해설 — glm-test" in _one(events, "delib", kind="decision")["text"]


def test_둘_다_실패하면_결정문은_그대로이고_알린다(monkeypatch):
    off, _ = _run(monkeypatch, "off")
    events, llm = _run(monkeypatch, "auto", claude=_claude_slot(), llm=_Llm(claude_fail=True, llm_fail=True))
    assert _none(events, "delib", kind="commentary")
    assert "commentary" in _stages(events), "단계는 지나간다(쉬운 설명 실패와 같다)"
    w = _one(events, "warning", code="commentary_skipped")
    assert "의장 해설을 만들지 못했다" in w["message"] and "결정문은 그대로" in w["message"]
    assert _one(events, "delib", kind="decision")["text"] == _one(off, "delib", kind="decision")["text"]
    assert not [1 for ev, _x in events if ev == "error"] and events[-1][0] == "done"


def test_의장이_결정문을_못_내면_해설을_짓지_않는다(monkeypatch):
    monkeypatch.setattr(d, "_CHAIR_RETRIES", 0)
    events, llm = _run(monkeypatch, "auto", llm=_Llm(chair_fail=True))
    assert "commentary" not in _stages(events) and llm.llm_cm == [] and _none(events, "delib", kind="commentary")


def test_리스크_심사_심의는_해설_단계가_없다(monkeypatch):
    events, llm = _run(monkeypatch, "auto", claude=_claude_slot(), chair_template="risk-review")
    assert "decide" in _stages(events) and "commentary" not in _stages(events)
    assert llm.llm_cm == [] and llm.claude_cm == [] and _none(events, "delib", kind="commentary")


# ── 입력 ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_입력은_질문_결정문_좌석_입장_소수_의견_근거_제목이다(monkeypatch):
    ev_body = "근거 본문 — 해설에는 제목만 간다 XYZZY"
    events, llm = _run(monkeypatch, "auto", llm=_Llm(dissent=True),
                       evidence=[{"source": "챗", "tool": "get_part", "args": '{"id": 7}', "result": ev_body, "key": "K1"}])
    (system, human), = llm.llm_cm
    assert system == dc.SYSTEM
    for part in ("[질문]\n힌지 크랙 원인", "[결정문]", "결정 항목 1 — 보스 뿌리 R 을 키운다", "[라운드별 좌석 입장]", "[소수 의견]",
                 "[근거 목록 — 제목만]", "· [e:1|K1] 챗 · get_part({\"id\": 7})"):
        assert part in human, part
    assert ev_body not in human, "근거 본문은 싣지 않는다"
    assert "■ 쉬운 설명" not in human and "뿌리 R 을 키운다.\n" not in human.split("[결정문]")[1].split("[라운드별")[0], \
        "이번에 붙인 쉬운 설명은 결정문 입력에서 뺀다"
    assert "[1R · mech-a] 한 줄 요약: mech-a 한 줄 / 해석: mech-a 해석 하나 / 우려: mech-a 우려 하나; 둘 / 일반지식: mech-a 일반지식 메모" in human
    assert "[2R · rel-b]" in human and "입장: 반대" in human
    assert "[rel-b] 반대 — rel-b 최종 입장" in human.split("[소수 의견]")[1], "동의가 아닌 좌석의 마지막 입장"
    for rule in ("### 1. 결론까지의 논리", "### 2. 배경지식으로 본 설명", "### 3. 심의가 다루지 않은 것", "### 4. 믿을 만한 정도",
                 "「[배경지식]」", "「일반적으로 ~ 범위」", "결정의 근거로 삼지 않는다", "새 결정을 내리지 말고"):
        assert rule in human, rule
    assert "### 한마디로" not in human, "쉬운 설명의 머리를 쓰지 않는다 — 과제 인사이트가 그 머리로 결론 줄을 찾는다"


def test_일반지식_칸이_없어도_된다(monkeypatch):
    events, llm = _run(monkeypatch, "auto", llm=_Llm(general=False))
    (_s, human), = llm.llm_cm
    assert "일반지식:" not in human and "[1R · mech-a] 한 줄 요약: mech-a 한 줄 / 해석: mech-a 해석 하나" in human
    assert _one(events, "delib", kind="commentary")["by"] == "llm"


def _big_parts(n_seats=12):
    rows = [(f"{r}R · s{i}", f"[{r}R · s{i}] " + "입장 " * 2000) for r in (1, 2) for i in range(n_seats)]
    return {"question": "질문 " * 500, "decision": "결정 " * 30000, "positions": rows, "dissent": "소수 " * 3000,
            "evidence": "\n".join(f"· [e:{i}] 근거 {i}" for i in range(2000))}


def test_좁은_창이면_칸마다_줄이고_알린다(monkeypatch):
    a._ctx_cache["n"] = 16000          # dev 16K 같은 좁은 창 — 쉬운 설명과 같은 바닥(7,000자)으로 센다
    path = {"by": "llm", "llm": None, "model": "glm-test", "ctx": 0, "out": 0}
    human, cut = dc.prompt(d, path, _big_parts())
    empty = dc.PROMPT.format(question="", decision="", positions="", dissent="", evidence="")
    room = d._text_turn_room(len(dc.SYSTEM) + len(empty), dc._FLOOR, 0)
    assert room == dc._FLOOR
    assert len(human) - len(empty) <= room * 1.02, (len(human) - len(empty), room)
    labels = " · ".join(cut)
    for lbl in ("질문", "결정문", "좌석 입장", "소수 의견", "근거 목록"):
        assert lbl in labels, cut
    for i in range(12):
        assert f"[1R · s{i}]" in human and f"[2R · s{i}]" in human, "줄마다 같은 몫 — 뒤 좌석 · 뒤 라운드가 통째로 빠지지 않는다"


def test_Claude_는_그_창으로_세어_줄이지_않는다(monkeypatch):
    a._ctx_cache["n"] = 16000
    p = _big_parts()
    human, cut = dc.prompt(d, {"by": "claude", "llm": None, "model": CLAUDE_MODEL, "ctx": 1_000_000, "out": 64000}, p)
    assert cut == [] and p["decision"] in human
    assert d._ctx_tokens() == 16000, "창을 세운 것은 셈하는 동안뿐이다"


def test_좁은_창의_카드가_사건으로_나간다(monkeypatch):
    a._ctx_cache["n"] = 16000

    class _Long(_Llm):
        async def text(self, obj, system, human, images=None):
            if "엔지니어링 톤" in system:
                return "결정 " * 20000
            return await super().text(obj, system, human, images)

    events, _ = _run(monkeypatch, "auto", llm=_Long())
    card = [c for c in _cards(events, included=False) if c["source"] == "의장 해설 입력 상한 초과"]
    assert len(card) == 1 and card[0]["notice"] is True and "의장 해설(glm-test)은 결정문" in card[0]["text"]
    assert _one(events, "delib", kind="commentary")["by"] == "llm"


def test_칸_몫은_무게대로_나누고_짧은_칸은_다_준다():
    caps = dc._alloc({"question": 100, "decision": 50000, "positions": 50000, "dissent": 50, "evidence": 30000}, 21000)
    assert caps["question"] == 100 and caps["dissent"] == 50
    assert sum(caps.values()) <= 21000 and caps["decision"] > caps["positions"] > caps["evidence"]
    assert dc._alloc({"question": 1, "decision": 2, "positions": 3, "dissent": 4, "evidence": 5}, 100) == \
        {"question": 1, "decision": 2, "positions": 3, "dissent": 4, "evidence": 5}
