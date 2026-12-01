# 전문가 고르기 평가기의 온톨로지 갈래(onto — off · rank · shadow) 시험 — 끄면 종전 그대로 · 엔진이 넘기는 자리에만 · 그림자 기록 안 더럽힘 · 나란히 보고
"""HWAXPortal docs/expert-ontology O0b · 관문 G-EO2. 창구(/seat-eval 의 onto)와 러너(tools/seat_eval.py --onto · onto)를 본다.
가짜 추천은 AIDataHub recommend_agents MCP 응답 꼴이고(test_seat_eval_window._rec_payload), onto 를 받으면 AIDataHub 처럼 줄마다 onto 칸을 싣고
rank 면 덧점을 점수에 더해 다시 선다. 질의에 '신뢰성' 이 든 때만 객체가 풀린다(rel-drop 에게만 덧점 1.0 — 1.5 + 1.0 로 맨 위).

  실행:  .venv/bin/python -m pytest tests/test_seat_eval_onto.py -q
"""
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app as a  # noqa: E402
import deliberation  # noqa: E402
import seat_probe  # noqa: E402
import thinking  # noqa: E402
from tools import seat_eval as se  # noqa: E402
from test_seat_eval_window import SECRET, _fake_tools, _post, _rec_payload, env  # noqa: E402, F401 — env 는 픽스처

_SIG = {"rel-drop": {"objects": 1, "strong": 2, "weak": 0, "bonus": 1.0}}


class _OntoRec:
    """onto 를 아는 recommend_agents — 받은 인자를 적는다. args 는 진짜 도구처럼 인자 이름 → 스키마(persona_links._tool_knows 가 본다)."""
    name, description = "recommend_agents", "x"

    def __init__(self, seen_args: list):
        self.seen = seen_args
        self.args = {"q": {"type": "string"}, "top_k": {"type": "integer"}, "onto": {"type": "string"}}

    async def ainvoke(self, args):
        self.seen.append(dict(args))
        top_k = int(args.get("top_k") or 5)
        d = _rec_payload(args["q"], 99)
        mode = args.get("onto")
        if mode in ("shadow", "rank"):
            hit = "신뢰성" in args["q"]                     # 질문에서 객체가 풀린 때만 신호가 있다
            for it in d["agents"]:
                if hit and it["agent_type"] in _SIG:
                    it["onto"] = dict(_SIG[it["agent_type"]])
            if mode == "rank":
                d["agents"].sort(key=lambda it: -(it["score"] + (it.get("onto") or {}).get("bonus", 0.0)))
            d["onto"] = {"mode": mode, "entities": int(hit), "agents": int(hit), "applied": mode == "rank" and hit, "verdict": None}
        d["agents"] = d["agents"][:top_k]
        return json.dumps(d, ensure_ascii=False)


@pytest.fixture
def onto_env(env, monkeypatch):
    rec_args: list = []

    async def _tbn(_app, _groups, *_a, **_k):
        t = _fake_tools(env["seen"])
        t["recommend_agents"] = _OntoRec(rec_args)
        return t
    monkeypatch.setattr(a, "_tools_by_name", _tbn)
    seat_probe._SEEN_Q.clear()
    return {**env, "rec_args": rec_args}


def _strip(items: list) -> list:
    """시각에 따라 달라지는 칸(ms · first)을 뺀 결과 — 두 요청의 결과를 견준다."""
    def walk(x):
        if isinstance(x, dict):
            return {k: walk(v) for k, v in x.items() if k not in ("ms", "first")}
        if isinstance(x, list):
            return [walk(v) for v in x]
        return x
    return walk(items)


# ── 창구 ─────────────────────────────────────────────────────────────────────
def test_끄면_요청과_응답이_종전_그대로다(onto_env):
    c = onto_env["client"]
    body = {"items": [{"qid": "A-1", "q": "힌지 낙하 크랙"}], "layers": ["rec", "discover", "summon"]}
    r0 = _post(c, body)
    assert r0.status_code == 200, r0.text
    out0 = r0.json()
    assert onto_env["rec_args"] and all("onto" not in x for x in onto_env["rec_args"]), onto_env["rec_args"]
    assert "onto" not in out0
    rec = out0["items"][0]["rec"]
    assert "onto" not in rec and all("onto" not in row for row in rec["ranked"]), "끈 쪽 줄에는 새 칸이 없다"
    onto_env["rec_args"].clear()
    seat_probe._SEEN_Q.clear()
    out_off = _post(c, {**body, "onto": "off"}).json()
    assert all("onto" not in x for x in onto_env["rec_args"]), "off 는 주지 않은 것과 같다"
    assert _strip(out_off["items"]) == _strip(out0["items"]) and "onto" not in out_off


def test_rank_는_엔진이_넘기는_자리에만_넘기고_신호를_싣는다(onto_env):
    c = onto_env["client"]
    r = _post(c, {"items": [{"qid": "A-1", "q": "힌지 낙하 신뢰성 크랙"}], "layers": ["rec", "discover", "screen"], "onto": "rank",
                  "run": "o1"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["onto"] == "rank" and out["read_only"] is True
    args = onto_env["rec_args"]
    assert len(args) == 3 and all(x.get("onto") == "rank" for x in args), args       # 첫 소집 · rec · 첫 좌석
    assert sorted(int(x.get("top_k") or 5) for x in args) == sorted([thinking.CANDIDATES, seat_probe.REC_K, 5])
    it = out["items"][0]
    rec = it["rec"]
    assert rec["ranked"][0]["key"] == "rel-drop" and rec["ranked"][0]["onto"] == _SIG["rel-drop"]
    assert all("onto" not in row for row in rec["ranked"][1:]), "신호가 없는 줄에는 칸이 없다(AIDataHub 처럼)"
    assert rec["onto"] == {"mode": "rank", "entities": 1, "agents": 1, "applied": True, "verdict": None}
    assert it["discover"]["seats"][0] == "rel-drop", "심의 첫 좌석도 덧점 순위로(SEAT_ONTO=rank 와 같은 자리)"
    assert it["summon"]["cands"][0]["key"] == "rel-drop" and "asked" in it["screen"]
    line = (onto_env["dir"] / "runs" / "o1.jsonl").read_text(encoding="utf-8")
    assert '"onto": "rank"' in line and "힌지" not in line, "박스 기록에 갈래를 적는다 — 질의 글 없이"


def test_축_겹은_rank_를_넘기고_반대_좌석은_넘기지_않는다(monkeypatch):
    """미리보기는 축 질의에도 SEAT_ONTO 를 넘기고(app._rank) 반대 좌석(_counter_seats → _discover)은 넘기지 않는다 — 창구도 같다."""
    seen: list = []
    tools = {"recommend_agents": _OntoRec(seen)}

    async def _axes(_llm, _tools, _q, _hist):
        return [{"domain": "rel", "phrase": "낙하 신뢰성"}]
    appmod = SimpleNamespace(_seat_axes=_axes)
    app_ = SimpleNamespace(state=SimpleNamespace(llm=None))
    got = asyncio.run(seat_probe._axes_layer(app_, appmod, tools, "q", "rank"))
    assert seen == [{"q": "낙하 신뢰성", "top_k": 8, "onto": "rank"}] and got["axes"][0]["seats"][0] == "rel-drop"
    seen.clear()
    asyncio.run(seat_probe._axes_layer(app_, appmod, tools, "q"))
    assert seen == [{"q": "낙하 신뢰성", "top_k": 8}], "끄면 종전 인자 그대로"
    src = Path(seat_probe.__file__).read_text(encoding="utf-8")
    assert "_counter_layer(app, tools, q," in src and "_counter_seats(tools, llm, q," in src, "반대 좌석 겹에는 onto 가 없다"


def test_꼴과_도구가_맞지_않으면_부르지_않고_거절한다(onto_env, env, monkeypatch):
    c = onto_env["client"]
    item = [{"qid": "A-1", "q": "힌지 낙하 크랙"}]
    for body, word in (({"items": item, "onto": "on"}, "onto 는"),
                       ({"items": item, "onto": "shadow", "layers": ["rec", "discover"]}, "rec 겹에만"),
                       ({"items": item, "onto": "shadow"}, "rec 겹에만"),                       # 겹을 안 주면 모든 겹
                       ({"items": item, "onto": "shadow", "layers": ["screen"]}, "rec 겹에만"),
                       ({"items": item, "onto": "rank", "layers": ["summon"], "summon_k": 3}, "위임 홉")):
        r = _post(c, body)
        assert r.status_code == 422 and word in r.json()["error"], (body, r.text)
    assert onto_env["rec_args"] == [] and env["seen"] == []

    async def _old(_app, _groups, *_a, **_k):                  # 옛 AIDataHub — 인자 목록에 onto 가 없다
        return _fake_tools(env["seen"])
    monkeypatch.setattr(a, "_tools_by_name", _old)
    r = _post(c, {"items": item, "onto": "rank", "layers": ["rec"]})
    assert r.status_code == 503 and "onto 인자를 모른다" in r.json()["error"]
    assert env["seen"] == [], "모르는 인자를 넘기면 추천이 통째로 실패한다 — 아무것도 부르지 않는다"
    assert _post(c, {"items": item, "layers": ["rec"]}).status_code == 200, "끈 요청은 옛 도구로도 된다"


def test_shadow_는_박스의_실사용_그림자_기록에_적지_않는다(onto_env, monkeypatch):
    import persona_links
    for k in ("day", "written", "error"):                       # 모듈의 그림자 상태를 끝나면 되돌린다
        monkeypatch.setitem(persona_links._SHADOW, k, persona_links._SHADOW.get(k))
    persona_links._SHADOW["day"] = None
    monkeypatch.setenv("PERSONA_SHADOW_LOG", "1")
    c = onto_env["client"]
    shadow_dir = onto_env["dir"] / "shadow"
    r = _post(c, {"items": [{"qid": "A-1", "q": "낙하 신뢰성 크랙"}], "layers": ["rec"], "onto": "shadow"})
    assert r.status_code == 200, r.text
    rec = r.json()["items"][0]["rec"]
    assert [x["key"] for x in rec["ranked"]][:2] == ["he-cad-step", "mech-drop"], "shadow 는 순위가 끈 쪽 그대로"
    assert next(x for x in rec["ranked"] if x["key"] == "rel-drop")["onto"]["bonus"] == 1.0
    assert rec["onto"]["applied"] is False
    r = _post(c, {"items": [{"qid": "A-2", "q": "다른 신뢰성 질의"}], "layers": ["rec", "discover", "summon"], "onto": "rank"})
    assert r.status_code == 200
    assert not shadow_dir.exists() or not any(shadow_dir.iterdir()), "평가 질의가 실사용 그림자 기록에 섞이지 않는다"
    # 엔진 함수에 shadow 를 넘기면 적는다 — 창구가 그것을 피하는 까닭(이 시험이 그 길을 잡을 수 있다는 확인)
    asyncio.run(deliberation._rank_keys({"recommend_agents": _OntoRec([])}, "신뢰성", onto="shadow"))
    assert shadow_dir.exists() and any(shadow_dir.iterdir())


# ── 러너 ─────────────────────────────────────────────────────────────────────
def test_re40_은_위_40명을_점수와_덧점의_합으로_다시_줄_세운다():
    res = {"rec": {"ranked": [{"key": "a", "score": 2.0}, {"key": "b", "score": 1.8, "onto": {"bonus": 0.5}},
                              {"key": "c", "score": 1.8}, {"key": "d", "score": 1.0, "onto": {"bonus": "x"}}]}}
    assert [r["key"] for r in se.rerank40(res)["rec"]["ranked"]] == ["b", "a", "c", "d"]
    assert [r["key"] for r in res["rec"]["ranked"]] == ["a", "b", "c", "d"], "원래 결과는 그대로 둔다"
    same = {"rec": {"ranked": [{"key": "x", "score": 1.0}, {"key": "y", "score": 1.0}]}}
    assert [r["key"] for r in se.rerank40(same)["rec"]["ranked"]] == ["x", "y"], "같으면 원래 차례(안정 정렬)"
    assert se.rerank40({"rec": {"ranked": [], "fallback": True}}) == {"rec": {"ranked": [], "fallback": True}}


def _sets(tmp_path: Path) -> Path:
    sets = tmp_path / "sets"
    sets.mkdir()
    (sets / "A.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in [
        {"qid": "A-1", "q": "낙하 신뢰성 크랙", "answer": "rel-drop", "answers_ok": ["rel-drop"], "confuser": "mech-drop",
         "split": "test", "domain": "rel", "branch": "hw"},
        {"qid": "A-2", "q": "힌지 낙하 크랙 원인", "answer": "mech-drop", "answers_ok": ["mech-drop"], "confuser": "mech-hinge",
         "split": "test", "domain": "mech", "branch": "hw"},
        {"qid": "A-3", "q": "UI 버벅임", "answer": "sw-ui", "answers_ok": ["sw-ui"], "confuser": "mech-drop", "split": "dev",
         "domain": "sw", "branch": "sw"}]), encoding="utf-8")
    (sets / "P.jsonl").write_text(json.dumps({"qid": "P-1", "q": "기구 낙하 해석", "answers_ok": ["mech-drop"], "answer": "mech-drop",
                                              "author": "pcb-warp", "domain": "mech", "branch": "hw"}, ensure_ascii=False) + "\n",
                                  encoding="utf-8")
    (sets / "C.jsonl").write_text(json.dumps({"qid": "C-1", "q": "낙하 신뢰성 카드 요지", "answer": "rel-drop", "domain": "rel",
                                              "branch": "hw"}, ensure_ascii=False) + "\n", encoding="utf-8")
    return sets


def test_러너_갈래는_끈_쪽을_바꾸지_않고_같은_지표를_나란히_낸다(onto_env, monkeypatch, tmp_path):
    c = onto_env["client"]
    bodies: list = []

    def _call(url, au, body, timeout=900.0):
        bodies.append(json.loads(json.dumps(body)))
        return _post(c, body, auth=au).json()
    monkeypatch.setattr(se, "call", _call)
    monkeypatch.setattr(se, "auth_header", lambda path=None: SECRET)
    sets = _sets(tmp_path)
    out0, out1 = tmp_path / "off", tmp_path / "on"
    assert se.main(["run", "--sets", str(sets), "--only", "A,P,C", "--run", "r0", "--out", str(out0), "--batch", "1"]) == 0
    b0 = list(bodies)
    bodies.clear()
    seat_probe._SEEN_Q.clear()
    seat_probe._VER_CACHE.update(at=0.0, ver=None, pool=None)
    assert se.main(["run", "--sets", str(sets), "--only", "A,P,C", "--run", "r0", "--out", str(out1), "--batch", "1",
                    "--onto", "rank,shadow"]) == 0
    # 끈 쪽 요청은 바이트까지 같다 — 갈래 요청은 그 뒤에 따로 간다
    assert [b for b in bodies if "onto" not in b] == b0
    arm_bodies = [b for b in bodies if "onto" in b]
    assert [(b["onto"], b["layers"]) for b in arm_bodies] == [("rank", se.LAYERS_OF["A"]), ("shadow", ["rec"])] * 2, \
        "A-test 두 질의 × 갈래 둘 — P(위임 홉) · C(카드 유래 — 누설)에는 가지 않는다"
    assert all(b["run"].endswith(f"-onto-{b['onto']}") for b in arm_bodies)
    # 끈 쪽 결과 자리 · 보고는 종전 그대로
    assert "onto" not in json.loads((out0 / "run.json").read_text(encoding="utf-8"))
    assert json.loads((out1 / "run.json").read_text(encoding="utf-8"))["onto"] == ["rank", "shadow"]
    rep0 = json.loads((out0 / "report.json").read_text(encoding="utf-8"))
    rep1 = json.loads((out1 / "report.json").read_text(encoding="utf-8"))
    assert set(rep0["sets"]) == set(rep1["sets"]) == {"A:test", "P", "C"}
    for k in rep0["sets"]:
        assert rep0["sets"][k]["groups"] == rep1["sets"][k]["groups"], k
    assert not (out0 / "onto.json").exists() and not (out0 / "onto-rank").exists()
    assert (se.arm_dir(out1, "rank") / "A.results.jsonl").is_file() and (se.arm_dir(out1, "shadow") / "A.results.jsonl").is_file()
    assert not (se.arm_dir(out1, "rank") / "P.results.jsonl").exists() and not (se.arm_dir(out1, "shadow") / "C.results.jsonl").exists()
    assert "낙하" not in (se.arm_dir(out1, "rank") / "A.results.jsonl").read_text(encoding="utf-8"), "갈래 결과에도 질의 글은 없다"
    # 나란히 — 지금 평가기와 같은 지표, 갈래마다 끈 쪽과 짝 비교
    rep = json.loads((out1 / "onto.json").read_text(encoding="utf-8"))
    assert rep["arms"] == ["rank", "shadow"] and list(rep["sets"]) == ["A:test"]
    s = rep["sets"]["A:test"]
    rank, re40 = s["arms"]["rank"]["metrics"], s["arms"]["re40"]["metrics"]
    assert (rank["acc1_strict"]["off"], rank["acc1_strict"]["on"], rank["acc1_strict"]["c"]) == (0.5, 1.0, 1), rank["acc1_strict"]
    assert rank["rr10_strict"] == {"n": 2, "off": 0.625, "on": 1.0, "diff": 0.375}, "A-1 의 정답이 4위 → 1위(운영자 뺌)"
    assert rank["discover_hit5"]["c"] == 1, "심의 첫 좌석도 같이 잰다"
    assert re40["acc1_strict"]["on"] == 1.0 and "discover_hit5" not in re40, "re40 은 rec 겹만"
    assert s["arms"]["rank"]["groups"]["branch:hw"]["acc3_strict"]["n"] == 2
    assert s["arms"]["rank"]["version_diff"] == [] and s["arms"]["rank"]["dropped"] == 0
    assert s["signal"]["shadow"] == {"n": 2, "with_entities": 0.5, "signal_rows": 0.5, "answer_signal": 0.5, "applied": 0.0,
                                     "verdict": {}}, "A-1 만 객체가 풀린다 — A-2 는 신호가 없어 rank 도 끈 쪽과 같다"
    assert s["signal"]["rank"]["applied"] == 0.5
    # 갈래 자리는 종전 report · compare 가 그대로 읽는다 — 어휘 칸은 갈래 자리로 정하지 않는다
    cmp_ = se.compare(out1, se.arm_dir(out1, "rank"))
    assert cmp_["sets"]["A:test"]["paired"]["acc1_strict"]["c"] == 1
    assert se.report(se.arm_dir(out1, "rank"))["sets"]["A:test"]["groups"]["all"]["acc1_strict"] == 1.0
    with pytest.raises(SystemExit):
        se.main(["bands", str(se.arm_dir(out1, "rank"))])
    assert not (sets / "bands.json").exists()
    # 다시 내기
    (out1 / "onto.json").unlink()
    assert se.main(["onto", str(out1)]) == 0 and (out1 / "onto.json").is_file()
    assert se.main(["onto", str(out0)]) == 2, "갈래 없이 돈 자리"
    with pytest.raises(SystemExit):
        se.main(["run", "--sets", str(sets), "--only", "A", "--out", str(tmp_path / "x"), "--onto", "rank,on"])
