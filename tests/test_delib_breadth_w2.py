# 심의 생각의 폭 W2 — 첫 라운드 일반지식 칸(general)과 일반 시각 지정석(delib-generalist)이 프롬프트 · 전사 · 다음 라운드 · 의장 · 수치 대조까지 가는가
"""HWAXPortal docs/delib-breadth PLAN §1 W2 · context-notes DB-3.

엔진을 **실제로 끝까지 돌려** 본다(T7 시험과 같은 하네스 — 가짜 모델이 받은 프롬프트를 전부 적는다). 고정하는 것.
  · 첫 라운드 지시에 general 칸이 있고, 리스크 심사 계열의 지시는 종전 글자 그대로다.
  · 좌석이 낸 general 은 [일반지식] 표시를 달고 회의록(say · say_full) · 다음 라운드 좌석 · 의장에게 간다.
  · general 이 없거나 꼴이 틀려도 라운드가 선다(요구 키가 아니다).
  · 의장은 [일반지식] 을 저울질할 관점으로 받고, 출처 태깅을 켜면 [무근거] 가 아니라 그 좌석의 발언으로 단다.
  · 일반지식에만 있는 수치는 결정문 수치 대조에서 출처로 세지 않는다(출처 없는 수치 금지는 그대로).
  · 일반 시각 지정석은 기본으로 앉고, 손잡이 · 요청(generalist=false)이 끄면 없고, 리스크 심사 계열에는 없고, 좌석 상한이 찼으면 앉지 않고 알린다.
시험 세션은 conftest 가 DELIB_GENERALIST_SEAT=0 으로 띄운다 — 켜는 시험은 제 손으로 d._GENERALIST 를 켠다.
"""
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
import mcp_server as m  # noqa: E402

from test_delib_silent_drops import _pin_context, _Tool  # noqa: E402, F401

_SEATS = [{"key": "mech-a", "role": "기구 좌석 역할"}, {"key": "rel-b", "role": "신뢰성 좌석 역할"}]
_GEN_ITEM = "접착 계면의 습열 노화가 이 변경의 수명 한계를 바꾸는지 확인한다"
_INITIAL = "당신의 관점(lens"
_GK = d._GENERALIST_SEAT["key"]


def _seat_of(system: str) -> str:
    hit = re.search(r"당신은 '([^']+)' 전문가입니다", system)
    return hit.group(1) if hit else ""


def _seat_json(general=None, lens="관점") -> str:
    obj = {"lens": lens, "reads": [], "recommendation": "권장", "concerns": ["가", "나"], "position_short": "요약",
           "final_position": "최종 입장", "non_negotiable": "", "vote": "진행", "stance": "동의", "relevant": True, "reason": "연관"}
    if general is not None:
        obj["general"] = general
    return json.dumps(obj, ensure_ascii=False)


class _Tools(dict):
    def __bool__(self):
        return True

    def __contains__(self, _n):
        return True

    def get(self, name, default=None):
        return _Tool(name, {"recommend_agents": json.dumps([{"agent_type": s["key"]} for s in _SEATS]),
                            "create_report_draft": '{"report_id": 7}'}.get(name, '{"hits": []}'))

    def items(self):
        return []


def _run(monkeypatch, tmp_path, *, general=None, lens=None, job="default", advanced=None, personas=_SEATS, chair="결정문 본문",
         rounds=2):
    """deliberate_start 로 열어 엔진을 끝까지 돌린다. general · lens — 좌석 키 → 첫 라운드에 낼 general 칸 · lens(없으면 칸 없음 · '관점')."""
    import langgraph.prebuilt

    seen = []

    async def _fake_tools(*_a, **_k):
        return _Tools()

    async def _fake_llm(_llm, system, human):
        seen.append((system, human))
        if "엔지니어링 톤" in system:
            return chair
        k = _seat_of(system)
        if _INITIAL in human:
            return _seat_json((general or {}).get(k), (lens or {}).get(k, "관점"))
        return _seat_json()

    async def _fake_gather(_agent, persona, *_a, **_k):
        return persona["key"], [], "", ""

    monkeypatch.setattr(d, "_tools_by_name", _fake_tools)
    monkeypatch.setattr(d, "_llm_text", _fake_llm)
    monkeypatch.setattr(d, "_free_gather_one", _fake_gather)
    monkeypatch.setattr(d, "_tools_for_seat", lambda *_a, **_k: {})
    monkeypatch.setattr(d, "_app_of_tools", lambda: {})
    monkeypatch.setattr(app, "_area_of", lambda _n: ("", ""))
    monkeypatch.setattr(langgraph.prebuilt, "create_react_agent", lambda _llm, tools, **_k: object())
    monkeypatch.setattr(delib_jobs, "JOB_DIR", tmp_path)
    monkeypatch.setattr(delib_jobs, "_JOBS", {})
    monkeypatch.setattr(delib_jobs, "_TASKS", {})
    monkeypatch.setattr(m, "_APP", SimpleNamespace(state=SimpleNamespace(llm=object(), delib_llm=None)))

    async def go():
        out = await m.deliberate_start("후면 커버 접착제를 A 에서 B 로 바꿔도 되는가", job=job, rounds=rounds, personas=personas,
                                       advanced={"save_report": 0, **(advanced or {})})
        await delib_jobs._TASKS[out["job_id"]]
        return delib_jobs._JOBS[out["job_id"]]

    rec = asyncio.run(go())
    assert rec["status"] == "done", f"심의가 끝나지 않았다 — {rec['status']} · {rec.get('error')}"
    chair_h = next((h for s, h in seen if "엔지니어링 톤" in s), "")
    seat_calls = [(s, h) for s, h in seen if _seat_of(s)]
    return SimpleNamespace(job=rec, chair=chair_h, seat_calls=seat_calls, decision=str(rec.get("decision") or ""),
                           seats=[s.get("key") for s in rec.get("seats") or []],
                           origins={s.get("key"): s.get("origin") for s in rec.get("seats") or []})


def _r1(r):
    return [(s, h) for s, h in r.seat_calls if _INITIAL in h]


def _later(r):
    return [(s, h) for s, h in r.seat_calls if _INITIAL not in h]


# ── 도우미 ─────────────────────────────────────────────────────────
def test_일반지식_칸은_꼴만_본다():
    assert d._general_items([f"{d._GENERAL_TAG} 가", {"what": "나"}, 3, None, " ", True, "다"]) == ["가", "what: 나", "다"]
    assert d._general_items("한 줄") == ["한 줄"] and d._general_items(5) == [] and d._general_items(None) == []
    assert d._with_general_tag({"lens": "L"}) == {"lens": "L"}, "칸이 없으면 그대로다"
    assert d._with_general_tag({"general": ["가"]})["general"] == [f"{d._GENERAL_TAG} 가"]
    assert d._with_general_tag({"general": 7})["general"] == [], "꼴이 틀린 칸은 빈 배열 — 직렬화가 뺀다"
    assert '"general"' not in d._ser(d._with_general_tag({"lens": "L", "general": 7}), ("lens", "general"), primary="lens")


def test_회의록과_버블에_표시를_달고_싣는다():
    o = {"lens": "관점", "recommendation": "권장", "reads": ["해석"], "concerns": ["우려"], "general": [_GEN_ITEM, "둘째"]}
    full = d._say_of(1, o, full=True)
    assert f"카드 밖 관점 —\n- {d._GENERAL_TAG} {_GEN_ITEM}\n- {d._GENERAL_TAG} 둘째" in full
    assert f"{d._GENERAL_TAG} {_GEN_ITEM}" in d._say_of(1, o)
    plain = {k: v for k, v in o.items() if k != "general"}
    assert d._GENERAL_TAG not in d._say_of(1, plain, full=True) + d._say_of(1, plain), "칸이 없으면 종전 글 그대로다"


def test_요청_손잡이와_리스크_심사_가름():
    assert d._resolve_opts({"generalist": False}).generalist == 0 and d._resolve_opts({"generalist": "off"}).generalist == 0
    assert d._resolve_opts({"generalist": True}).generalist == 1 and d._resolve_opts({}).generalist == d._GENERALIST
    assert "generalist" in d._INT_KEYS and "generalist" in d._ONOFF_KEYS
    on = d._resolve_opts({"generalist": 1})
    assert d._generalist_on(on) and not d._breadth_off(on)
    for req in ({"generalist": 1, "chair_template": "risk-review"}, {"generalist": 1, "started_by": "app"}):
        o = d._resolve_opts(req)
        assert d._breadth_off(o) and not d._generalist_on(o), req


def test_좌석_어림에_일반_시각_지정석을_센다(monkeypatch):
    seats = [{"key": f"s{i}", "role": "역할"} for i in range(4)]
    monkeypatch.setattr(d, "_GENERALIST", 0)
    assert delib_jobs._seats_est({"personas": seats}) == 5
    monkeypatch.setattr(d, "_GENERALIST", 1)
    assert delib_jobs._seats_est({"personas": seats}) == 6
    assert delib_jobs._seats_est({"personas": seats, "generalist": 0}) == 5
    assert delib_jobs._seats_est({"personas": seats, "chair_template": "risk-review"}) == 5
    full = [{"key": f"s{i}", "role": "역할"} for i in range(d.MAX_REQ_SEATS + 3)]
    assert delib_jobs._seats_est({"personas": full}) == d.MAX_REQ_SEATS + 1, "상한이 찼으면 앉지 않는다 — 세지 않는다"


# ── W2a 일반지식 칸 ─────────────────────────────────────────────────
def test_첫_라운드_지시에_일반지식_칸이_있다(monkeypatch, tmp_path):
    r = _run(monkeypatch, tmp_path)
    assert len(_r1(r)) == len(_SEATS), "좌석마다 한 번 — 칸이 없어도 다시 묻지 않는다"
    for _s, h in _r1(r):
        assert d._GENERAL_ASK in h and "JSON {lens,reads:[],recommendation,concerns:[],general:[],position_short} 로." in h
    assert d._GENERAL_CHAIR not in r.chair, "아무도 일반지식을 내지 않았고 지정석도 없으면 의장 지시는 종전 그대로다"


@pytest.mark.parametrize("job,advanced", [("risk-review", {}), ("default", {"started_by": "app"})])
def test_리스크_심사_계열의_첫_라운드_지시는_종전_그대로다(monkeypatch, tmp_path, job, advanced):
    monkeypatch.setattr(d, "_GENERALIST", 1)
    r = _run(monkeypatch, tmp_path, job=job, advanced=advanced, general={"mech-a": [_GEN_ITEM]})
    assert _r1(r)
    for _s, h in _r1(r):
        assert ("이 주제에서 당신 도메인이 놓칠 리스크(concerns — 최소 2개), 현재 입장 한 줄 요약(position_short)을 "
                "JSON {lens,reads:[],recommendation,concerns:[],position_short} 로.") in h
        assert "general" not in h.split(_INITIAL, 1)[1]
    assert _GK not in r.seats, "리스크 심사 계열에는 켜도 앉지 않는다"
    assert d._GENERAL_CHAIR not in r.chair


def test_일반지식이_표시를_달고_회의록_다음_라운드_의장에_간다(monkeypatch, tmp_path):
    r = _run(monkeypatch, tmp_path, general={"mech-a": [_GEN_ITEM]})
    tagged = f"{d._GENERAL_TAG} {_GEN_ITEM}"
    # 다음 라운드 좌석 — 직전 라운드 전원 전사에 표시를 달고 실린다
    assert _later(r) and all(tagged in h for _s, h in _later(r))
    # 의장 — 라운드 전사에 실리고, 저울질할 관점이라는 지시를 받는다
    assert tagged in r.chair and d._GENERAL_CHAIR in r.chair
    assert d._GENERAL_CITE.format(r=1) not in r.chair, "출처 태깅을 켜지 않은 심의에는 [무근거] 곁 규칙을 붙이지 않는다"
    # 회의록 — 버블(say)과 기록(say_full)
    full = delib_jobs.transcript(r.job["id"], rnd=1, seat="mech-a", full=True)["turns"]
    bub = delib_jobs.transcript(r.job["id"], rnd=1, seat="mech-a")["turns"]
    assert full and f"카드 밖 관점 —\n- {tagged}" in full[0]["say"]
    assert bub and d._GENERAL_TAG in bub[0]["say"]
    other = delib_jobs.transcript(r.job["id"], rnd=1, seat="rel-b", full=True)["turns"]
    assert other and d._GENERAL_TAG not in other[0]["say"], "칸을 내지 않은 좌석의 발언은 종전 그대로다"


def test_출처_태깅을_켜면_일반지식은_무근거가_아니라_그_좌석_발언이다(monkeypatch, tmp_path):
    r = _run(monkeypatch, tmp_path, general={"mech-a": [_GEN_ITEM]}, advanced={"chair_cite": 1})
    assert "[무근거]" in r.chair and d._GENERAL_CITE.format(r=1) in r.chair and "[R1·좌석키·일반지식]" in r.chair


@pytest.mark.parametrize("bad", [None, [], "", 5, {"what": "딕셔너리 하나"}, [None, 3]])
def test_일반지식이_없거나_꼴이_틀려도_라운드가_선다(monkeypatch, tmp_path, bad):
    r = _run(monkeypatch, tmp_path, general={"mech-a": bad, "rel-b": bad})
    assert len(_r1(r)) == len(_SEATS), "general 은 요구 키가 아니다 — 다시 묻지 않는다"
    assert r.decision.startswith("결정문 본문") or "결정문 본문" in r.decision


def test_일반지식에만_있는_수치는_결정문_수치_대조의_출처가_아니다(monkeypatch, tmp_path):
    chair = "결정문 본문 — 접착 강도 기준은 1234.5 로 본다"
    r = _run(monkeypatch, tmp_path, chair=chair, general={"mech-a": ["접착 강도가 일반적으로 1234.5 근방인지 확인"]})
    assert "`1234.5`" in r.decision, "일반지식 칸에만 있는 수치가 출처로 세어졌다"
    # 같은 수치를 보통 발언(lens)에서 냈으면 종전대로 그 발언이 출처다
    r2 = _run(monkeypatch, tmp_path, chair=chair, lens={"mech-a": "접착 강도 1234.5 를 기준으로 본다"})
    assert "`1234.5`" not in r2.decision


# ── W2b 일반 시각 지정석 ─────────────────────────────────────────────
def test_일반_시각_지정석은_기본으로_앉는다(monkeypatch, tmp_path):
    monkeypatch.setattr(d, "_GENERALIST", 1)
    r = _run(monkeypatch, tmp_path)
    assert r.seats == [s["key"] for s in _SEATS] + [_GK] and r.origins[_GK] == "generalist"
    sys_g = [s for s, _h in r.seat_calls if _seat_of(s) == _GK]
    assert sys_g and all(d._GENERALIST_SEAT["role"] in s for s in sys_g), "역할이 좌석 시스템 프롬프트에 실린다"
    assert any(_GK in h for s, h in _later(r) if _seat_of(s) != _GK), "다음 라운드 좌석이 그 발언을 본다"
    assert d._GENERAL_CHAIR in r.chair and "일반 시각 지정석 1명(delib-generalist)" in r.chair


def test_일반_시각_지정석의_수치는_출처가_아니다(monkeypatch, tmp_path):
    monkeypatch.setattr(d, "_GENERALIST", 1)
    r = _run(monkeypatch, tmp_path, chair="결정문 본문 — 4321.5 를 넘지 않게 한다", lens={_GK: f"{d._GENERAL_TAG} 보통 4321.5 를 넘지 않는다"})
    assert "`4321.5`" in r.decision


@pytest.mark.parametrize("knob,req", [(0, None), (1, False), (1, "off")])
def test_손잡이나_요청이_끄면_없다(monkeypatch, tmp_path, knob, req):
    monkeypatch.setattr(d, "_GENERALIST", knob)
    r = _run(monkeypatch, tmp_path, advanced={} if req is None else {"generalist": req})
    assert _GK not in r.seats and d._GENERAL_CHAIR not in r.chair


def test_끈_심의는_이어받은_자리도_비운다(monkeypatch, tmp_path):
    monkeypatch.setattr(d, "_GENERALIST", 1)
    carried = _SEATS + [{"key": _GK, "role": d._GENERALIST_SEAT["role"], "origin": "generalist"}]
    r = _run(monkeypatch, tmp_path, personas=carried, advanced={"generalist": 0})
    assert r.seats == [s["key"] for s in _SEATS]
    r2 = _run(monkeypatch, tmp_path, personas=carried)
    assert r2.seats.count(_GK) == 1 and r2.origins[_GK] == "generalist", "켠 심의는 이어받은 자리를 겹쳐 앉히지 않는다"


def test_좌석_상한이_찼으면_앉히지_않고_알린다(monkeypatch, tmp_path):
    monkeypatch.setattr(d, "_GENERALIST", 1)
    monkeypatch.setattr(d, "MAX_REQ_SEATS", len(_SEATS))
    r = _run(monkeypatch, tmp_path)
    assert _GK not in r.seats and len(r.seats) == len(_SEATS), "상한을 넘겨 앉혔다"
    notes = [x for x in r.job.get("evidence_omitted") or [] if x.get("source") == "일반 시각 지정석 미착석"]
    assert notes and f"좌석 상한 {len(_SEATS)}석" in notes[0]["text"] and "DELIB_MAX_SEATS" in notes[0]["text"]
    # 반대석은 상한 밖이다 — 원인 규명(반증 지정석)에서 지정 좌석이 상한보다 하나 적으면 일반 시각 지정석이 앉는다
    monkeypatch.setattr(d, "MAX_REQ_SEATS", len(_SEATS) + 1)
    r2 = _run(monkeypatch, tmp_path, job="diagnosis")
    assert r2.seats == [s["key"] for s in _SEATS] + [d._CHAIR_ADVERSARY["diagnosis"]["key"], _GK]
