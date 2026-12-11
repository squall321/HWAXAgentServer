# PC 에이전트 GLM 길(anthropic_compat — HWAXPortal docs/local-workspace §3.3) 시험 — 요청 번역 표 · 비스트리밍 답 · 스트림 사건 차례 · 조각마다 흘리기 · 비스트리밍 상류 지어 내기 · 창 넘침 문구 · 오류 꼴 · 한도 429 · 머리 403 · 관문 역할 pc · count_tokens
#
# 상류는 httpx.MockTransport 가짜뿐이다 — 실제 LLM 에 닿지 않는다. 앱은 기동 절차를 열지 않은 채(TestClient 를 with 없이) 라우트만 부른다.
#
#   실행:  .venv/bin/python -m pytest tests/test_anthropic_compat.py -q
import asyncio
import inspect
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import anthropic_compat as ac  # noqa: E402
import app as a  # noqa: E402
import llm_gate  # noqa: E402
import usage_tokens  # noqa: E402

USER = "kim@corp.test"
HDR = {"X-HWAX-User": USER, "anthropic-version": "2023-06-01", "anthropic-beta": "claude-code-20250219"}
GLM_URL = f"{a.VLLM_BASE_URL.rstrip('/')}/chat/completions"
TOOLU = re.compile(r"^toolu_[0-9a-f]{24}$")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    ac._reset_for_tests()
    usage_tokens._reset_for_tests()
    llm_gate.configure({})
    monkeypatch.setattr(ac, "GLM_NOSTREAM", False)
    monkeypatch.setattr(ac, "GLM_EFFORT", "")
    monkeypatch.setattr(a.app.state, "chat_llm_cfg", None, raising=False)
    monkeypatch.setattr(a.app.state, "chat_llm_info", {"enabled": False}, raising=False)
    yield
    llm_gate.configure({})
    assert ac.LIMITER.total == 0 and not ac.LIMITER.by_user, "한도 자리가 새었다"


class Up:
    """가짜 상류 — 받은 요청(주소 · 머리 · 본문)을 적고 respond(request) 의 답을 돌려준다(코루틴이어도 된다)."""

    def __init__(self, respond):
        self.respond, self.seen = respond, []

    async def __call__(self, request: httpx.Request):
        self.seen.append((str(request.url), dict(request.headers), json.loads(request.content)))
        r = self.respond(request)
        if inspect.isawaitable(r):
            r = await r
        return r


def _wire(monkeypatch, respond) -> Up:
    up = Up(respond)
    monkeypatch.setattr(ac, "_new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(up)))
    return up


def _client() -> TestClient:
    return TestClient(a.app)


def _full(content="", tool_calls=None, finish="stop", usage=None, model="glm-test", stop_reason=None):
    msg = {"role": "assistant", "content": content, "reasoning_content": "생각 글 — 보내지 않는다"}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    ch = {"index": 0, "message": msg, "finish_reason": finish}
    if stop_reason is not None:
        ch["stop_reason"] = stop_reason
    return {"id": "x", "object": "chat.completion", "model": model, "choices": [ch],
            "usage": usage if usage is not None else {"prompt_tokens": 120, "completion_tokens": 30,
                                                      "prompt_tokens_details": {"cached_tokens": 64}}}


def _tc(name, args, i="call_1"):
    return {"id": i, "type": "function", "function": {"name": name, "arguments": args}}


def _chunk(delta=None, finish=None, usage=None):
    d = {"id": "c", "object": "chat.completion.chunk", "model": "glm-test", "choices": []}
    if delta is not None or finish is not None:
        d["choices"] = [{"index": 0, "delta": delta or {}, "finish_reason": finish}]
    if usage is not None:
        d["usage"] = usage
    return f"data: {json.dumps(d, ensure_ascii=False)}\n\n"


def _events(text: str) -> list[tuple[str, dict]]:
    out = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        ev = data = None
        for line in block.split("\n"):
            if line.startswith("event: "):
                ev = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
        assert ev == data["type"], (ev, data)
        out.append((ev, data))
    return out


def _req(**kw) -> dict:
    return {"model": "hwax-glm", "max_tokens": 1024, "messages": [{"role": "user", "content": "안녕"}], **kw}


# ── 요청 번역 표 ─────────────────────────────────────────────────────────────────────────────────────────────
def test_요청_번역_표():
    req = {
        "model": "hwax-glm", "max_tokens": 50000, "temperature": 0.7, "top_p": 0.9, "top_k": 5,
        "stop_sequences": ["###", ""], "metadata": {"user_id": "u"}, "thinking": {"type": "enabled", "budget_tokens": 9000},
        "system": [{"type": "text", "text": "You are Claude Code.", "cache_control": {"type": "ephemeral"}},
                   {"type": "text", "text": "규칙 둘."}],
        "tools": [{"name": "Read", "description": "파일 읽기", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
                   "cache_control": {"type": "ephemeral"}},
                  {"type": "web_search_20250305", "name": "web_search", "max_uses": 8}],
        "tool_choice": {"type": "any", "disable_parallel_tool_use": True},
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "이 그림 봐", "cache_control": {"type": "ephemeral"}},
                                         {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"}}]},
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "속생각", "signature": "sig"},
                                              {"type": "text", "text": "읽어 보겠다."},
                                              {"type": "tool_use", "id": "toolu_a", "name": "Read", "input": {"path": "a.py"}},
                                              {"type": "tool_use", "id": "toolu_b", "name": "Read", "input": {"path": "b.png"}}]},
            {"role": "user", "content": [
                {"type": "text", "text": "<system-reminder>기억</system-reminder>"},
                {"type": "tool_result", "tool_use_id": "toolu_a", "content": "print(1)", "cache_control": {"type": "ephemeral"}},
                {"type": "tool_result", "tool_use_id": "toolu_b", "is_error": False,
                 "content": [{"type": "text", "text": "그림 하나"},
                             {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "UE5H"}}]}]},
            {"role": "assistant", "content": [{"type": "redacted_thinking", "data": "x"}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_c", "content": "없다", "is_error": True}]},
        ],
    }
    body = ac.to_openai(req, model="glm-5", max_tokens_cap=32768, temperature_default=0.0)
    blob = json.dumps(body, ensure_ascii=False)
    assert "cache_control" not in blob and "속생각" not in blob and "signature" not in blob, "cache_control · 생각 글이 남았다"
    assert "thinking" not in body and "metadata" not in body and "top_k" not in body
    assert body["model"] == "glm-5" and body["max_tokens"] == 32768, "max_tokens 는 PC_LLM_MAX_TOKENS 로 깎는다"
    assert (body["temperature"], body["top_p"], body["stop"]) == (0.7, 0.9, ["###"])
    assert body["tools"] == [{"type": "function", "function": {"name": "Read", "description": "파일 읽기",
                                                               "parameters": req["tools"][0]["input_schema"]}}], "서버 도구는 뺀다"
    assert body["tool_choice"] == "required" and body["parallel_tool_calls"] is False
    m = body["messages"]
    assert m[0] == {"role": "system", "content": "You are Claude Code.\n\n규칙 둘."}
    assert m[1] == {"role": "user", "content": [{"type": "text", "text": "이 그림 봐"},
                                                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}}]}
    assert m[2]["role"] == "assistant" and m[2]["content"] == "읽어 보겠다."
    assert [(c["id"], c["function"]["name"], json.loads(c["function"]["arguments"])) for c in m[2]["tool_calls"]] == [
        ("toolu_a", "Read", {"path": "a.py"}), ("toolu_b", "Read", {"path": "b.png"})]
    # 도구 결과가 같은 메시지의 글보다 앞 — tool 둘, 그다음 그림(도구 결과의 것이 먼저)과 글을 실은 user 하나
    assert m[3] == {"role": "tool", "tool_call_id": "toolu_a", "content": "print(1)"}
    assert m[4] == {"role": "tool", "tool_call_id": "toolu_b", "content": "그림 하나"}
    assert m[5]["role"] == "user" and [p["type"] for p in m[5]["content"]] == ["text", "image_url", "text"]
    assert m[5]["content"][1]["image_url"]["url"] == "data:image/png;base64,UE5H"
    assert m[5]["content"][2]["text"] == "<system-reminder>기억</system-reminder>"
    # 생각 글뿐이던 assistant 는 빠지고, 오류 결과는 표지가 붙는다
    assert m[6] == {"role": "tool", "tool_call_id": "toolu_c", "content": "[error] 없다"} and len(m) == 7


@pytest.mark.parametrize("tc,want", [
    ({"type": "auto"}, "auto"), ({"type": "any"}, "required"), ({"type": "none"}, "none"),
    ({"type": "tool", "name": "Read"}, {"type": "function", "function": {"name": "Read"}}), (None, None)])
def test_tool_choice_네_갈래(tc, want):
    req = _req(tools=[{"name": "Read", "input_schema": {"type": "object"}}], **({"tool_choice": tc} if tc else {}))
    body = ac.to_openai(req, model="m", max_tokens_cap=32768)
    assert body.get("tool_choice") == want and "parallel_tool_calls" not in body


def test_max_tokens_와_temperature_기본값():
    assert ac.to_openai(_req(max_tokens=1000), model="m", max_tokens_cap=32768)["max_tokens"] == 1000
    no_mt = {k: v for k, v in _req().items() if k != "max_tokens"}
    body = ac.to_openai(no_mt, model="m", max_tokens_cap=4096, temperature_default=0.0)
    assert body["max_tokens"] == 4096 and body["temperature"] == 0.0, "요청이 비우면 서버의 LLM_TEMPERATURE 다(_mk_llm 과 같다)"
    assert "tools" not in ac.to_openai(_req(tool_choice={"type": "any"}), model="m", max_tokens_cap=1), "도구 없이 tool_choice 만 오면 싣지 않는다"
    with pytest.raises(ac.BadRequest):
        ac.to_openai({"model": "m", "messages": []}, model="m", max_tokens_cap=1)
    with pytest.raises(ac.BadRequest):
        ac.to_openai({"model": "m", "messages": [{"role": "system", "content": "x"}]}, model="m", max_tokens_cap=1)


# ── 비스트리밍 ───────────────────────────────────────────────────────────────────────────────────────────────
def test_비스트리밍_답_글과_도구_호출(monkeypatch):
    monkeypatch.setattr(ac, "GLM_EFFORT", "high")
    up = _wire(monkeypatch, lambda r: httpx.Response(200, json=_full(
        "고치겠다.", [_tc("Edit", '{"path": "a.py", "old": "1"}'), _tc("Bash", '{"cmd": "ls', "call_2")], finish="tool_calls")))
    r = _client().post("/pc-llm/v1/messages?beta=true", headers=HDR,
                       json=_req(max_tokens=64000, tools=[{"name": "Edit", "input_schema": {"type": "object"}},
                                                          {"name": "Bash", "input_schema": {"type": "object"}}]))
    assert r.status_code == 200, r.text
    msg = r.json()
    assert msg["type"] == "message" and msg["role"] == "assistant" and msg["model"] == "hwax-glm", "모델 이름은 요청 그대로"
    assert msg["id"].startswith("msg_") and msg["stop_reason"] == "tool_use" and msg["stop_sequence"] is None
    kinds = [b["type"] for b in msg["content"]]
    assert kinds == ["text", "tool_use", "text", "tool_use"], kinds
    assert msg["content"][0]["text"] == "고치겠다."
    assert msg["content"][1]["name"] == "Edit" and msg["content"][1]["input"] == {"path": "a.py", "old": "1"}
    assert "JSON 객체가 아니어서" in msg["content"][2]["text"] and '{"cmd": "ls' in msg["content"][2]["text"]
    assert msg["content"][3]["input"] == {} and all(TOOLU.match(b["id"]) for b in msg["content"] if b["type"] == "tool_use")
    assert msg["usage"] == {"input_tokens": 120, "output_tokens": 30, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    assert "생각 글" not in r.text, "reasoning_content 는 v1 에서 보내지 않는다(LW-10)"
    url, headers, sent = up.seen[0]
    assert url == GLM_URL and headers["authorization"] == f"Bearer {a.VLLM_API_KEY}"
    assert sent["model"] == a.VLLM_MODEL and sent["stream"] is False and "stream_options" not in sent
    assert sent["max_tokens"] == 32768 and sent["chat_template_kwargs"] == {"reasoning_effort": "high"}
    assert "anthropic" not in json.dumps(headers).lower() and "x-session-affinity" not in headers, "GLM 길은 대화 머리를 싣지 않는다"
    # 사람별 LLM 토큰 — 종류 pc · 그 사람 · 상류 모델 이름
    rows = {k: v for k, v in usage_tokens._ACC.items() if k[2] == "pc"}
    assert [(k[1], k[3]) for k in rows] == [(USER, "glm-test")] and list(rows.values())[0][2:] == [120, 30, 64, 0, 0], "사내 GLM 에는 캐시 쓰기가 없다"
    assert ac.health() == {"inflight": 0, "calls": 1, "errors": 0, "rate_limited": 0, "by_model": {"hwax-glm": 1}}


def test_정지_글과_길이_끊김():
    m = ac.message_from_openai(_full("a###", finish="stop", stop_reason="###"), model="x", msg_id="msg_1", input_estimate=5,
                               stop_sequences=["###"])
    assert (m["stop_reason"], m["stop_sequence"]) == ("stop_sequence", "###")
    m = ac.message_from_openai(_full("a", finish="length", usage={}), model="x", msg_id="msg_1", input_estimate=5)
    assert m["stop_reason"] == "max_tokens" and m["usage"]["input_tokens"] == 5, "사용량이 없으면 입력은 어림"


# ── 스트림 ──────────────────────────────────────────────────────────────────────────────────────────────────
STREAM = [
    _chunk({"role": "assistant", "content": ""}),
    _chunk({"reasoning_content": "속으로 생각"}),
    _chunk({"content": "파일을 "}),
    _chunk({"content": "보겠다."}),
    _chunk({"tool_calls": [{"index": 0, "id": "chatcmpl-tool-1", "type": "function", "function": {"name": "Read", "arguments": ""}}]}),
    _chunk({"tool_calls": [{"index": 0, "function": {"arguments": '{"pa'}}]}),
    _chunk({"tool_calls": [{"index": 0, "function": {"arguments": 'th": "a.py"}'}}]}),
    _chunk({"tool_calls": [{"index": 1, "id": "chatcmpl-tool-2", "type": "function", "function": {"name": "Grep", "arguments": '{"q":'}}]}),
    _chunk({"tool_calls": [{"index": 1, "function": {"arguments": ' "x"}'}}]}),
    _chunk({}, finish="tool_calls"),
    _chunk(usage={"prompt_tokens": 900, "completion_tokens": 40}),
    "data: [DONE]\n\n",
]


def test_스트림_사건_차례_글_다음_도구_둘(monkeypatch):
    up = _wire(monkeypatch, lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                                     content="".join(STREAM).encode()))
    r = _client().post("/pc-llm/v1/messages", headers=HDR, json=_req(stream=True))
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream"), r.text
    ev = _events(r.text)
    shape = [(t, d.get("index"), (d.get("content_block") or d.get("delta") or {}).get("type")) for t, d in ev]
    assert shape == [
        ("message_start", None, None),
        ("content_block_start", 0, "text"), ("content_block_delta", 0, "text_delta"), ("content_block_delta", 0, "text_delta"),
        ("content_block_stop", 0, None),
        ("content_block_start", 1, "tool_use"), ("content_block_delta", 1, "input_json_delta"),
        ("content_block_delta", 1, "input_json_delta"), ("content_block_stop", 1, None),
        ("content_block_start", 2, "tool_use"), ("content_block_delta", 2, "input_json_delta"),
        ("content_block_delta", 2, "input_json_delta"), ("content_block_stop", 2, None),
        ("message_delta", None, None), ("message_stop", None, None)], shape
    start = ev[0][1]["message"]
    assert start["model"] == "hwax-glm" and start["content"] == [] and start["usage"]["input_tokens"] > 0
    assert "".join(d["delta"]["text"] for t, d in ev if t == "content_block_delta" and d["delta"]["type"] == "text_delta") == "파일을 보겠다."
    for idx, name, want in ((1, "Read", {"path": "a.py"}), (2, "Grep", {"q": "x"})):
        blk = next(d["content_block"] for t, d in ev if t == "content_block_start" and d["index"] == idx)
        assert blk["name"] == name and TOOLU.match(blk["id"]) and blk["input"] == {}
        args = "".join(d["delta"]["partial_json"] for t, d in ev if t == "content_block_delta" and d["index"] == idx)
        assert json.loads(args) == want
    md = ev[-2][1]
    assert md["delta"] == {"stop_reason": "tool_use", "stop_sequence": None} and md["usage"] == {"output_tokens": 40, "input_tokens": 900}
    assert "속으로 생각" not in r.text
    sent = up.seen[0][2]
    assert sent["stream"] is True and sent["stream_options"] == {"include_usage": True}
    assert [k for k in usage_tokens._ACC if k[2] == "pc"] and ac.health()["errors"] == 0


def test_스트림은_조각이_올_때마다_곧바로_흘린다(monkeypatch):
    """상류의 둘째 조각은 첫 text_delta 가 내려간 뒤에야 나온다 — 답을 모았다가 보내면 이 시험은 기한에 걸린다."""
    async def run():
        released = asyncio.Event()

        async def body():
            yield _chunk({"content": "첫 조각"}).encode()
            await released.wait()
            yield _chunk({"content": " 둘째"}, finish="stop").encode()
            yield b"data: [DONE]\n\n"

        _wire(monkeypatch, lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body()))
        payload = json.dumps(_req(stream=True)).encode()
        got: list[bytes] = []
        first = {"n": 0}

        async def receive():
            first["n"] += 1
            if first["n"] == 1:
                return {"type": "http.request", "body": payload, "more_body": False}
            await asyncio.sleep(3600)

        async def send(msg):
            if msg["type"] == "http.response.start":
                got.append(b"status %d" % msg["status"])
            elif msg.get("body"):
                got.append(msg["body"])
                if b"text_delta" in msg["body"]:
                    released.set()

        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
                 "path": "/pc-llm/v1/messages", "raw_path": b"/pc-llm/v1/messages", "query_string": b"beta=true", "root_path": "",
                 "headers": [(b"content-type", b"application/json"), (b"x-hwax-user", USER.encode()),
                             (b"anthropic-version", b"2023-06-01"), (b"content-length", str(len(payload)).encode())],
                 "client": ("127.0.0.1", 5), "server": ("127.0.0.1", 9009)}
        await asyncio.wait_for(a.app(scope, receive, send), 10)
        return got

    got = asyncio.run(run())
    assert got[0] == b"status 200"
    text = b"".join(got[1:]).decode()
    assert [t for t, _d in _events(text)][-1] == "message_stop" and "첫 조각" in text and " 둘째" in text


def test_비스트리밍_상류는_다_받은_답으로_사건을_지어_내고_기다리는_동안_ping(monkeypatch):
    monkeypatch.setattr(ac, "GLM_NOSTREAM", True)
    monkeypatch.setattr(ac, "HEAD_WAIT_S", 0.02)
    monkeypatch.setattr(ac, "PING_S", 0.05)

    async def slow(r):
        await asyncio.sleep(0.4)
        return httpx.Response(200, json=_full("다 됐다.", [_tc("Write", '{"path": "b.txt", "content": "가"}')], finish="tool_calls"))

    up = _wire(monkeypatch, slow)
    r = _client().post("/pc-llm/v1/messages", headers=HDR, json=_req(stream=True))
    assert r.status_code == 200, r.text
    types = [t for t, _d in _events(r.text)]
    assert types[0] == "message_start" and types[1] == "ping" and "ping" not in types[types.index("content_block_start"):], types
    body = [t for t in types if t != "ping"]
    assert body == ["message_start", "content_block_start", "content_block_delta", "content_block_stop",
                    "content_block_start", "content_block_delta", "content_block_stop", "message_delta", "message_stop"], body
    ev = _events(r.text)
    tool = next(d for t, d in ev if t == "content_block_delta" and d["delta"]["type"] == "input_json_delta")
    assert json.loads(tool["delta"]["partial_json"]) == {"path": "b.txt", "content": "가"}
    assert ev[-2][1]["delta"]["stop_reason"] == "tool_use" and ev[-2][1]["usage"]["input_tokens"] == 120
    assert up.seen[0][2]["stream"] is False and "stream_options" not in up.seen[0][2]


# ── 오류 ────────────────────────────────────────────────────────────────────────────────────────────────────
OVERFLOW_OLD = ("This model's maximum context length is 200000 tokens. However, you requested 210000 tokens "
                "(177232 in the messages, 32768 in the completion). Please reduce the length of the messages or completion.")
OVERFLOW_NEW = ("'max_tokens' or 'max_completion_tokens' is too large: 32768. This model's maximum context length is 200000 tokens "
                "and your request has 180000 input tokens (32768 > 200000 - 180000).")


OVERFLOW_INPUT = ("This model's maximum context length is 200000 tokens. However, you requested 242768 tokens "
                  "(210000 in the messages, 32768 in the completion). Please reduce the length of the messages or completion.")
# Claude Code 2.0.74 가 max_tokens 를 줄여 저절로 다시 보내는 글의 꼴(바이너리에서 읽은 정규식)
_CC_MAXTOK = re.compile(r"input length and `max_tokens` exceed context limit: (\d+) \+ (\d+) > (\d+)")


@pytest.mark.parametrize("stream", [False, True])
def test_입력은_드는데_max_tokens_까지_넘으면_Claude_Code_가_줄여_다시_보내는_꼴(monkeypatch, stream):
    """모두 「prompt is too long」 으로 옮겨 Claude Code 의 max_tokens 줄이기가 막혔다 — 그 띠에서 사람이 /compact 로 맥락을 잃었다(12-04 반대 검토)."""
    _wire(monkeypatch, lambda r: httpx.Response(400, json={"object": "error", "message": OVERFLOW_OLD, "type": "BadRequestError",
                                                           "code": 400}))
    r = _client().post("/pc-llm/v1/messages", headers=HDR, json=_req(stream=stream))
    assert r.status_code == 400 and r.json()["type"] == "error", r.text
    err = r.json()["error"]
    assert err["type"] == "invalid_request_error" and _CC_MAXTOK.search(err["message"]).groups() == ("177232", "32768", "200000")
    assert ac.health()["errors"] == 1


def test_입력만으로_창을_넘으면_prompt_is_too_long(monkeypatch):
    _wire(monkeypatch, lambda r: httpx.Response(400, json={"message": OVERFLOW_INPUT}))
    r = _client().post("/pc-llm/v1/messages", headers=HDR, json=_req())
    err = r.json()["error"]
    assert r.status_code == 400 and err["message"].startswith("prompt is too long: 242768 tokens > 200000 maximum") and not _CC_MAXTOK.search(err["message"])


def test_창_넘침_문구의_수_읽기():
    assert _CC_MAXTOK.search(ac.prompt_too_long(OVERFLOW_NEW)).groups() == ("180000", "32768", "200000"), "vLLM 새 꼴도 줄이기 길로"
    assert ac.prompt_too_long("context length exceeded").startswith("prompt is too long (")
    f = ac.classify(400, json.dumps({"error": {"message": OVERFLOW_NEW, "type": "BadRequestError", "code": 400}}))
    assert (f.status, f.etype) == (400, "invalid_request_error") and _CC_MAXTOK.search(f.message)


def test_응답을_연_뒤의_실패는_SSE_error_사건(monkeypatch):
    monkeypatch.setattr(ac, "GLM_NOSTREAM", True)
    monkeypatch.setattr(ac, "HEAD_WAIT_S", 0.02)
    monkeypatch.setattr(ac, "PING_S", 0.05)

    async def late(r):
        await asyncio.sleep(0.2)
        return httpx.Response(400, json={"message": OVERFLOW_OLD})

    _wire(monkeypatch, late)
    r = _client().post("/pc-llm/v1/messages", headers=HDR, json=_req(stream=True))
    ev = _events(r.text)
    assert r.status_code == 200 and ev[0][0] == "message_start" and ev[-1][0] == "error", ev
    assert ev[-1][1]["error"]["type"] == "invalid_request_error" and _CC_MAXTOK.search(ev[-1][1]["error"]["message"])


def test_흘리던_상류가_끊기면_SSE_error_사건(monkeypatch):
    async def body():
        yield _chunk({"content": "반쯤"}).encode()
        raise httpx.ReadError("끊김")

    _wire(monkeypatch, lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body()))
    r = _client().post("/pc-llm/v1/messages", headers=HDR, json=_req(stream=True))
    ev = _events(r.text)
    assert ev[-1][0] == "error" and ev[-1][1]["error"]["type"] == "api_error" and "반쯤" in r.text
    assert not [k for k in usage_tokens._ACC if k[2] == "pc"], "실패한 호출은 세지 않는다"


@pytest.mark.parametrize("respond,status,etype", [
    (lambda r: httpx.Response(503, text="Service Unavailable"), 500, "api_error"),
    (lambda r: httpx.Response(500, json={"message": "boom"}), 500, "api_error"),
    (lambda r: (_ for _ in ()).throw(httpx.ConnectError("refused", request=r)), 500, "api_error"),
    (lambda r: httpx.Response(404, json={"message": "The model `x` does not exist."}), 400, "invalid_request_error"),
    (lambda r: httpx.Response(429, headers={"retry-after": "7"}, json={"message": "busy"}), 429, "rate_limit_error"),
])
@pytest.mark.parametrize("stream", [False, True])
def test_상류_오류의_꼴(monkeypatch, respond, status, etype, stream):
    _wire(monkeypatch, respond)
    r = _client().post("/pc-llm/v1/messages", headers=HDR, json=_req(stream=stream))
    assert r.status_code == status and r.json() == {"type": "error", "error": {"type": etype, "message": r.json()["error"]["message"]}}
    if status == 429:
        assert r.headers["retry-after"] == "7"
    assert "127.0.0.1" not in r.text and "http://" not in r.text, "상류 주소를 내보내지 않는다"


# ── 한도 · 머리 ─────────────────────────────────────────────────────────────────────────────────────────────
def test_사람당_한도와_박스_한도는_기다린_뒤_429(monkeypatch):
    monkeypatch.setattr(ac, "SLOT_WAIT_S", 0.1)
    monkeypatch.setattr(ac, "PER_USER", 1)
    up = _wire(monkeypatch, lambda r: httpx.Response(200, json=_full("ok")))
    ac.LIMITER.total, ac.LIMITER.by_user = 1, {USER: 1}          # 이 사람이 한 건을 쥐고 있다
    try:
        r = _client().post("/pc-llm/v1/messages", headers=HDR, json=_req())
        assert r.status_code == 429 and r.headers["retry-after"] == str(ac.RETRY_AFTER_S)
        assert r.json()["error"]["type"] == "rate_limit_error" and not up.seen
        other = _client().post("/pc-llm/v1/messages", headers={**HDR, "X-HWAX-User": "lee@corp.test"}, json=_req())
        assert other.status_code == 200, "다른 사람은 막지 않는다"
        monkeypatch.setattr(ac, "MAX_INFLIGHT", 1)
        r = _client().post("/pc-llm/v1/messages", headers={**HDR, "X-HWAX-User": "lee@corp.test"}, json=_req(stream=True))
        assert r.status_code == 429, "박스 동시 상한"
        assert ac.health()["rate_limited"] == 2 and ac.health()["inflight"] == 1
    finally:
        ac.LIMITER.total, ac.LIMITER.by_user = 0, {}


def test_한도_자리가_나면_기다리던_호출이_들어간다(monkeypatch):
    monkeypatch.setattr(ac, "PER_USER", 1)

    async def run():
        lim = ac.Limiter()
        assert await lim.acquire("a@x.test", 1)
        waiter = asyncio.ensure_future(lim.acquire("a@x.test", 5))
        await asyncio.sleep(0.05)
        assert not waiter.done()
        lim.release("a@x.test")
        assert await asyncio.wait_for(waiter, 1) is True and lim.by_user == {"a@x.test": 1}
        lim.release("a@x.test")
        assert await lim.acquire("b@x.test", 1)
        cancelled = asyncio.ensure_future(lim.acquire("b@x.test", 5))
        await asyncio.sleep(0.01)
        assert len(lim._waiters) == 1
        cancelled.cancel()
        await asyncio.gather(cancelled, return_exceptions=True)
        assert lim.total == 1 and lim._waiters == [], "취소된 기다림은 자리를 잡지 않고 줄에서 빠진다"

    asyncio.run(run())


@pytest.mark.parametrize("path", ["/pc-llm/v1/messages", "/pc-llm/v1/messages/count_tokens"])
@pytest.mark.parametrize("hdr", [{}, {"X-HWAX-User": ""}, {"X-HWAX-User": "not-an-email"}])
def test_X_HWAX_User_가_없으면_403(monkeypatch, path, hdr):
    up = _wire(monkeypatch, lambda r: httpx.Response(200, json=_full("ok")))
    r = _client().post(path, headers={"anthropic-version": "2023-06-01", **hdr}, json=_req())
    assert r.status_code == 403 and r.json()["error"]["type"] == "permission_error" and not up.seen
    assert ac.health()["calls"] == 0


def test_본문이_틀리면_400(monkeypatch):
    _wire(monkeypatch, lambda r: httpx.Response(200, json=_full("ok")))
    r = _client().post("/pc-llm/v1/messages", headers={**HDR, "content-type": "application/json"}, content=b"{not json")
    assert r.status_code == 400 and r.json()["error"]["type"] == "invalid_request_error"
    r = _client().post("/pc-llm/v1/messages", headers=HDR, json={"model": "hwax-glm", "messages": []})
    assert r.status_code == 400 and "messages" in r.json()["error"]["message"]


# ── 관문 · 모델 ─────────────────────────────────────────────────────────────────────────────────────────────
def test_관문_shadow_에서_GLM_호출을_pc_역할로_센다(monkeypatch):
    llm_gate.configure({"LLM_GATE": "shadow", "LLM_GATE_LIMITS": "pc=1"})
    assert llm_gate.GATE.s.limits == {"pc": 1}, "역할 pc 는 상한 손잡이에서도 받는다"
    _wire(monkeypatch, lambda r: httpx.Response(200, json=_full("ok")))
    assert _client().post("/pc-llm/v1/messages", headers=HDR, json=_req()).status_code == 200
    r = _client().post("/pc-llm/v1/messages", headers=HDR, json=_req(stream=True))
    assert r.status_code == 200 and _events(r.text)[-1][0] == "message_stop"
    h = llm_gate.health()
    assert h["kinds"]["pc"]["calls"] == 2 and h["inflight_total"] == 0 and "other" not in h["kinds"]
    assert h["priority"].index("other") + 1 == h["priority"].index("pc") == h["priority"].index("routine") - 1


def test_hwax_qwen_은_챗_전용_LLM_으로_가고_관문에_서지_않는다(monkeypatch):
    llm_gate.configure({"LLM_GATE": "shadow"})
    monkeypatch.setattr(a.app.state, "chat_llm_cfg", {"url": "http://chat.test/v1", "model": "qwen-chat", "key": "ck"}, raising=False)
    monkeypatch.setattr(a.app.state, "chat_llm_info", {"enabled": True, "thinking": True, "effort": "xhigh", "streaming": True},
                        raising=False)
    up = _wire(monkeypatch, lambda r: httpx.Response(200, json=_full("큐원")))
    r = _client().post("/pc-llm/v1/messages", headers=HDR, json=_req(model="hwax-qwen", metadata={"user_id": "session_1"}))
    assert r.status_code == 200 and r.json()["model"] == "hwax-qwen"
    url, headers, sent = up.seen[0]
    assert url == "http://chat.test/v1/chat/completions" and sent["model"] == "qwen-chat" and headers["authorization"] == "Bearer ck"
    assert sent["chat_template_kwargs"] == {"reasoning_effort": "xhigh", "enable_thinking": True}
    assert re.fullmatch(r"[0-9a-f]{16}", headers["x-session-affinity"])
    assert "pc" not in llm_gate.health()["kinds"], "챗 전용 서버는 공용 GLM 관문 밖이다"
    # 챗 전용 LLM 이 꺼진 박스 — hwax-qwen 도 GLM
    monkeypatch.setattr(a.app.state, "chat_llm_info", {"enabled": False}, raising=False)
    assert _client().post("/pc-llm/v1/messages", headers=HDR, json=_req(model="hwax-qwen")).status_code == 200
    assert up.seen[1][0] == GLM_URL and llm_gate.health()["kinds"]["pc"]["calls"] == 1
    assert ac.health()["by_model"] == {"hwax-qwen": 2}


# ── count_tokens · /health ──────────────────────────────────────────────────────────────────────────────────
def test_count_tokens_는_상류에_묻지_않는다(monkeypatch):
    up = _wire(monkeypatch, lambda r: httpx.Response(500))
    c = _client()
    en = c.post("/pc-llm/v1/messages/count_tokens?beta=true", headers=HDR,
                json=_req(messages=[{"role": "user", "content": "x" * 3600}])).json()
    ko = c.post("/pc-llm/v1/messages/count_tokens", headers=HDR, json=_req(messages=[{"role": "user", "content": "가" * 1050}])).json()
    img = c.post("/pc-llm/v1/messages/count_tokens", headers=HDR, json=_req(messages=[{"role": "user", "content": [
        {"type": "text", "text": "x" * 3600},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "A" * 400000}}]}])).json()
    assert set(en) == {"input_tokens"} and 1000 <= en["input_tokens"] <= 1010 and 1000 <= ko["input_tokens"] <= 1010
    assert img["input_tokens"] == en["input_tokens"] + ac.IMAGE_TOKENS, "그림 바이트는 세지 않고 한 장 몫으로"
    assert not up.seen and ac.health()["calls"] == 0


def test_health_에_pc_llm_칸(monkeypatch):
    from fakes.llm import FakeLLM  # noqa: PLC0415

    monkeypatch.setattr(a, "_ctx_cache", {"n": 1_048_576, "src": "server"})
    monkeypatch.setattr(a.app.state, "delib_llm", FakeLLM(["oracle"]), raising=False)
    monkeypatch.setattr(a.app.state, "review_gate", None, raising=False)
    monkeypatch.setattr(a, "_delib_load", lambda: (0, 0))
    monkeypatch.setattr(a, "_delib_human", lambda: 0)
    h = _client().get("/health").json()["pc_llm"]
    assert h == {"inflight": 0, "calls": 0, "errors": 0, "rate_limited": 0, "by_model": {}}


# ── 서버별 현황(llm_stats — /health.llm_servers → 관리 › LLM · GPU 현황) ────────────────────────────────────────
def test_서버별_현황에_든다_성공_흘림_오류_모두(monkeypatch):
    """PC 에이전트 GLM 길은 LangChain 밖에서 httpx 로 직접 부른다 — 콜백 기록기가 못 보던 호출을 직접 부르는 길(begin · first · end)로 같은 칸에
    든다. 성공(비스트리밍) · 성공(흘림 — 첫 조각) · 상류 503 이 셈과 오류 종류에 서고, 지금 도는 수는 0 으로 돌아온다."""
    import call_trace
    import llm_stats
    llm_stats._reset_for_tests()
    srv = call_trace.server_label(a.VLLM_BASE_URL)
    _wire(monkeypatch, lambda r: httpx.Response(200, json=_full("좋다.")))
    assert _client().post("/pc-llm/v1/messages", headers=HDR, json=_req()).status_code == 200
    _wire(monkeypatch, lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"}, content="".join(STREAM).encode()))
    assert _client().post("/pc-llm/v1/messages", headers=HDR, json=_req(stream=True)).status_code == 200
    _wire(monkeypatch, lambda r: httpx.Response(503, text="Service Unavailable"))
    assert _client().post("/pc-llm/v1/messages", headers=HDR, json=_req()).status_code == 500
    row = llm_stats.health()["servers"][srv]
    assert row["calls"] == 3 and row["ok"] == 2 and row["errors"] == 1, row
    assert row["error_kinds"] == {"http_5xx": 1} and row["last_error"]["status"] == 503, row
    assert row["first_ms"]["n"] == 1 and row["total_ms"]["n"] == 2, "흘린 호출만 첫 조각을 잰다 · 성공 둘의 끝까지"
    assert row["inflight"] == 0, "지금 도는 수가 새지 않는다"


# ── 12-04 반대 검토 ──────────────────────────────────────────────────────────────────────────────────────────────
def test_한도_자리를_잡기_전에_옮기기를_끝내_예외가_나도_자리가_새지_않는다(monkeypatch):
    """자리를 잡은 뒤 대화 머리(.encode())가 외톨이 서로게이트로 터져 자리가 영구히 샜다 — 두 번이면 그 사람은 재기동 전까지 늘 429(12-04 반대 검토)."""
    up = _wire(monkeypatch, lambda r: httpx.Response(200, json=_full("답")))
    raw = json.dumps(_req(metadata={"user_id": "PLACEHOLDER"})).replace("PLACEHOLDER", "\\ud800").encode()
    for _ in range(3):
        r = _client().post("/pc-llm/v1/messages", headers={**HDR, "content-type": "application/json"}, content=raw)
        assert r.status_code == 200, r.text
    monkeypatch.setattr(ac, "estimate_tokens", lambda req: 1 / 0)
    r = _client().post("/pc-llm/v1/messages", headers=HDR, json=_req())
    assert r.status_code == 400 and "ZeroDivisionError" in r.json()["error"]["message"]
    assert len(up.seen) == 3                                         # 자리 누수는 _clean 픽스처가 본다


def test_내용의_외톨이_서로게이트는_고쳐_보내고_엉뚱한_500_으로_끝나지_않는다(monkeypatch):
    up = _wire(monkeypatch, lambda r: httpx.Response(200, json=_full("답")))
    raw = json.dumps(_req(messages=[{"role": "user", "content": "잘린 이모지 PLACEHOLDER 끝"}])).replace("PLACEHOLDER", "\\ud83d").encode()
    r = _client().post("/pc-llm/v1/messages", headers={**HDR, "content-type": "application/json"}, content=raw)
    assert r.status_code == 200, r.text
    sent = up.seen[0][2]["messages"][-1]["content"]
    assert "잘린 이모지 � 끝" == sent


def test_주소로_준_그림은_상류로_넘기지_않는다(monkeypatch):
    """상류(vLLM)가 그 주소를 GET 해 사내 주소를 부르게 되는 길이다(12-04 반대 검토) — 안내 글로 바꾼다."""
    up = _wire(monkeypatch, lambda r: httpx.Response(200, json=_full("답")))
    monkeypatch.setattr(ac, "_sees_images", lambda u: True)
    img = {"type": "image", "source": {"type": "url", "url": "http://169.254.169.254/latest/meta-data/"}}
    r = _client().post("/pc-llm/v1/messages", headers=HDR, json=_req(messages=[{"role": "user", "content": [img, {"type": "text", "text": "봐"}]}]))
    assert r.status_code == 200
    body = json.dumps(up.seen[0][2], ensure_ascii=False)
    assert "169.254.169.254" not in body and "주소로 준 그림을 받지 않는다" in body


@pytest.mark.parametrize("sees", [True, False])
def test_그림을_못_받는_상류에는_그림을_빼고_한_줄로_알린다(monkeypatch, sees):
    """텍스트 전용 GLM 에 image_url 을 보내면 400 이고 그 세션의 뒤 요청이 모두 실패했다 — 웹 챗 · 심의와 같은 탐침을 본다(12-04 반대 검토)."""
    up = _wire(monkeypatch, lambda r: httpx.Response(200, json=_full("답")))
    monkeypatch.setattr(ac, "_sees_images", lambda u: sees)
    img = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}}
    r = _client().post("/pc-llm/v1/messages", headers=HDR, json=_req(messages=[{"role": "user", "content": [img, {"type": "text", "text": "봐"}]}]))
    assert r.status_code == 200
    last = up.seen[0][2]["messages"][-1]["content"]
    if sees:
        assert isinstance(last, list) and any(p.get("type") == "image_url" for p in last)
    else:
        assert isinstance(last, str) and "[그림 1장 — 이 모델은 그림을 읽지 못해 뺐다]" in last and "봐" in last


def test_비스트리밍은_사람이_끊으면_상류_호출을_거두고_자리를_돌려준다(monkeypatch):
    """다 받을 때까지(최대 LLM_TIMEOUT_S) 자리를 쥐고 GLM 이 버려질 답을 만들었다 — 붐빌 때 그 사람이 429(12-04 반대 검토)."""
    import time as _t

    async def slow(r):
        await asyncio.sleep(10)
        return httpx.Response(200, json=_full("늦은 답"))
    _wire(monkeypatch, slow)

    class _Gone:
        headers = {ac.USER_HEADER: USER}
        app = a.app

        def __init__(self):
            self.t0 = _t.monotonic()

        async def body(self):
            return json.dumps(_req()).encode()

        async def is_disconnected(self):
            return _t.monotonic() - self.t0 > 0.3

    t = _t.monotonic()
    r = asyncio.run(ac.messages(_Gone(), glm=(a.VLLM_BASE_URL, a.VLLM_MODEL, a.VLLM_API_KEY)))
    assert r.status_code == 499 and _t.monotonic() - t < 5, "끊긴 뒤 곧 거둔다"
    assert ac.LIMITER.total == 0
