# 큰 문서를 물음에 맞는 조각만 싣기(DOC_PICK_TOKENS) — 고르기 · 물러서기 · 이어지는 물음 · doc_read · 검토자 · 끈 상자는 종전 그대로
#
#   실행:  .venv/bin/python -m pytest tests/test_doc_pick.py -q
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import pytest  # noqa: E402

import app as a  # noqa: E402
from test_local_folder import _Script, _drive, _iso, _tool_msgs, _wire  # noqa: E402,F401  — 대본 모델 · 한 턴 돌리기는 같은 것을 쓴다

FACTS = {7: "소킹 시간을 줄이면 미함침 상태로 첫 충전에 들어간다.", 12: "안전에 관한 규정은 따로 둔다.", 23: "유리전이온도는 104.7 ℃ 이다.", 31: "[표 3]\n\n|온도|탄성률|\n|-|-|\n|25|3.1|"}
HEADS = {7: "2 배터리 › 2.1 화성", 23: "4 물성 › 4.2 열분석", 31: "5 표 모음"}


def _text(kind="c", toc=True, n=40, fill=900) -> str:
    units = [(i, HEADS.get(i, f"절 {i}"), FACTS.get(i, "") + "\n\n" + "가나다라마바사 " * (fill // 8)) for i in range(1, n + 1)]
    head = "---\nschema: hwax-doc/1\nsource: 보고서.docx\nkind: word\n---\n\n# 보고서\n\n"
    if toc:
        head += "차례\n" + "\n".join(f"- [{kind}.{i}] {h}" for i, h, _ in units) + "\n\n"
    return head + "".join(f"## [{kind}.{i}] {h}\n\n{b}\n\n" for i, h, b in units)


def _docs(**kw):
    return [{"name": "보고서.docx", "text": _text(**kw)}]


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setattr(a, "DOC_PICK_TOKENS", 4000)
    monkeypatch.setattr(a, "_ctx_cache", {"n": 262_144, "src": "server"})
    tok = a._turn_docs.set(None)
    yield
    a._turn_docs.reset(tok)


def _block(message, history=(), docs=None):
    return a._doc_block(docs or _docs(), asks=a._doc_asks(message, list(history)))


def _u(s):
    return {"role": "user", "content": s}


def _as(s):
    return {"role": "assistant", "content": s}


def test_맞는_조각과_차례만_싣고_얼마나_실었는지_말한다():
    b = _block("유리전이온도가 몇 도야?")
    assert FACTS[23] in b and "- [c.31] 5 표 모음" in b            # 답이 든 조각 · 차례 전체
    assert FACTS[7] not in b
    assert "낱장 40개 가운데 물음에 맞는 " in b.split("\n[문서 1/1", 1)[1].split("\n", 1)[0] and "doc_read" in b
    assert len(b) < len(_docs()[0]["text"]) / 3
    assert "모자라면 모델이 더 읽습니다" in a._doc_status(b, 1, 0)


@pytest.mark.parametrize("msg", ["이 문서 요약해줘", "전체적으로 검토해줘", "발표 대본 만들어줘", "팀에 공유할 메일 써 줘", "고마워", "음?",
                                 "이 보고서 뭐에 관한 거야?"])      # '관한' 은 한 조각에만 있지만 무게 1 — 막연한 물음이다
def test_통째로_봐야_하거나_실마리가_없으면_종전_그대로다(msg):
    assert _block(msg) == a._doc_block(_docs())


@pytest.mark.parametrize("msg", ["유리전이온도 알려줘", "유리전이온도를 설명해 주세요", "유리전이온도 찾아줘"])
def test_묻는_말의_줘는_고른다(msg):
    assert "개만 실림]" in _block(msg) and FACTS[23] in _block(msg)


def test_짧은_되물음은_앞_물음의_조각과_직전_답이_짚은_조각을_다시_싣는다():
    h = [_u("소킹 시간을 줄이면 뭐가 문제야?"), _as("미함침이 생깁니다 [c.7]. 탄성률은 [c.31] 표에 있습니다.")]
    b = _block("그 표는?", h)
    assert "개만 실림]" in b and FACTS[7] in b and "|25|3.1|" in b


def test_짚은_번호는_먼저_싣는다():
    assert FACTS[31] in _block("[c.31] 이 뭐야?")
    s = [{"name": "덱.pptx", "text": _text(kind="s")}]
    for q in ("슬라이드 7 은 무슨 뜻이야?", "7페이지는 무슨 뜻이야?", "7번 슬라이드가 왜 이래?"):
        assert FACTS[7] in _block(q, docs=s) and FACTS[23] not in _block(q, docs=s), q


def test_번호로_짚으면_그_조각만_준다_몫보다_커도_없다고_하지_않는다(monkeypatch):
    big = _docs(n=40, fill=900)
    big[0]["text"] = big[0]["text"].replace(FACTS[7], FACTS[7] + "\n\n" + "긴 표의 줄 " * 9000)
    llm, _ = _run(monkeypatch, [[("doc_read", {"units": ["c.1"]})], [("doc_read", {"units": ["[c.7]"]})], "네."], docs=big)
    one, seven = (str(m.content) for m in _tool_msgs(llm))
    assert one.startswith("## [c.1] ") and "## [c.1" not in one[5:]          # c.10 ~ c.19 가 딸려 오지 않는다
    assert FACTS[7] in seven and len(seven) > 40_000


def test_조각_번호는_제목과_함께_인용하라고_한다():
    assert "그 조각의 제목을 함께 적어라" in a._doc_block(_docs(n=5, fill=200))
    assert "그 조각의 제목을 함께 적어라" not in a._doc_block([{"name": "덱.pptx", "text": _text(kind="s", n=5, fill=200)}])


def test_작은_문서와_표지가_적은_문서는_종전_그대로다():
    small = _docs(n=6, fill=300)
    assert _block("유리전이온도가 몇 도야?", docs=small) == a._doc_block(small)
    few = [{"name": "a", "text": "유리전이온도 " + "가나다 " * 20000}]
    assert _block("유리전이온도가 몇 도야?", docs=few) == a._doc_block(few)


def test_차례가_없는_문서는_표지_줄로_차례를_만들어_준다():
    b = _block("유리전이온도가 몇 도야?", docs=[{"name": "덱.pptx", "text": _text(kind="s", toc=False)}])
    assert "차례\n[s.1] 절 1\n" in b and "[s.40] 절 40" in b and FACTS[23] in b


@pytest.mark.parametrize("line", ["- [c.{}] ", "[c.{}] ", "c.{} "])
def test_차례가_있으면_한_번_더_만들지_않는다(line):
    d = _docs()
    for i in range(1, 41):
        d[0]["text"] = d[0]["text"].replace(f"- [c.{i}] ", line.format(i), 1)
    b = _block("유리전이온도가 몇 도야?", docs=d)
    assert b.count("5 표 모음") == 1 and FACTS[23] in b


def test_끈_상자는_글도_도구도_종전_그대로다(monkeypatch):
    monkeypatch.setattr(a, "DOC_PICK_TOKENS", 0)
    assert _block("유리전이온도가 몇 도야?") == a._doc_block(_docs()) and a._doc_pick_share(_docs()) == 0


def _run(monkeypatch, steps, message="유리전이온도가 몇 도야?", docs=None, **kw):
    llm = _Script(steps=steps)
    _wire(monkeypatch, llm)
    out = asyncio.run(_drive(a.ChatRequest(groups=["portal-admin"], history=[], user_email="u1@corp.example", message=message,
                                           documents=_docs() if docs is None else docs, **kw)))
    return llm, out


def test_모델이_doc_read_로_실리지_않은_조각을_읽는다(monkeypatch):
    llm, _ = _run(monkeypatch, [[("doc_read", {"units": ["c.7"]})], [("doc_read", {"find": "탄성률"})], [("doc_read", {"doc": 3})], "읽었습니다."])
    assert llm.bound[-1] == {"doc_read"}
    first = "\n".join(str(m.content) for m in llm.seen[0])
    assert FACTS[23] in first and FACTS[7] not in first
    got = [str(m.content) for m in _tool_msgs(llm)]
    assert FACTS[7] in got[0] and got[0].startswith("## [c.7]") and "차례" not in got[0]
    assert "|25|3.1|" in got[1]
    assert got[2].startswith(a._TOOL_FAIL_MARK)


def test_맞는_조각이_없으면_없다고_말하고_차례를_가리킨다(monkeypatch):
    steps = [[("doc_read", {"find": "없는낱말"})], [("doc_read", {"units": ["c.999"]})], [("doc_read", {})], "못 찾았습니다."]
    llm, _ = _run(monkeypatch, steps)
    assert [str(m.content) for m in _tool_msgs(llm)] == ["맞는 조각이 없다 — 차례의 번호(예: c.12)로 다시 불러라"] * 3


def test_whole_은_전문을_준다(monkeypatch):
    llm, _ = _run(monkeypatch, [[("doc_read", {"whole": True})], "읽었습니다."])
    assert _tool_msgs(llm)[0].content == _docs()[0]["text"]


def test_큰_문서가_없는_턴은_도구를_묶지_않는다(monkeypatch):
    for docs in ([], _docs(n=5, fill=200)):
        assert _run(monkeypatch, ["네."], docs=docs)[0].bound == []


def test_문서_턴에_지은_에이전트를_문서_없는_턴이_다시_쓰지_않는다(monkeypatch):
    llm = _Script(steps=["네."])
    state = _wire(monkeypatch, llm)
    for docs in (_docs(), [], _docs()):
        asyncio.run(_drive(a.ChatRequest(groups=["portal-admin"], history=[], user_email="u1@corp.example", message="유리전이온도가 몇 도야?",
                                         documents=docs)))
    assert llm.bound == [{"doc_read"}] and len(state.agent_cache) == 2      # 문서 없는 턴은 따로 지었고, 셋째 턴은 첫 것을 다시 썼다


def test_검토자도_같은_조각만_본다():
    req = a.ChatRequest(groups=[], history=[], message="유리전이온도가 몇 도야?", documents=_docs())
    b = _block(req.message)
    a._turn_docs.set({"docs": _docs(), "shown": b[b.index("[문서 1/"):]})
    text = str(a._self_check_messages(req, "104.7 ℃ 입니다 [c.23].", [], [])[1].content)
    assert FACTS[23] in text and FACTS[7] not in text
