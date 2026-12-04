# 웹 챗의 소스 토글(웹 · 학술 검색)이 묶기 · invoke_tool 경유 · 접두 꼴 모두에서 사외로 나가는 도구를 막는지 본다
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from langchain_core.tools import StructuredTool  # noqa: E402

import app as a  # noqa: E402

_SCHEMA = {"type": "object", "properties": {"name": {"type": "string"}, "arguments": {"type": "object"}}}


def _named(name: str) -> StructuredTool:
    async def _co(**kw):
        return "ok"
    return StructuredTool(name=name, description=name, coroutine=_co, args_schema={"type": "object", "properties": {}})


def _invoke(sent: list) -> StructuredTool:
    async def _co(**kw):
        sent.append(kw)
        return "보냈다"
    return a._cap_tool(StructuredTool(name="invoke_tool", description="안쪽 도구를 부른다", coroutine=_co, args_schema=_SCHEMA))


def _run_in_turn(off, coro_fn):
    """챗 턴처럼 끈 소스를 건 맥락에서 돌린다(새 이벤트 루프 — 맥락 변수는 그 안에서만)."""
    async def _go():
        a._turn_sources_off.set(off)
        return await coro_fn()
    return asyncio.run(_go())


@pytest.mark.parametrize("name, src", [
    ("search_web", "web"), ("search_scholar", "scholar"),
    ("heaxweb_research_mcp_search_web", "web"),        # 게이트웨이 겹침 접두 꼴
    ("webresearch_search_scholar", "scholar"),         # invoke_tool 이 받는 별칭(<백엔드 키>_<도구>)
    (" search_web ", "web"),                           # 게이트웨이처럼 앞뒤 공백을 걷는다
    ("search_internal", ""), ("agent_search", ""), ("search_web_cache_stats", ""),
])
def test_소스_판정은_원래_이름과_접두_꼴을_같은_소스로_본다(name, src):
    assert a._source_of(name) == src


def test_묶기는_끈_소스의_접두_꼴까지_빼고_켠_소스와_다른_도구는_남긴다():
    tools = [_named(n) for n in ("search_web", "heaxweb_research_mcp_search_web", "search_scholar", "agent_search")]
    kept = [t.name for t in a.gate_sources(tools, ["scholar"])]
    assert kept == ["search_scholar", "agent_search"]
    assert [t.name for t in a.gate_sources(tools, None)] == [t.name for t in tools], "sources 가 없으면 종전대로 전부"
    assert [t.name for t in a.gate_sources(tools, [])] == ["agent_search"], "빈 목록은 전부 끔"


@pytest.mark.parametrize("inner", ["search_web", "heaxweb_research_mcp_search_web", "webresearch_search_web"])
def test_끈_웹_소스는_invoke_tool_의_안쪽_이름으로도_부르지_않는다(inner):
    sent: list = []
    out = _run_in_turn(frozenset({"web"}), lambda: _invoke(sent).coroutine(name=inner, arguments={"q": "x"}))
    assert sent == [], "게이트웨이로 보내지 않는다"
    assert str(out).startswith(a._TOOL_FAIL_MARK) and "웹 검색을 꺼 두었다" in str(out)


def test_켠_소스와_소스가_아닌_도구는_invoke_tool_로_그대로_간다():
    sent: list = []
    inv = _invoke(sent)
    _run_in_turn(frozenset({"scholar"}), lambda: inv.coroutine(name="search_web", arguments={"q": "x"}))
    _run_in_turn(frozenset({"web", "scholar"}), lambda: inv.coroutine(name="agent_search", arguments={"q": "x"}))
    assert [s["name"] for s in sent] == ["search_web", "agent_search"]


def test_챗_턴_밖에서는_막지_않는다():
    sent: list = []
    asyncio.run(_invoke(sent).coroutine(name="search_web", arguments={"q": "x"}))
    assert [s["name"] for s in sent] == ["search_web"], "맥락 변수가 없으면(심의 · 시험의 직접 호출) 지난다"


def test_챗_턴이_요청의_소스로_끈_소스를_건다():
    src = Path(a.__file__).read_text(encoding="utf-8")
    body = src[src.index("async def _agent_stream_turn("):]
    body = body[:body.index("\nasync def ") if "\nasync def " in body else len(body)]
    assert "_turn_sources_off.set(frozenset(_SOURCE_TOOLS) - set(req.search_sources)" in body
    assert "if req.search_sources is not None else None" in body
