# '/보고서' 에 챗에 사람이 올린 그림도 그림 칸으로 — 포털이 이 대화의 서버 기록에서 확인한 주소만(HWAXPortal docs/report-figures RF-43)
"""왜 — RF-13 은 챗에 사람이 올린 그림(이력 사람 항목의 images)을 /보고서 가 보지 않는다고 남겼다(글에 주소가 없다). 사용자 결정(12-01) 「짓는다」.
이력은 브라우저가 보내므로 그것만으로는 남의 그림 · 남의 대화 그림을 가려내지 못한다 — 포털이 그 사람의 서버 대화 사본(답 meta.user_images)에서
확인한 주소(report_images)만 싣고, 밖의 것은 그 자리에 까닭을 남긴다. 고정하는 것.
  · 확인된 주소 — 그 발화의 회의록 줄 끝에 그림 줄로 더해 도구 그림과 같은 길(attach → 포털 /agent/figures/upload, 그 사람의 PAT)로 그림 칸이 된다.
  · 확인되지 않은 주소 — 올리지 않고 그 자리에 까닭, 셈(failed · failed_refs)에 든다.
  · report_images 가 없으면(옛 포털) · 스위치를 끄면(REPORT_FIG_UPLOADS=0) — 종전과 같은 호출 · 사건(바이트까지).
  · 에이전트 서버 /chat 이 요청의 report_images 를 run_report_save 에 넘긴다.
"""
import asyncio
import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import app  # noqa: E402
import deliberation as D  # noqa: E402
import report_figures as RF  # noqa: E402
from test_report_figures import PNG, PNG2, _name, figs  # noqa: E402, F401 — figs 는 픽스처


class _Tool:
    def __init__(self, out):
        self.out, self.calls = out, []

    async def ainvoke(self, args):
        self.calls.append(copy.deepcopy(args))
        return self.out


def _save(monkeypatch, history, report_images=None, pat="pat-kim"):
    tool = _Tool(json.dumps({"report_id": 58, "title": "t", "page_count": 1, "warnings": []}))

    async def fake_tools(app_, groups, user="", user_pat=""):
        return {"create_report_draft": tool}
    monkeypatch.setattr(D, "_tools_by_name", fake_tools)

    async def run():
        return [c async for c in D.run_report_save(None, "", history, [], user="kim@corp.com", user_pat=pat,
                                                   report_images=report_images)]
    events = asyncio.run(run())
    (res,) = [json.loads(e.decode().split("data: ", 1)[1]) for e in events if e.startswith(b"event: result")]
    (args,) = tool.calls
    return args, res, events


def _hist(*imgs, content="이 사진의 균열을 봐 줘"):
    return [{"role": "user", "content": content, "images": [f"/agent/artifacts/{n}" for n in imgs]},
            {"role": "assistant", "content": "모서리 균열로 보인다."}]


def test_확인된_올린_그림은_그_발화_자리에_표지로_남고_그림_칸이_된다(figs, monkeypatch):
    portal, _d = figs
    a = _name(PNG, "png")
    args, res, _ev = _save(monkeypatch, _hist(a), report_images=[f"/agent/artifacts/{a}"])
    minutes = args["blocks"]["minutes"]
    assert minutes[0] == "[사용자] 이 사진의 균열을 봐 줘\n[그림 1 — 사람이 올린 그림]", minutes
    (blk,) = args["extra_blocks"]
    assert blk["content"]["files"][0] == {"file_id": "f1", "caption": "그림 1 — 사람이 올린 그림", "alt": "사람이 올린 그림"}
    assert res["figures"] == {"found": 1, "attached": 1, "failed": 0, "reasons": [], "failed_refs": []}
    (got,) = portal.got
    assert got["auth"] == "Bearer pat-kim" and got["raw"] == PNG, "그 사람의 PAT 로 그 바이트를"
    assert got["meta"]["ref"] == f"/agent/artifacts/{a}" and got["meta"]["mime"] == "image/png"


def test_확인되지_않은_그림은_올리지_않고_그_자리에_까닭을_남기고_센다(figs, monkeypatch):
    portal, _d = figs
    a, b = _name(PNG, "png"), _name(PNG2, "png")
    args, res, _ev = _save(monkeypatch, _hist(a, b), report_images=[f"/agent/artifacts/{a}"])
    m0 = args["blocks"]["minutes"][0]
    assert m0.endswith(f"[그림 1 — 사람이 올린 그림]\n[그림 — 올리지 못함: {RF.NOT_OWNED} · 사람이 올린 그림]"), m0
    assert [g["raw"] for g in portal.got] == [PNG], "확인되지 않은 그림은 포털에 보내지 않는다"
    f = res["figures"]
    assert (f["found"], f["attached"], f["failed"]) == (2, 1, 1) and f["failed_refs"] == [f"/agent/artifacts/{b}"]
    assert f["reasons"] == [RF.NOT_OWNED] and "2장 중 1장" in res["content"]


def test_빈_확인_목록이면_하나도_올리지_않는다(figs, monkeypatch):
    portal, _d = figs
    a = _name(PNG, "png")
    args, res, _ev = _save(monkeypatch, _hist(a), report_images=[])
    assert portal.got == [] and "extra_blocks" not in args
    assert res["figures"]["attached"] == 0 and res["figures"]["failed"] == 1 and "싣지 못했다" in res["content"]


def test_옛_포털_이거나_끄면_종전과_같은_호출_사건이다(figs, monkeypatch):
    portal, _d = figs
    a = _name(PNG, "png")
    plain = [{"role": "user", "content": "이 사진의 균열을 봐 줘"}, {"role": "assistant", "content": "모서리 균열로 보인다."}]
    base_args, base_res, base_ev = _save(monkeypatch, plain)
    old_args, old_res, old_ev = _save(monkeypatch, _hist(a))            # report_images 없음(옛 포털)
    assert (old_args, old_res, old_ev) == (base_args, base_res, base_ev)
    monkeypatch.setattr(RF, "UPLOADS", False)
    off_args, off_res, off_ev = _save(monkeypatch, _hist(a), report_images=[f"/agent/artifacts/{a}"])
    assert (off_args, off_res, off_ev) == (base_args, base_res, base_ev) and portal.got == []
    assert "figures" not in base_res and "extra_blocks" not in base_args


def test_글_없이_그림만_올린_발화도_회의록에_자리가_있다(figs, monkeypatch):
    _portal, _d = figs
    a = _name(PNG, "png")
    args, _res, _ev = _save(monkeypatch, _hist(a, content=""), report_images=[f"/agent/artifacts/{a}"])
    assert args["blocks"]["minutes"][0] == "[사용자] [그림 1 — 사람이 올린 그림]"


def test_같은_그림을_다시_보여도_한_장이고_답에_실린_같은_그림과도_한_장이다(figs, monkeypatch):
    portal, _d = figs
    a = _name(PNG, "png")
    u = f"/agent/artifacts/{a}"
    history = [{"role": "user", "content": "봐 줘", "images": [u]}, {"role": "assistant", "content": f"이 그림 ![다시 본 그림]({u})"},
               {"role": "user", "content": "한 번 더", "images": [u]}]
    args, res, _ev = _save(monkeypatch, history, report_images=[u])
    assert len(portal.got) == 1 and len(args["extra_blocks"]) == 1 and res["figures"]["found"] == 1
    assert "[그림 1 — " in args["blocks"]["minutes"][2]


def test_회의록_상한_밖_발화의_그림은_세지_않는다(figs, monkeypatch):
    _portal, _d = figs
    monkeypatch.setattr(D, "_RA_MINUTES_MAX", 1)
    a = _name(PNG, "png")
    history = [{"role": "user", "content": "첫 물음"}, {"role": "user", "content": "둘째", "images": [f"/agent/artifacts/{a}"]}]
    args, res, _ev = _save(monkeypatch, history, report_images=[])
    assert "figures" not in res, "보고서에 자리가 없는 그림은 까닭도 셈도 없다(회의록 상한은 결과 문구가 따로 말한다)"


def test_꼴이_틀린_주소는_버린다():
    good = "/agent/artifacts/0a1b2c3d4e5f60718293.png"
    text, bad = RF.upload_lines([good, "/agent/artifacts/x.svg", "/ai-data-hub/attachments/a.png", "http://e/x.png", 3, None],
                                owned={good})
    assert text == f"![사람이 올린 그림]({good})" and bad == []
    assert RF.upload_lines("not-a-list", owned=set()) == ("", [])


def test_에이전트_서버_chat_이_report_images_를_넘긴다(monkeypatch):
    seen = {}

    async def fake(app_, note, history, groups, user="", user_pat="", report_images=None):
        seen.update(note=note, history=history, report_images=report_images)
        yield b"event: done\ndata: {}\n\n"
    monkeypatch.setattr(app, "run_report_save", fake)
    hist = [{"role": "user", "content": "q", "images": ["/agent/artifacts/0a1b2c3d4e5f60718293.png"]}]

    async def go():
        resp = await app.chat(app.ChatRequest(message="/보고서 결론", history=hist,
                                              report_images=["/agent/artifacts/0a1b2c3d4e5f60718293.png"]))
        return [c async for c in resp.body_iterator]
    asyncio.run(go())
    assert seen == {"note": "결론", "history": hist, "report_images": ["/agent/artifacts/0a1b2c3d4e5f60718293.png"]}
    assert app.ChatRequest(message="x").report_images is None, "없으면 None — 옛 포털과 같은 뜻"


def test_스위치는_기본_켬이고_0_이면_끈다():
    """첨부 그림(REPORT_FIG_ATTACHMENTS)과 같은 판단 — 기본 켬, 0 만 끈다(같은 읽기 꼴)."""
    src = (ROOT / "report_figures.py").read_text(encoding="utf-8")
    assert 'UPLOADS = os.environ.get("REPORT_FIG_UPLOADS", "1").strip() != "0"' in src
    assert 'ATTACHMENTS = os.environ.get("REPORT_FIG_ATTACHMENTS", "1").strip() != "0"' in src
    assert RF.UPLOADS is True
