# 20만 · 26만 토큰 창(중간 창)의 좌석 몫 — 지식카드 목표 몫과 조회 턴 역할, 몫을 전부 채워도 창을 넘지 않는다는 회계 증명
#
# HWAXPortal docs/delib-breadth W1(12-02) — cae00 의 심의 창(GLM 20만 · 챗 Qwen 26만 토큰)은 엔진 셈으로 「좁은 창」이라 좌석 지식카드가
# 3,500자(10장이면 장당 약 330자 — 머리줄만), 조회 턴의 역할이 앞 280자였다. 좁은 창은 덧붙는 몫이 발언 턴의 스키마 빈자리에 들고 사전
# 컨텍스트(근거 + 챗 맥락)가 나머지를 통째로 받아 남는 자리가 없다 — 카드를 키운 만큼 사전 컨텍스트에서 떼야 한다(_mid · _room_extra).
#
# 앞 절반은 숫자를 못박는다 — 1백만 토큰 창은 구현 전 코드에서 뜬 값 그대로, 128K 이하는 종전 그대로. 뒤 절반은 엔진 자신의 회계
# (_pre_avail · _room_extra · _speak_slack_chars · _PRE_SAFETY · _EVID_RESERVE)로 몫을 전부 채운 최악이 창 안에 든다는 것과, 스트림을
# 실제로 돌려 좌석이 받은 프롬프트로 같은 것을 본다.
#
#   실행:  .venv/bin/python -m pytest tests/test_window_budget_mid.py -q
import asyncio
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

import app  # noqa: E402
import delib_jobs  # noqa: E402
import deliberation as d  # noqa: E402

from test_delib_silent_drops import _Tool  # noqa: E402

_BIG = 1048576          # GLM-5.2 가정 창
_MID = (200000, 262144)  # cae00 GLM 5.3 Flash · 챗 Qwen
_SCHEMA = 40000          # _EVID_RESERVE 가운데 도구 스키마 몫(토큰) — 발언 턴은 도구를 묶지 않아 빈다


@pytest.fixture(autouse=True)
def _restore_ctx(monkeypatch):
    monkeypatch.delenv("DELIB_KNOWLEDGE_BUDGET", raising=False)
    saved = dict(app._ctx_cache)
    yield
    app._ctx_cache.clear()
    app._ctx_cache.update(saved)
    d._evid_cache.clear()
    d._free_tok_cache.clear()


def _win(tokens):
    app._ctx_cache["n"] = tokens
    d._evid_cache.clear()
    d._free_tok_cache.clear()


class _Recorder:
    """_free_gather_one 이 부르는 에이전트 자리 — 받은 메시지만 적는다(조회는 하지 않는다)."""

    def __init__(self):
        self.seen = []

    async def astream(self, inp, config=None, stream_mode=None):
        self.seen.append(inp["messages"])
        yield {"messages": []}


def _lookup_prompt(role, question="질문", ctx="맥락", prior=""):
    rec = _Recorder()
    asyncio.run(d._free_gather_one(rec, {"key": "mech-a", "role": role}, question, ctx, 3, prior))
    return rec.seen[0][0][1], rec.seen[0][1][1]


def _role_cap_seen():
    """조회 턴이 실제로 건 역할 상한(자) — 2만 자 역할을 주고 표식에서 읽는다."""
    sysmsg, _h = _lookup_prompt("역" * 20000)
    return int(re.search(r"…\[20,000자 중 앞 ([\d,]+)자\]", sysmsg).group(1).replace(",", ""))


# ── 숫자 — 창마다 (사전 컨텍스트, 근거, 챗 맥락, 공용 조회 천장, 지식카드, 조회 턴 역할, 사전 컨텍스트에서 뗀 덧붙는 몫) ─────────
# 종전(12-02 전) — 20만: (95,976 · 67,183 · 28,792 · 14,396 · 3,500 · 280 · 0), 26만: (156,659 · 109,661 · 46,997 · 23,498 · 3,500 · 280 · 0),
# 나머지 줄은 종전 그대로다(128K 이하는 바이트까지).
_NOW = {
    16384: (2000, 2000, 1000, 600, 3500, 280, 0),
    32768: (2000, 2000, 1000, 600, 3500, 280, 0),
    128000: (25668, 17967, 7700, 3850, 3500, 280, 0),
    200000: (70540, 49378, 21162, 14396, 12000, 1600, 25436),
    262144: (122121, 85484, 36636, 23498, 12000, 2097, 34538),
    _BIG: (556640, 389648, 166992, 58155, 19385, 8388, 232330),
}


@pytest.mark.parametrize("tokens", tuple(_NOW))
def test_창마다_몫의_숫자(tokens):
    _win(tokens)
    pre, evid, chat, share, kn, role, extra = _NOW[tokens]
    got = (d._pre_budget(), d._evid_budget(), d._chat_ctx_budget(), max(d._share_budget(r) for r in range(1, 9)),
           d._knowledge_budget(), _role_cap_seen(), d._room_extra())
    assert got == (pre, evid, chat, share, kn, role, extra), got


def test_1백만_토큰_창은_구현_전_값_그대로다():
    """몫 표의 다른 자리까지 — 구현 전 코드에서 뜬 값이다. 넓은 창의 회계에 '바닥이 창 몫보다 큰 자리' 를 더했지만 이 창은 모든 자리가
    창 몫이라 더하는 것이 0 이다."""
    _win(_BIG)
    assert d._wide() and not d._mid()
    assert (d._seat_room(), d._seat_ctx(), d._lookup_budget(), d._tool_inject_caps(), d._summary_max(), d._human_note_max(),
            d._carry_max(), d._role_req_max(), d._ser_clip(), d._transcript_clip()) == (
        969250, 193850, 77540, (38770, 38770), 29077, 9692, 29077, 9692, 0, 0)
    assert [d._share_budget(r) for r in (1, 2, 3, 8)] == [19385, 38770, 58155, 58155]


@pytest.mark.parametrize("tokens", (16384, 32768, 128000, 172843))
def test_128K_이하와_문턱_아래는_좁은_창_그대로다(tokens):
    _win(tokens)
    assert not d._wide() and not d._mid()
    assert d._knowledge_budget() == d._KNOWLEDGE_BUDGET_FLOOR == 3500 and d._room_extra() == 0 and _role_cap_seen() == 280
    assert d._pre_budget() == max(2000, d._pre_avail()), "좁은 창은 사전 컨텍스트에서 떼는 것이 없다"


def test_창이_커지면_지식카드_몫은_줄지_않는다():
    """중간 창이 넓은 창 문턱(약 30만 토큰)에서 넓은 창으로 넘어갈 때 지식카드가 목표 몫(12,000자)에서 창 몫(약 4,800자)으로 꺼지지
    않는다 — 넓은 창도 목표 몫 아래로 내리지 않는다."""
    seen, prev = [], 0
    for t in range(16384, 2 * _BIG, 7919):
        _win(t)
        kn = d._knowledge_budget()
        assert kn >= prev, (t, prev, kn)
        prev = kn
        seen.append(("wide" if d._wide() else "mid" if d._mid() else "narrow", kn))
    kinds = [k for i, (k, _n) in enumerate(seen) if i == 0 or seen[i - 1][0] != k]
    assert kinds == ["narrow", "mid", "wide"], f"창이 커지는 동안 갈래가 되돌아갔다 — {kinds}"


# ── 회계 — 몫을 전부 채워도 좌석 발언 턴이 창 안에 든다 ─────────────────────────────────────────
_SWEEP = (172844, 181000, 200000, 230000, 262144, 290000, 301000)


def _worst_chars():
    """좌석 발언 턴 하나의 가변부 최악 합(자) — 근거 · 챗 맥락 · 직전 라운드 · 덧붙는 여덟(조항·후보안과 지정 좌석 역할 포함)."""
    return (d._evid_budget() + d._chat_ctx_budget() + d._seat_ctx()
            + sum(d._extra_parts(d._knowledge_budget()).values()))


@pytest.mark.parametrize("tokens", _SWEEP)
def test_중간_창의_회계는_닫힌다(tokens):
    """사전 컨텍스트 + 덧붙는 몫 = 떼기 전의 자리 + 스키마 빈자리 — 덧붙는 몫이 는 만큼 사전 컨텍스트가 정확히 준다."""
    _win(tokens)
    assert d._mid() and not d._wide()
    parts = d._extra_parts(d._knowledge_budget())
    assert parts["knowledge"] == d._KNOWLEDGE_TOPK
    assert d._pre_budget() + sum(parts.values()) == d._pre_avail() + d._speak_slack_chars()
    assert d._pre_budget() >= d._SEAT_CTX_FLOOR, "중간 창은 사전 컨텍스트를 직전 라운드 바닥 아래로 줄이지 않는다"
    assert d._evid_budget() + d._chat_ctx_budget() <= d._pre_budget()


@pytest.mark.parametrize("tokens", _SWEEP + (302000, 400000, _BIG))
def test_몫을_전부_채운_최악도_창_안에_든다(tokens):
    """발언 턴은 도구를 안 묶으므로 스키마 몫(_EVID_RESERVE 의 40,000토큰)이 빈다 — 그것까지 넘기지 않는다. 회계 밖으로 남는 것(자기
    조회 자체 요약 · 질문)은 안전 여유에 든다 — 질문 5,000자가 들 자리가 남는다."""
    _win(tokens)
    worst = app._est_tokens("가" * _worst_chars()) + d._EVID_RESERVE - _SCHEMA
    assert worst <= tokens * 0.99, f"창 {tokens:,} 에서 좌석 발언 턴 최악 {worst:,}토큰 — 넘는다"
    summary = d._lookup_budget() // 8 if d._wide() else 400
    left = int(tokens * 0.99) - worst - app._est_tokens("가" * summary)
    assert left >= app._est_tokens("가" * 5000), f"창 {tokens:,} 에서 질문 몫이 {left:,}토큰뿐이다"


@pytest.mark.parametrize("tokens", _MID)
def test_중간_창은_종전엔_최악이_창을_넘었다(tokens):
    """종전(카드 3,500자 · 조항·후보안과 지정 좌석 역할은 회계 밖)으로 돌려 셈하면 같은 최악이 창을 넘는다 — 이 갈래가 고친 것이다."""
    _win(tokens)
    old = (d._pre_avail() + d._seat_ctx()
           + sum(d._extra_parts(d._KNOWLEDGE_BUDGET_FLOOR).values()))
    old_tok = app._est_tokens("가" * old) + d._EVID_RESERVE - _SCHEMA
    assert old_tok > tokens, (tokens, old_tok)


def test_카드_열_장이_온전히_드는_몫이다():
    """허브 절 본문 표본(dev 12-02)의 카드 한 줄은 p75 825자 · p90 1,558자다 — 1,100자 남짓 줄 열 장이 줄이지 않고 든다(장당 몫 약
    1,200자). 종전 3,500자는 장당 약 330자였다."""
    hits = [{"title": f"카드{i}", "record_id": f"r{i:02d}", "snippet": "가" * 1100 + f" [카드끝{i}]"} for i in range(10)]
    lines, dropped, trimmed = d.fit_knowledge_lines(hits, d._KNOWLEDGE_TOPK)
    assert (len(lines), dropped, trimmed) == (10, 0, 0) and all(f"[카드끝{i}]" in lines[i] for i in range(10))
    _lines, _dropped, old_trimmed = d.fit_knowledge_lines(hits, d._KNOWLEDGE_BUDGET_FLOOR)
    assert old_trimmed == 10


# ── 명시값(DELIB_KNOWLEDGE_BUDGET) — 넓은 창이 아니면 그 값, 넓은 창은 낮추기만, 중간 창은 회계에 센다 ─────────────────────
def test_명시한_지식카드_몫은_좁은_창에서_그_값이다(monkeypatch):
    _win(128000)
    monkeypatch.setenv("DELIB_KNOWLEDGE_BUDGET", "5000")
    assert d._knowledge_budget() == 5000 and d._room_extra() == 0


def test_명시한_지식카드_몫은_중간_창에서_그_값이고_회계에_든다(monkeypatch):
    _win(200000)
    base = d._pre_budget()
    monkeypatch.setenv("DELIB_KNOWLEDGE_BUDGET", "6000")          # 캐시를 비우지 않는다 — 명시값이 바뀌면 다시 셈해야 한다
    assert d._knowledge_budget() == 6000
    assert d._pre_budget() == base + 6000, "명시값이 줄인 몫만큼 사전 컨텍스트가 돌아오지 않았다 — 낡은 셈을 꺼냈다"
    monkeypatch.setenv("DELIB_KNOWLEDGE_BUDGET", "18000")
    assert d._knowledge_budget() == 18000 and d._pre_budget() == base - 6000


def test_명시한_지식카드_몫은_넓은_창에서_낮추기만_한다(monkeypatch):
    _win(_BIG)
    monkeypatch.setenv("DELIB_KNOWLEDGE_BUDGET", "5000")
    assert d._knowledge_budget() == 5000
    monkeypatch.setenv("DELIB_KNOWLEDGE_BUDGET", str(10 ** 9))
    assert d._knowledge_budget() == 19385


# ── 조회 턴 — 역할은 창의 1%(중간 · 넓은 창), 늘어난 몫은 이 턴 창의 여유 안에 든다 ───────────────────────
@pytest.mark.parametrize("tokens", _MID + (_BIG,))
def test_조회_턴은_레지스트리_역할과_리스크_좌석_역할을_통째로_받는다(tokens):
    """dev 레지스트리 1,001명의 역할은 가장 긴 것이 777자, 리스크 심사 좌석 계약을 붙인 역할도 1,463자다 — 20만 창부터 둘 다 든다."""
    _win(tokens)
    assert _role_cap_seen() == max(280, int(d._free_ctx_tokens() * 0.01))
    role = "".join(f"<{i:03d}>" + "역" * 15 for i in range(1463 // 20)) + "<끝>"
    sysmsg, _h = _lookup_prompt(role)
    assert f"전문가({role}). " in sysmsg, sysmsg[-200:]


@pytest.mark.parametrize("tokens", (128000,) + _MID + (_BIG,))
def test_조회_턴_최악도_창_안에_든다(tokens):
    """조회 턴 = 도구 스키마(_free_tool_tokens) + 프롬프트(역할 상한까지 찬 역할 · 논의 발췌 · 이미 조회된 것 목록 · 질문 2,000자) + 결과
    (호출 수 × _free_result_chars — 한국어 최악 환산). 중간 창에서 역할을 280자에서 창의 1% 로 늘린 몫이 이 턴 창이 남겨 둔 20%(출력 ·
    재시도 여유) 안에 들고, 모델이 쓸 자리가 창의 5% 넘게 남는다(128K 는 종전 그대로 — 견줌값)."""
    _win(tokens)
    gcap, pcap = d._gather_caps()
    sysmsg, human = _lookup_prompt("역" * 20000, "질" * 2000, "맥" * (gcap + 40), "목" * pcap)
    calls = 3
    total = (app._est_tokens_all(sysmsg + human) + d._free_tool_tokens()
             + calls * app._est_tokens_all("값" * d._free_result_chars(calls)))
    assert total <= tokens * 0.95, f"창 {tokens:,} 에서 조회 턴 최악 {total:,}토큰"


# ── 스트림 — 좌석이 실제로 받은 프롬프트 ─────────────────────────────────────────────────────
def _hits(n, size):
    return json.dumps({"hits": [{"title": f"카드{i}", "record_id": f"r{i:02d}", "snippet": "가" * size + f" [카드끝{i}]"}
                                for i in range(n)]}, ensure_ascii=False)


def _long(tag, n):
    """n 자 남짓의 한글 — 꼬리에 tag 를 둔다. 본문을 한글로만 채워 토큰 추정이 최악(1.05자/토큰)으로 잰다."""
    return "가" * n + f"[{tag}]"


def _seat_prompts(monkeypatch, tokens, hits):
    """20석 3라운드 심의를 끝까지 돌려 직전 라운드와 지식카드를 함께 받은 좌석 턴의 (시스템, 본문)을 받는다(수렴 라운드는 카드가 없다).

    좌석에 실리는 가변부를 하네스가 채울 수 있는 데까지 넘치게 채운다 — 근거(20만 자 한 건 — 근거 몫까지 줄여 싣는다) · 챗 맥락(사람
    발화 열둘 × 5,000자 — 좁은 · 중간 창은 발화당 4,000자에서 끊고 챗 몫까지 싣는다) · 직전 라운드(좁은 · 중간 창은 값마다 700자로
    끊으므로 좌석 스물이 값 넷씩 내면 직전 라운드 몫 48,000자를 넘는다) · 이어하기 요약 9,000자 · 사람 의견 3,000자 · 조항 12건 ×
    1,500자 · 후보안 8건 × 500자 · 지정 좌석 역할 3,000자 · 지식카드(hits)."""
    _win(tokens)
    seen = []

    async def _llm(_obj, system, human):
        m = re.search(r"당신은 '([^']+)' 전문가", system)
        if not m:
            return "결정: 진행한다"
        seen.append((system, human))
        k = m.group(1)
        return json.dumps({"lens": _long(f"{k}-관점", 3000), "reads": [_long(f"{k}-해석", 3000)],
                           "recommendation": _long(f"{k}-권장", 3000), "concerns": [_long(f"{k}-우려", 3000)],
                           "position_short": "요약", "concede": [], "rebut": [], "deepen": _long(f"{k}-심화", 3000),
                           "final_position": "최종", "non_negotiable": "", "vote": "진행", "stance": "동의"},
                          ensure_ascii=False)

    tools = {"agent_search": _Tool("agent_search", hits)}

    async def _fake_tools(*_a, **_k):
        return tools

    monkeypatch.setattr(d, "_tools_by_name", _fake_tools)
    monkeypatch.setattr(d, "_llm_text", _llm)
    stub = SimpleNamespace(state=SimpleNamespace(llm=object(), delib_llm=None))
    opts = {"personas": [{"key": f"dom{i:02d}-seat", "role": "역" * 3000} for i in range(20)],
            "rounds": 3, "free_tools": 0, "voc": "off", "rescreen": 0, "persona_knowledge": 1, "save_report": 0,
            "cross_exam": 0, "rebut_quote": 0,
            "evidence": [{"source": "E0", "result": _long("근거-끝", 200000)}],
            "human_note": _long("사람의견-끝", 3000), "continue_summary": _long("요약-끝", 9000),
            "non_negotiables": [_long(f"조항{i}-끝", 1500) for i in range(12)],
            "options": [_long(f"안{i}-끝", 500) for i in range(8)]}
    hist = [m for i in range(12) for m in ({"role": "user", "content": _long(f"챗{i}-끝", 5000)},
                                            {"role": "assistant", "content": "확인"})]

    async def go():
        return [delib_jobs._parse_sse(c) async for c in d.run_deliberation(stub, "힌지 크랙 원인", [], opts, history=hist)]

    events = asyncio.run(go())
    errs = [data for ev, data in events if ev == "error"]
    assert not errs, errs
    r2 = [(s, h) for s, h in seen if "[1라운드 전원]" in h and "[당신의 지식카드에서" in h]
    assert len(r2) >= 20, f"시험 전제 — 스무 좌석이 직전 라운드와 지식카드를 함께 받은 턴이 있다({len(r2)})"
    return r2


def _kb(human):
    return human.split("[당신의 지식카드에서", 1)[1].split("\n", 1)[1].split("\n\n[", 1)[0]


@pytest.mark.parametrize("tokens", _MID)
def test_중간_창의_좌석은_카드_열_장을_온전히_받는다(monkeypatch, tokens):
    r2 = _seat_prompts(monkeypatch, tokens, _hits(10, 1100))
    for _system, human in r2:
        assert [i for i in range(10) if f"[카드끝{i}]" in _kb(human)] == list(range(10)), "카드 열 장이 온전히 실리지 않았다"


@pytest.mark.parametrize("tokens", _MID)
def test_중간_창의_좌석_프롬프트는_몫을_다_채워도_창을_넘지_않는다(monkeypatch, tokens):
    """좌석이 받은 프롬프트(시스템 + 본문)를 글 전체로 잰다. 하네스가 채운 자리가 정말 찼는지 먼저 보고(근거 · 챗 맥락 · 직전 라운드 ·
    지식카드 · 이어하기 요약 · 사람 의견 · 조항과 후보안 · 지정 좌석 역할), 채우지 못한 덧붙는 몫(자기 조회와 그 자체 요약 · 공용 조회 ·
    지정 도구 — 자유 조회를 끈 하네스다)은 몫 그대로 더한다. 그래도 좌석의 답이 쓸 자리가 8,000토큰 넘게 남는다."""
    r2 = _seat_prompts(monkeypatch, tokens, _hits(12, 6000))
    unfilled = d._lookup_budget() + 400 + d._share_cap() + d._tool_inject_caps()[1]
    for system, human in r2:
        filled = {"근거": len(human.split("[e:1]", 1)[1].split("\n\n[", 1)[0]),
                  "챗 맥락": sum(len(ln) for ln in human.split("\n") if ln.startswith("· [c:")),
                  "직전 라운드": len(human.split("[1라운드 전원]", 1)[1].split("\n\n", 1)[0]),
                  "지식카드": len(_kb(human)),
                  "이어하기 요약": len(human.split("[이전 심의 요약", 1)[1].split("\n\n[", 1)[0]),
                  "조항·후보안": sum(len(ln) for ln in human.split("\n") if ln.startswith(("- 가", "· (")))}
        want = {"근거": d._evid_budget(), "챗 맥락": d._chat_ctx_budget(), "직전 라운드": d._seat_ctx(),
                "지식카드": d._knowledge_budget(), "이어하기 요약": d._summary_max(), "조항·후보안": 15000}
        short = {k: (filled[k], want[k]) for k in want if filled[k] < want[k] * 0.9}
        assert not short, f"시험 전제 — 채우지 못한 자리 {short}"
        assert "역" * 2000 in system, "시험 전제 — 지정 좌석 역할(2,000자)이 실렸다"
        used = app._est_tokens_all(system + human) + app._est_tokens_all("가" * unfilled)
        assert used + 8000 <= tokens, f"창 {tokens:,} 에서 좌석 프롬프트 {used:,}토큰 — 답 쓸 자리가 {tokens - used:,}토큰뿐이다"


def test_128K_창의_좌석은_종전대로_3500자_안에서_카드를_받는다(monkeypatch):
    r2 = _seat_prompts(monkeypatch, 128000, _hits(10, 1500))
    for _system, human in r2:
        kb = _kb(human)
        assert len(kb) <= 3500, len(kb)
        assert not [i for i in range(10) if f"[카드끝{i}]" in kb]
