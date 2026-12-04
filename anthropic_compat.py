# PC 에이전트 GLM 길 — Anthropic Messages 요청을 OpenAI chat completions 로 옮겨 사내 GLM(VLLM_*) · 챗 전용 LLM(CHAT_LLM_*)을 부르고 답을 Anthropic 꼴(JSON · SSE)로 되돌리는 번역기와 창구(HWAXPortal docs/local-workspace §3.3)
"""PC 의 Claude Code 가 `ANTHROPIC_BASE_URL` 을 포털로 두면, 포털이 그 사람의 PAT · feat:pc-llm 을 확인하고 본문을 그대로 이 서버의
`POST /pc-llm/v1/messages`(· `/count_tokens`)로 넘긴다(머리 `X-HWAX-User: <검증된 이메일>`). 여기서 Anthropic ⇄ OpenAI 를 늘 번역한다 —
상류 vLLM 이 Anthropic 꼴을 직접 받는 판이어도 기대지 않는다(LW-7 — OpenAI 꼴은 llm-router 까지 모든 상류가 받는 공통 꼴이다).

**모델.** 요청 `model` 이 `hwax-qwen` 이면 챗 전용 LLM(CHAT_LLM_* — 켜져 있을 때), 그 밖은 전부 GLM(VLLM_*). 답의 `model` 칸은 요청 이름 그대로다.
상류에 보내는 주소 · 모델 · 키 · 시간 한도 · `chat_template_kwargs` 는 app._mk_llm 이 같은 상류에 짓는 클라이언트와 같은 손잡이 · 같은 기본값을 쓴다
(GLM — LLM_TIMEOUT_S · LLM_CONNECT_TIMEOUT_S · LLM_REASONING_EFFORT · LLM_TEMPERATURE · LLM_DISABLE_STREAMING, 챗 — app.state.chat_llm_cfg · _info).

**번역 — 요청.** system(글 · 블록) → system 메시지. 블록 — text · image(base64 → data URL `image_url`) · tool_use(assistant `tool_calls`) ·
tool_result(`role: tool`, 같은 user 메시지의 글보다 앞에 · 내용은 글이거나 블록 목록) · thinking(버린다). cache_control 은 새 dict 를 지으니 저절로 빠진다.
tools · tool_choice 는 OpenAI 꼴로. max_tokens 는 PC_LLM_MAX_TOKENS 로 깎는다. temperature · top_p · stop_sequences 는 옮기고 metadata · thinking 은 버린다.

**번역 — 답.** content → text 블록, tool_calls → tool_use 블록(id 는 `toolu_<hex>` 로 새로 짓는다), finish_reason → stop_reason, usage →
input_tokens · output_tokens. reasoning_content(생각 글)는 v1 에서 보내지 않는다(LW-10 — GLM 의 생각 글에는 Claude Code 가 되싣는 서명이 없다).

**스트림.** 상류 조각이 올 때마다 Anthropic SSE 사건으로 바꿔 곧바로 흘린다(답 전체를 모으지 않는다). 상류가 비스트리밍(LLM_DISABLE_STREAMING —
cae00 GLM 우회 · 챗은 그 서버의 streaming 칸)이면 다 받은 답으로 같은 사건들을 지어 낸다. 기다리는 동안 15초마다 `event: ping`.

**머리 창(HEAD_WAIT_S).** 상류의 상태(머리)를 10초까지 기다린 뒤 응답을 연다 — 창 넘침 400 은 상류가 곧바로 돌려주므로 대개 HTTP 400(Anthropic 오류
꼴)으로 나간다. 그 안에 머리가 오지 않으면(비스트리밍 상류의 긴 생성 · 공용 관문 기다림) message_start 와 ping 으로 응답을 먼저 열고, 그 뒤의 실패는
SSE `error` 사건이다.

**한도.** 박스 동시 PC_LLM_MAX_INFLIGHT(기본 4) · 사람당 PC_LLM_PER_USER(기본 2). 자리가 없으면 30초 기다리고 429 `rate_limit_error` +
`retry-after`. GLM 으로 가는 호출은 공용 관문(llm_gate — LLM_GATE)에 역할 `pc` 로 선다(챗 전용 서버는 다른 자원이라 서지 않는다 — llm_gate 의 대상과 같다).
사람별 LLM 토큰(usage_tokens)은 종류 `pc` · 그 사람의 이메일로 센다(상류가 사용량을 주지 않으면 '모름' — 지어내지 않는다).

**손잡이.** 기동 때 한 번 읽는다(바꾸면 재기동). 잘못 적은 값 · 1 미만은 경고하고 기본값이다(기동을 죽이지 않는다).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field

import anyio
import httpx
from fastapi.responses import JSONResponse, StreamingResponse

import call_trace
import llm_gate
import llm_stats
import usage_tokens
import vision as _vision

USER_HEADER = "x-hwax-user"
QWEN_MODEL = "hwax-qwen"          # 이 이름만 챗 전용 LLM 으로 — 그 밖은 GLM(PLAN §3.3)
SLOT_WAIT_S = 30.0                # 한도 자리를 기다리는 상한 — 넘으면 429
RETRY_AFTER_S = 10                # 429 의 retry-after(초)
PING_S = 15.0                     # 스트림이 조용한 동안 ping 간격
HEAD_WAIT_S = 10.0                # 응답을 열기 전에 상류 머리(상태)를 기다리는 창 — PING_S 보다 짧다
IMAGE_TOKENS = 1600               # count_tokens · 시작 어림에서 그림 한 장(크기를 모른다 — Anthropic 의 약 1.15 메가픽셀 한 장)
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
OFFLOOP_BYTES = 1_000_000         # 본문이 이보다 크면 풀기 · 번역 · 어림을 일꾼 스레드에서 — 70 MB 본문(그림 15장) 하나에 이벤트 루프가 0.5초 섰다(12-04 반대 검토)
_SURROGATE = re.compile("[\ud800-\udfff]")
_URL_IMAGE_NOTE = "(그림 주소 — 이 길은 주소로 준 그림을 받지 않는다(상류가 사내 주소를 부르게 되는 길이다). 그림은 base64 로 싣는다)"
_AFFINITY_HEADER = "X-Session-Affinity"   # 챗 전용 LLM 의 부하분산기가 같은 대화를 같은 복제본에 보내는 머리(app._affinity_hook 와 같다 — W-1)


def _say(msg: str) -> None:
    print(f"[pc-llm] {msg}", flush=True)


def _knob_int(name: str, default: int) -> int:
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        v = int(raw)
    except ValueError:
        _say(f"⚠ {name}={raw[:40]!r} 정수가 아니다 — 기본 {default} 로 읽는다")
        return default
    if v < 1:
        _say(f"⚠ {name}={v} — 1 이상만 받는다, 기본 {default} 로 읽는다")
        return default
    return v


def _knob_float(name: str, default: float) -> float:
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        _say(f"⚠ {name}={raw[:40]!r} 수가 아니다 — 기본 {default:g} 로 읽는다")
        return default


MAX_INFLIGHT = _knob_int("PC_LLM_MAX_INFLIGHT", 4)
PER_USER = _knob_int("PC_LLM_PER_USER", 2)
MAX_TOKENS = _knob_int("PC_LLM_MAX_TOKENS", 32768)
# GLM(VLLM_*) 길의 값 — app.lifespan 이 같은 이름 · 같은 기본값으로 읽어 _mk_llm 에 준다. 0 이하는 무제한(그쪽과 같다).
TIMEOUT_S = _knob_float("LLM_TIMEOUT_S", 900.0)
CONNECT_TIMEOUT_S = _knob_float("LLM_CONNECT_TIMEOUT_S", 10.0)
TEMPERATURE = _knob_float("LLM_TEMPERATURE", 0.0)
GLM_EFFORT = os.environ.get("LLM_REASONING_EFFORT", "")
GLM_NOSTREAM = os.environ.get("LLM_DISABLE_STREAMING", "0") == "1"


# ── 상류 ────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Upstream:
    name: str                       # glm · chat — 로그용
    url: str                        # …/v1
    model: str
    key: str
    nostream: bool                  # 상류가 흘려 주지 않는다 — 다 받은 답으로 사건을 지어 낸다
    template: dict = field(default_factory=dict)   # chat_template_kwargs(비면 싣지 않는다)
    gated: bool = False             # 공용 GLM 관문(llm_gate)에 선다 — VLLM_* 만
    affinity: bool = False          # 대화 머리를 싣는다 — 챗 전용 LLM 만(app._mk_llm affinity=True 와 같다)


def resolve(state, requested: str, glm: tuple[str, str, str]) -> Upstream:
    """요청 모델 이름 → 상류. glm 은 app 의 (VLLM_BASE_URL, VLLM_MODEL, VLLM_API_KEY) — 기본값을 이 모듈에 다시 적지 않는다."""
    if requested == QWEN_MODEL:
        cfg = getattr(state, "chat_llm_cfg", None)
        info = getattr(state, "chat_llm_info", None) or {}
        if isinstance(cfg, dict) and info.get("enabled") and cfg.get("url") and cfg.get("model"):
            thinking = bool(info.get("thinking"))
            effort = str(info.get("effort") or "") if thinking else ""
            # app._build_chat_llm 과 같은 꼴 — 생각을 켰을 때만 강도를 싣고 enable_thinking 은 늘 싣는다
            tmpl = {**({"reasoning_effort": effort} if effort else {}), "enable_thinking": thinking}
            return Upstream("chat", str(cfg["url"]), str(cfg["model"]), str(cfg.get("key") or "EMPTY"),
                            nostream=not info.get("streaming", True), template=tmpl, affinity=True)
    url, model, key = glm
    return Upstream("glm", url, model, key or "EMPTY", nostream=GLM_NOSTREAM,
                    template={"reasoning_effort": GLM_EFFORT} if GLM_EFFORT else {}, gated=True)


def _new_client() -> httpx.AsyncClient:
    """상류 클라이언트 — 호출마다 하나(동시 몇 건이라 연결 재사용을 아끼지 않는다). read 는 LLM_TIMEOUT_S, connect 는 따로(app._mk_llm 과 같다)."""
    return httpx.AsyncClient(timeout=httpx.Timeout(TIMEOUT_S if TIMEOUT_S > 0 else None,
                                                   connect=CONNECT_TIMEOUT_S if CONNECT_TIMEOUT_S > 0 else None))


# ── 번역 — 요청 ──────────────────────────────────────────────────────────────────────────────────────────────
class BadRequest(ValueError):
    """요청 꼴이 틀렸다 — 400 invalid_request_error."""


def tool_id() -> str:
    return "toolu_" + secrets.token_hex(12)


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _system_text(system) -> str:
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        return "\n\n".join(b["text"] for b in system
                           if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"])
    return ""


def _image_part(block: dict) -> dict | None:
    src = block.get("source") if isinstance(block.get("source"), dict) else {}
    if src.get("type") == "base64" and src.get("data"):
        return {"type": "image_url", "image_url": {"url": f"data:{src.get('media_type') or 'image/png'};base64,{src['data']}"}}
    if src.get("type") == "url" and src.get("url"):
        # 주소 그림은 넘기지 않는다 — 상류(vLLM)가 그 주소를 GET 해 사내 주소를 부르게 되는 길이다(12-04 반대 검토). Claude Code 는 보내지 않는다
        return {"type": "text", "text": _URL_IMAGE_NOTE}
    return None


_DOC_NOTE = "(첨부 문서 블록 — 이 길(사내 LLM)은 문서 블록을 읽지 못한다. 글로 바꿔 다시 보내야 한다)"


def _tool_result(block: dict) -> tuple[dict, list]:
    """tool_result → (tool 메시지, 그 결과에 든 그림 조각). 내용은 글이거나 블록 목록이다. tool 메시지는 그림을 싣지 못해 뒤 user 메시지로 옮긴다."""
    content = block.get("content")
    texts: list[str] = []
    images: list = []
    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and isinstance(b.get("text"), str):
                texts.append(b["text"])
            elif b.get("type") == "image":
                part = _image_part(b)
                if part:
                    images.append(part)
            elif b.get("type") == "document":
                texts.append(_DOC_NOTE)
    text = "\n".join(texts)
    if block.get("is_error"):
        text = "[error] " + text
    return {"role": "tool", "tool_call_id": str(block.get("tool_use_id") or ""), "content": text}, images


def _user_msgs(content, i: int) -> list[dict]:
    if isinstance(content, str):
        return [{"role": "user", "content": content}]
    if not isinstance(content, list):
        raise BadRequest(f"messages.{i}.content: 글이거나 블록 목록이어야 한다")
    tools: list[dict] = []
    tool_images: list = []
    parts: list[dict] = []
    for b in content:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "tool_result":
            msg, imgs = _tool_result(b)
            tools.append(msg)
            tool_images.extend(imgs)
        elif t == "text":
            if isinstance(b.get("text"), str) and b["text"]:
                parts.append({"type": "text", "text": b["text"]})
        elif t == "image":
            part = _image_part(b)
            if part:
                parts.append(part)
        elif t == "document":
            parts.append({"type": "text", "text": _DOC_NOTE})
        # thinking · redacted_thinking · 그 밖의 블록은 버린다
    if tool_images:
        parts = [{"type": "text", "text": "(앞 도구 결과의 그림)"}, *tool_images, *parts]
    out = list(tools)                 # 도구 결과가 먼저 — 같은 메시지의 글보다 앞(OpenAI 는 assistant tool_calls 바로 뒤에 tool 을 기다린다)
    if parts:
        if all(p["type"] == "text" for p in parts):
            out.append({"role": "user", "content": "\n\n".join(p["text"] for p in parts)})
        else:
            out.append({"role": "user", "content": parts})
    return out


def _assistant_msg(content, i: int) -> dict | None:
    if isinstance(content, str):
        return {"role": "assistant", "content": content}
    if not isinstance(content, list):
        raise BadRequest(f"messages.{i}.content: 글이거나 블록 목록이어야 한다")
    texts: list[str] = []
    calls: list[dict] = []
    for b in content:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text" and isinstance(b.get("text"), str) and b["text"]:
            texts.append(b["text"])
        elif t == "tool_use":
            inp = b.get("input") if isinstance(b.get("input"), dict) else {}
            calls.append({"id": str(b.get("id") or tool_id()), "type": "function",
                          "function": {"name": str(b.get("name") or ""), "arguments": json.dumps(inp, ensure_ascii=False)}})
        # thinking · redacted_thinking(서명 붙은 생각 글)과 서버 도구 블록은 버린다(LW-10)
    if not texts and not calls:
        return None                   # 생각 글뿐이던 차례 — 빈 assistant 를 싣지 않는다
    msg: dict = {"role": "assistant", "content": "\n\n".join(texts)}
    if calls:
        msg["tool_calls"] = calls
    return msg


def _tools(tools) -> list[dict]:
    """사용자 도구만 — input_schema 가 없는 서버 도구(web_search_* 등)는 상류가 실행할 수 없어 뺀다."""
    out = []
    for t in tools if isinstance(tools, list) else []:
        if isinstance(t, dict) and t.get("name") and isinstance(t.get("input_schema"), dict):
            out.append({"type": "function", "function": {"name": str(t["name"]), "description": str(t.get("description") or ""),
                                                          "parameters": t["input_schema"]}})
    return out


def _tool_choice(tc) -> tuple[object, bool]:
    """(OpenAI tool_choice 또는 None, 병렬 끔). auto → auto · any → required · tool → 그 함수 · none → none."""
    if not isinstance(tc, dict):
        return None, False
    kind = tc.get("type")
    choice = {"auto": "auto", "any": "required", "none": "none"}.get(kind)
    if kind == "tool" and tc.get("name"):
        choice = {"type": "function", "function": {"name": str(tc["name"])}}
    return choice, bool(tc.get("disable_parallel_tool_use"))


def to_openai(req: dict, *, model: str, max_tokens_cap: int, temperature_default: float | None = None) -> dict:
    """Anthropic Messages 요청 → OpenAI chat completions 본문(stream · chat_template_kwargs 는 부르는 쪽이 싣는다)."""
    if not isinstance(req, dict):
        raise BadRequest("본문은 JSON 객체여야 한다")
    msgs: list[dict] = []
    sys_text = _system_text(req.get("system"))
    if sys_text:
        msgs.append({"role": "system", "content": sys_text})
    raw = req.get("messages")
    if not isinstance(raw, list) or not raw:
        raise BadRequest("messages: 비어 있지 않은 목록이어야 한다")
    for i, m in enumerate(raw):
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant"):
            raise BadRequest(f"messages.{i}.role: user · assistant 가운데 하나여야 한다")
        if m["role"] == "user":
            msgs.extend(_user_msgs(m.get("content"), i))
        else:
            a = _assistant_msg(m.get("content"), i)
            if a is not None:
                msgs.append(a)
    mt = req.get("max_tokens")
    body: dict = {"model": model, "messages": msgs,
                  "max_tokens": min(mt, max_tokens_cap) if isinstance(mt, int) and not isinstance(mt, bool) and mt > 0 else max_tokens_cap}
    if _num(req.get("temperature")):
        body["temperature"] = float(req["temperature"])
    elif temperature_default is not None:
        body["temperature"] = temperature_default
    if _num(req.get("top_p")):
        body["top_p"] = float(req["top_p"])
    stop = [s for s in req.get("stop_sequences") or [] if isinstance(s, str) and s] if isinstance(req.get("stop_sequences"), list) else []
    if stop:
        body["stop"] = stop
    tools = _tools(req.get("tools"))
    if tools:
        body["tools"] = tools
        choice, no_parallel = _tool_choice(req.get("tool_choice"))
        if choice is not None:
            body["tool_choice"] = choice
        if no_parallel:
            body["parallel_tool_calls"] = False
    return body


# ── 어림 ────────────────────────────────────────────────────────────────────────────────────────────────────
# 토큰 환산 — app._est_tokens_all 과 같은 셈(한글 · 한자 · 가나는 토큰당 1.05자, 그 밖은 3.6자)
_CJK_RANGES = ((0xAC00, 0xD7AF), (0x4E00, 0x9FFF), (0x3040, 0x30FF), (0x3130, 0x318F))
_CJK_RUN = re.compile("[" + "".join(f"{chr(lo)}-{chr(hi)}" for lo, hi in _CJK_RANGES) + "]+")


def est_text_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = len(text) - len(_CJK_RUN.sub("", text))
    return max(1, int(cjk / 1.05 + (len(text) - cjk) / 3.6))


def estimate_tokens(req: dict) -> int:
    """상류에 묻지 않는 입력 토큰 어림 — system · 메시지 · 도구 정의의 글자 수와 그림 수(그림 바이트는 세지 않는다)."""
    texts: list[str] = []
    images = 0

    def blocks(content) -> None:
        nonlocal images
        if isinstance(content, str):
            texts.append(content)
            return
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t in ("text", "thinking") and isinstance(b.get("text") or b.get("thinking"), str):
                texts.append(b.get("text") or b.get("thinking"))
            elif t == "image":
                images += 1
            elif t == "tool_use":
                texts.append(str(b.get("name") or ""))
                texts.append(json.dumps(b.get("input") or {}, ensure_ascii=False))
            elif t == "tool_result":
                blocks(b.get("content"))

    req = req if isinstance(req, dict) else {}
    texts.append(_system_text(req.get("system")))
    msgs = req.get("messages") if isinstance(req.get("messages"), list) else []
    for m in msgs:
        if isinstance(m, dict):
            blocks(m.get("content"))
    for t in req.get("tools") if isinstance(req.get("tools"), list) else []:
        if isinstance(t, dict):
            texts.append(json.dumps({k: t.get(k) for k in ("name", "description", "input_schema")}, ensure_ascii=False))
    return max(1, est_text_tokens("\n".join(texts)) + images * IMAGE_TOKENS + 4 * len(msgs))


# ── 번역 — 답 ───────────────────────────────────────────────────────────────────────────────────────────────
def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


PING = _sse("ping", {"type": "ping"})


def _stop_reason(finish, has_tool: bool, matched, stop_sequences) -> tuple[str, str | None]:
    """OpenAI finish_reason → (Anthropic stop_reason, stop_sequence). 도구 블록이 나갔으면 tool_use 다 — 상류가 finish_reason 을 stop 으로 줘도
    (GLM 의 tool_calls 꼴 결함) Claude Code 가 도구를 돌린다. vLLM 은 맞은 정지 글을 choices[].stop_reason 에 준다."""
    if finish == "length":
        return "max_tokens", None
    if has_tool:
        return "tool_use", None
    if isinstance(matched, str) and matched in (stop_sequences or ()):
        return "stop_sequence", matched
    return "end_turn", None


def _usage_in(u) -> dict:
    """OpenAI usage → usage_tokens.record 꼴 {prompt, completion, cache_read}(없는 칸은 싣지 않는다)."""
    if not isinstance(u, dict):
        return {}
    out = {}
    for src, dst in (("prompt_tokens", "prompt"), ("completion_tokens", "completion")):
        if isinstance(u.get(src), int) and not isinstance(u.get(src), bool):
            out[dst] = u[src]
    det = u.get("prompt_tokens_details")
    if isinstance(det, dict) and isinstance(det.get("cached_tokens"), int):
        out["cache_read"] = det["cached_tokens"]
    return out


def _usage_out(input_tokens: int, output_tokens: int) -> dict:
    return {"input_tokens": input_tokens, "output_tokens": output_tokens,
            "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}


def message_from_openai(resp: dict, *, model: str, msg_id: str, input_estimate: int, stop_sequences=None) -> dict:
    """OpenAI 비스트리밍 답 → Anthropic message. 생각 글(reasoning_content)은 싣지 않는다. 사용량이 없으면 글자로 어림한다(Claude Code 의 창 셈이
    0 을 보지 않게 — 사람별 셈에는 어림을 쓰지 않는다)."""
    choices = resp.get("choices") if isinstance(resp, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ValueError("choices 가 없다")
    ch = choices[0]
    m = ch.get("message") if isinstance(ch.get("message"), dict) else {}
    content: list[dict] = []
    text = m.get("content")
    out_chars = 0
    if isinstance(text, str) and text:
        content.append({"type": "text", "text": text})
        out_chars += len(text)
    for tc in m.get("tool_calls") or []:
        fn = tc.get("function") if isinstance(tc, dict) and isinstance(tc.get("function"), dict) else {}
        name = str(fn.get("name") or "")
        if not name:
            continue
        raw = fn.get("arguments")
        out_chars += len(raw) if isinstance(raw, str) else 0
        try:
            inp = json.loads(raw) if isinstance(raw, str) and raw.strip() else (raw if isinstance(raw, dict) else {})
        except ValueError:
            inp = None
        if not isinstance(inp, dict):
            content.append({"type": "text", "text": f"⚠ 도구 {name} 의 인자가 JSON 객체가 아니어서 빈 인자로 보낸다 — 원문: {str(raw)[:2000]}"})
            inp = {}
        content.append({"type": "tool_use", "id": tool_id(), "name": name, "input": inp})
    has_tool = any(b["type"] == "tool_use" for b in content)
    reason, seq = _stop_reason(ch.get("finish_reason"), has_tool, ch.get("stop_reason"), stop_sequences)
    u = _usage_in(resp.get("usage"))
    return {"id": msg_id, "type": "message", "role": "assistant", "model": model, "content": content,
            "stop_reason": reason, "stop_sequence": seq,
            "usage": _usage_out(u.get("prompt", input_estimate), u.get("completion", max(1, out_chars // 4) if out_chars else 0))}


class StreamTranslator:
    """OpenAI 스트림 조각 → Anthropic SSE 사건. 조각마다 feed 가 곧바로 사건을 돌려준다(모으지 않는다). 글 블록이 먼저, 도구 호출은 저마다 제 블록
    (앞 블록을 닫고 연다 — vLLM 의 도구 해석기는 호출을 차례로 흘린다). 이름이 오기 전의 인자 조각만 그 도구 몫으로 잠깐 쥐고, 이름이 끝내 오지 않은
    호출은 버린다. 닫은 도구 블록에 늦게 온 조각(뜻밖이다)은 그 블록 번호로 그대로 낸다."""

    def __init__(self, *, model: str, input_estimate: int, stop_sequences=None):
        self.model = model
        self.msg_id = "msg_" + secrets.token_hex(12)
        self.input_estimate = input_estimate
        self.stop_sequences = list(stop_sequences or [])
        self._next = 0
        self._open: tuple | None = None          # ("text", 블록 번호) · ("tool", 상류 도구 번호)
        self._tools: dict[int, dict] = {}
        self._finish = None
        self._matched = None
        self.usage: dict | None = None            # 상류가 준 usage(include_usage)
        self.out_chars = 0
        self.has_tool = False

    def start(self) -> str:
        return _sse("message_start", {"type": "message_start", "message": {
            "id": self.msg_id, "type": "message", "role": "assistant", "model": self.model, "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": _usage_out(self.input_estimate, 0)}})

    def _close(self) -> list[str]:
        if self._open is None:
            return []
        kind, ref = self._open
        self._open = None
        out = []
        if kind == "tool":
            t = self._tools[ref]
            t["closed"] = True
            if not t["sent"]:
                out.append(_sse("content_block_delta", {"type": "content_block_delta", "index": t["index"],
                                                        "delta": {"type": "input_json_delta", "partial_json": "{}"}}))
            ref = t["index"]
        out.append(_sse("content_block_stop", {"type": "content_block_stop", "index": ref}))
        return out

    def _json(self, t: dict, frag: str) -> str:
        t["sent"] = True
        self.out_chars += len(frag)
        return _sse("content_block_delta", {"type": "content_block_delta", "index": t["index"],
                                            "delta": {"type": "input_json_delta", "partial_json": frag}})

    def feed(self, chunk: dict) -> list[str]:
        out: list[str] = []
        if isinstance(chunk.get("usage"), dict):
            self.usage = chunk["usage"]
        for ch in chunk.get("choices") or []:
            if not isinstance(ch, dict) or ch.get("index", 0) != 0:
                continue
            delta = ch.get("delta") if isinstance(ch.get("delta"), dict) else {}
            text = delta.get("content")
            if isinstance(text, str) and text:
                if self._open is None or self._open[0] != "text":
                    out += self._close()
                    self._open = ("text", self._next)
                    self._next += 1
                    out.append(_sse("content_block_start", {"type": "content_block_start", "index": self._open[1],
                                                            "content_block": {"type": "text", "text": ""}}))
                self.out_chars += len(text)
                out.append(_sse("content_block_delta", {"type": "content_block_delta", "index": self._open[1],
                                                        "delta": {"type": "text_delta", "text": text}}))
            for tc in delta.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                ti = tc.get("index", 0) if isinstance(tc.get("index"), int) else 0
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                t = self._tools.setdefault(ti, {"index": None, "name": "", "pending": [], "sent": False, "closed": False})
                if fn.get("name") and not t["name"]:
                    t["name"] = str(fn["name"])
                frag = fn.get("arguments") if isinstance(fn.get("arguments"), str) else ""
                if t["index"] is None:
                    if not t["name"]:
                        if frag:
                            t["pending"].append(frag)
                        continue
                    out += self._close()
                    t["index"] = self._next
                    self._next += 1
                    self._open = ("tool", ti)
                    self.has_tool = True
                    out.append(_sse("content_block_start", {"type": "content_block_start", "index": t["index"],
                                                            "content_block": {"type": "tool_use", "id": tool_id(),
                                                                              "name": t["name"], "input": {}}}))
                    pend, t["pending"] = t["pending"], []
                    for p in pend:
                        out.append(self._json(t, p))
                if frag:
                    out.append(self._json(t, frag))
            if ch.get("finish_reason"):
                self._finish = ch["finish_reason"]
            if ch.get("stop_reason") is not None:
                self._matched = ch.get("stop_reason")
        return out

    def finish(self) -> list[str]:
        out = self._close()
        reason, seq = _stop_reason(self._finish, self.has_tool, self._matched, self.stop_sequences)
        u = _usage_in(self.usage)
        usage = {"output_tokens": u.get("completion", max(1, self.out_chars // 4) if self.out_chars else 0)}
        if "prompt" in u:
            usage["input_tokens"] = u["prompt"]      # 시작 사건의 어림을 실제 값으로 고친다
        out.append(_sse("message_delta", {"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": seq},
                                          "usage": usage}))
        out.append(_sse("message_stop", {"type": "message_stop"}))
        return out

    def from_full(self, resp: dict) -> list[str]:
        """비스트리밍 상류의 다 받은 답 → message_start 뒤의 사건 전부(시작 사건은 이미 나갔다)."""
        msg = message_from_openai(resp, model=self.model, msg_id=self.msg_id, input_estimate=self.input_estimate,
                                  stop_sequences=self.stop_sequences)
        self.usage = resp.get("usage") if isinstance(resp.get("usage"), dict) else None
        return message_events(msg)


def message_events(msg: dict) -> list[str]:
    """Anthropic message → 시작 사건 뒤의 SSE 사건(블록마다 start · 한 번의 delta · stop, message_delta, message_stop)."""
    out: list[str] = []
    for i, b in enumerate(msg["content"]):
        if b["type"] == "text":
            out.append(_sse("content_block_start", {"type": "content_block_start", "index": i,
                                                    "content_block": {"type": "text", "text": ""}}))
            out.append(_sse("content_block_delta", {"type": "content_block_delta", "index": i,
                                                    "delta": {"type": "text_delta", "text": b["text"]}}))
        else:
            out.append(_sse("content_block_start", {"type": "content_block_start", "index": i,
                                                    "content_block": {"type": "tool_use", "id": b["id"], "name": b["name"], "input": {}}}))
            out.append(_sse("content_block_delta", {"type": "content_block_delta", "index": i,
                                                    "delta": {"type": "input_json_delta",
                                                              "partial_json": json.dumps(b["input"], ensure_ascii=False)}}))
        out.append(_sse("content_block_stop", {"type": "content_block_stop", "index": i}))
    out.append(_sse("message_delta", {"type": "message_delta",
                                      "delta": {"stop_reason": msg["stop_reason"], "stop_sequence": msg["stop_sequence"]},
                                      "usage": {"input_tokens": msg["usage"]["input_tokens"],
                                                "output_tokens": msg["usage"]["output_tokens"]}}))
    out.append(_sse("message_stop", {"type": "message_stop"}))
    return out


# ── 오류 ────────────────────────────────────────────────────────────────────────────────────────────────────
class Fail(Exception):
    """Anthropic 오류 꼴로 내보낼 실패 — (HTTP 상태, 오류 종류, 글, retry-after)."""

    def __init__(self, status: int, etype: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.status, self.etype, self.message, self.retry_after = status, etype, message, retry_after

    def body(self) -> dict:
        return {"type": "error", "error": {"type": self.etype, "message": self.message}}


_CTX_OVERFLOW = re.compile(r"maximum context length|context length|context window|prompt is too long|too many tokens"
                           r"|reduce the length", re.I)
_N_WINDOW = re.compile(r"maximum context length is (\d+)", re.I)
_N_TOTAL = re.compile(r"you requested (\d+) tokens", re.I)
_N_INPUT = re.compile(r"\((\d+) in the messages|has (\d+) input tokens|request has (\d+) tokens", re.I)
_N_OUTPUT = re.compile(r"(\d+) in the completion|is too large: (\d+)", re.I)


def _first_int(rx: re.Pattern, text: str) -> int | None:
    m = rx.search(text)
    if not m:
        return None
    return next((int(g) for g in m.groups() if g), None)


def _upstream_message(text: str) -> str:
    """vLLM 오류 본문의 글 — {"message": …}(옛 꼴) · {"error": {"message": …}}(새 꼴) · {"detail": …}, 아니면 앞 500자."""
    try:
        d = json.loads(text)
    except ValueError:
        return text.strip()[:500]
    if isinstance(d, dict):
        err = d.get("error")
        for v in (err.get("message") if isinstance(err, dict) else err, d.get("message"), d.get("detail")):
            if isinstance(v, str) and v:
                return v[:2000]
    return text.strip()[:500]


def prompt_too_long(msg: str) -> str:
    """창 넘침 → Claude Code 가 알아보는 글. 입력은 창에 드는데 입력 + max_tokens 가 넘으면 Anthropic 의 「input length and `max_tokens` exceed
    context limit: X + Y > Z」 — Claude Code 가 max_tokens 를 줄여 저절로 다시 보낸다. 모두 「prompt is too long」 으로 옮겨 그 길이 막혀, 그 띠(200k 창이면
    입력 168k ~ 200k)에서 사람이 /compact 로 맥락을 잃었다(12-04 반대 검토). 입력만으로 넘거나 둘을 가를 수 없으면 「prompt is too long」(대화를 접는다)."""
    window = _first_int(_N_WINDOW, msg)
    inp, outp = _first_int(_N_INPUT, msg), _first_int(_N_OUTPUT, msg)
    if window and inp is not None and outp and inp < window:
        return f"input length and `max_tokens` exceed context limit: {inp} + {outp} > {window} (상류: {msg[:300]})"
    total = _first_int(_N_TOTAL, msg)
    if total is None:
        total = (inp + (outp or 0)) if inp is not None else None
    head = f"prompt is too long: {total} tokens > {window} maximum" if window and total else "prompt is too long"
    return f"{head} (상류: {msg[:300]})"


def classify(status: int, text: str, headers=None) -> Fail:
    """상류의 4xx · 5xx → Anthropic 오류. 400 창 넘침 → invalid_request_error 「prompt is too long」, 429 → rate_limit_error, 그 밖 4xx →
    invalid_request_error, 5xx → api_error(529 가 아니다 — Claude Code 는 api_error 를 다시 보낸다)."""
    msg = _upstream_message(text)
    if status in (400, 413) and _CTX_OVERFLOW.search(msg):
        return Fail(400, "invalid_request_error", prompt_too_long(msg))
    if status == 429:
        ra = str((headers or {}).get("retry-after") or "")
        return Fail(429, "rate_limit_error", f"상류 LLM 이 바쁘다(429) — {msg}", int(ra) if ra.isdigit() else RETRY_AFTER_S)
    if 400 <= status < 500:
        return Fail(400, "invalid_request_error", f"상류 LLM 이 요청을 거절했다({status}) — {msg}")
    return Fail(500, "api_error", f"상류 LLM 오류({status}) — {msg[:300]}")


def error_response(f: Fail) -> JSONResponse:
    headers = {"retry-after": str(f.retry_after)} if f.retry_after is not None else None
    return JSONResponse(f.body(), status_code=f.status, headers=headers)


def _sse_error(f: Fail) -> str:
    return _sse("error", f.body())


# ── 한도 · 셈 ───────────────────────────────────────────────────────────────────────────────────────────────
class Limiter:
    """박스 동시 MAX_INFLIGHT · 사람당 PER_USER. 수만 센다 — 기다리는 표는 기다리는 그 루프에서 짓는다(모듈에 asyncio 객체를 두지 않는다 —
    llm_gate · review_gate 와 같은 까닭). 자리가 나면 기다리는 표를 모두 깨워 다시 겨룬다(몇 건이라 차례를 따로 두지 않는다)."""

    def __init__(self):
        self.total = 0
        self.by_user: dict[str, int] = {}
        self._waiters: list = []

    def _fits(self, user: str) -> bool:
        return self.total < MAX_INFLIGHT and self.by_user.get(user, 0) < PER_USER

    async def acquire(self, user: str, wait_s: float) -> bool:
        deadline = time.monotonic() + wait_s
        while True:
            if self._fits(user):
                self.total += 1
                self.by_user[user] = self.by_user.get(user, 0) + 1
                return True
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            fut = asyncio.get_running_loop().create_future()
            self._waiters.append(fut)
            try:
                await asyncio.wait_for(fut, left)
            except asyncio.TimeoutError:
                pass
            finally:
                self._waiters = [w for w in self._waiters if w is not fut]

    def release(self, user: str) -> None:
        self.total = max(0, self.total - 1)
        n = self.by_user.get(user, 0) - 1
        if n > 0:
            self.by_user[user] = n
        else:
            self.by_user.pop(user, None)
        for w in self._waiters:
            if not w.done():
                w.set_result(True)


LIMITER = Limiter()
_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}")
_BY_MODEL_MAX = 32
STATS: dict = {"calls": 0, "errors": 0, "rate_limited": 0, "by_model": {}}


def _count_model(requested: str) -> None:
    name = requested if _MODEL_NAME.fullmatch(requested or "") else "(other)"
    bm = STATS["by_model"]
    if name not in bm and len(bm) >= _BY_MODEL_MAX:
        name = "(other)"
    bm[name] = bm.get(name, 0) + 1


def health() -> dict:
    """/health.pc_llm — 지금 도는 수 · 이번 기동의 호출 · 실패 · 한도로 돌려보낸 수 · 요청 모델 이름별 호출(사람 · 글은 싣지 않는다)."""
    return {"inflight": LIMITER.total, "calls": STATS["calls"], "errors": STATS["errors"],
            "rate_limited": STATS["rate_limited"], "by_model": dict(STATS["by_model"])}


def _reset_for_tests() -> None:
    global LIMITER
    LIMITER = Limiter()
    STATS.update(calls=0, errors=0, rate_limited=0, by_model={})


# ── 상류 호출 하나 ───────────────────────────────────────────────────────────────────────────────────────────
class _Call:
    """상류 호출 하나 — 관문 자리 · 클라이언트 · 응답을 쥐고 aclose 가 모두 돌려준다(두 번 불려도 한 번만)."""

    def __init__(self, up: Upstream, body: dict, *, stream: bool, affinity: str = ""):
        self.up = up
        self.stream = stream and not up.nostream
        payload = dict(body)
        payload["stream"] = self.stream
        if self.stream:
            payload["stream_options"] = {"include_usage": True}    # Claude Code 의 창 셈 · 사람별 토큰 — 흘려 받아도 사용량을 받는다
        if up.template:
            payload["chat_template_kwargs"] = dict(up.template)    # openai SDK 의 extra_body 와 같은 자리(본문 맨 위)
        self.payload = payload
        self.headers = {"Authorization": f"Bearer {up.key}"}
        if up.affinity and affinity:
            self.headers[_AFFINITY_HEADER] = affinity
        self.full: dict | None = None
        self._gate_key = None
        self._client: httpx.AsyncClient | None = None
        self._resp: httpx.Response | None = None
        self._closed = False
        self._stat = None       # 서버별 현황(llm_stats — /health.llm_servers → 관리 › LLM · GPU 현황)의 호출 하나
        self._ok = False        # 끝까지 받았다 — aclose 가 성공으로 닫는다(아니면 취소)

    async def open(self) -> None:
        """관문 자리를 얻고 상류에 보내 머리(상태)를 받는다 — 비스트리밍이면 본문까지. 실패는 Fail."""
        if self.up.gated:
            key = object()
            await llm_gate.GATE.acquire(key, "pc")
            self._gate_key = key
        self._client = _new_client()
        req = self._client.build_request("POST", f"{self.up.url.rstrip('/')}/chat/completions", json=self.payload,
                                         headers=self.headers)
        # 서버별 현황에 이 호출을 든다 — 관문에서 기다린 시간은 빼고(관문 뒤에서 연다) 상류에 보낸 때부터 잰다
        self._stat = llm_stats.begin(call_trace.server_label(self.up.url))
        try:
            self._resp = await self._client.send(req, stream=True)
            llm_stats.moved(self._stat, self._resp)
            if self._resp.status_code >= 400:
                text = (await self._resp.aread()).decode("utf-8", errors="replace")
                llm_stats.end(self._stat, llm_stats.Failed(self._resp.status_code))
                raise classify(self._resp.status_code, text, self._resp.headers)
            if not self.stream:
                try:
                    self.full = json.loads(await self._resp.aread())
                except ValueError as exc:
                    llm_stats.end(self._stat, llm_stats.Failed(None, "BadJSON"))
                    raise Fail(500, "api_error", "상류 LLM 의 답이 JSON 이 아니다") from exc
                self._ok = True
        except (httpx.TimeoutException, httpx.HTTPError) as exc:
            llm_stats.end(self._stat, exc)
            raise self._fail(exc) from exc

    @staticmethod
    def _fail(exc: Exception) -> Fail:
        if isinstance(exc, httpx.TimeoutException):
            return Fail(500, "api_error", f"상류 LLM 이 시간 안에 답하지 않았다({type(exc).__name__} — LLM_TIMEOUT_S "
                                          f"{TIMEOUT_S:g}초 · LLM_CONNECT_TIMEOUT_S {CONNECT_TIMEOUT_S:g}초)")
        return Fail(500, "api_error", f"상류 LLM 에 닿지 못했다({type(exc).__name__})")

    async def chunks(self):
        """흘려 받는 상류의 조각(dict) — `data: [DONE]` 에서 끝난다. 상류가 흘리는 도중의 오류 조각은 Fail 로 올린다."""
        try:
            async for line in self._resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                llm_stats.first(self._stat)
                data = line[5:].strip()
                if data == "[DONE]":
                    self._ok = True
                    return
                try:
                    chunk = json.loads(data)
                except ValueError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                if "error" in chunk or chunk.get("object") == "error":
                    err = chunk.get("error") if isinstance(chunk.get("error"), dict) else chunk
                    code = err.get("code")
                    llm_stats.end(self._stat, llm_stats.Failed(code if isinstance(code, int) and code >= 400 else 500))
                    raise classify(code if isinstance(code, int) and code >= 400 else 500,
                                   json.dumps({"message": str(err.get("message") or "상류가 흘리던 중 오류")}, ensure_ascii=False))
                yield chunk
        except httpx.TimeoutException as exc:
            llm_stats.end(self._stat, exc)
            raise Fail(500, "api_error", f"상류 LLM 의 스트림이 끊겼다({type(exc).__name__} — LLM_TIMEOUT_S {TIMEOUT_S:g}초)") from exc
        except httpx.HTTPError as exc:
            llm_stats.end(self._stat, exc)
            raise Fail(500, "api_error", f"상류 LLM 의 스트림이 끊겼다({type(exc).__name__})") from exc

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        # 끝까지 받았으면 성공, 아니면 취소(사람이 끊음 · 앞에서 실패해 이미 닫힌 호출은 end 가 두 번째를 무시한다)
        llm_stats.end(self._stat, None if self._ok else asyncio.CancelledError())
        try:
            if self._resp is not None:
                await self._resp.aclose()
            if self._client is not None:
                await self._client.aclose()
        finally:
            if self._gate_key is not None:
                llm_gate.GATE.release(self._gate_key)
                self._gate_key = None


def _record(up: Upstream, user: str, usage, model_said) -> None:
    """사람별 LLM 토큰 — 종류 pc · 그 사람. 상류가 준 사용량만(없으면 '모름')."""
    model = str(model_said or "") or up.model
    usage_tokens.record(model, _usage_in(usage), user=user, kind="pc")


class _ClosingStream(StreamingResponse):
    """SSE 응답 — 끝나든 끊기든 on_close 가 돈다. 생성기가 한 번도 돌지 않으면(머리를 보내다 끊김 — ASGI spec 2.4) 생성기 finally 도 돌지 않고,
    send 가 끊김으로 실패하면 Starlette 는 생성기를 yield 에 세워 둔 채 나간다 — 그래서 응답 쪽에서 닫는다(포털 _ReleasingStream 과 같은 꼴)."""

    def __init__(self, content, on_close, **kw):
        super().__init__(content, **kw)
        self._on_close = on_close

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._on_close()
            close = getattr(self.body_iterator, "aclose", None)
            if close is not None:
                with anyio.CancelScope(shield=True):
                    await close()


def _affinity_key(req: dict, user: str) -> str:
    """대화 머리 값 — Claude Code 가 metadata.user_id 에 세션을 싣는다. 없으면 사람."""
    md = req.get("metadata") if isinstance(req.get("metadata"), dict) else {}
    base = f"{user}|{md.get('user_id') or ''}"
    return hashlib.sha256(base.encode("utf-8", "replace")).hexdigest()[:16]      # 외톨이 서로게이트가 든 값도 예외 없이(12-04 반대 검토)


# ── 창구 ────────────────────────────────────────────────────────────────────────────────────────────────────
def _user_of(request) -> str:
    return usage_tokens.norm_user(request.headers.get(USER_HEADER))


async def _body_of(request) -> dict:
    raw = await request.body()
    try:
        req = await asyncio.to_thread(json.loads, raw) if len(raw) > OFFLOOP_BYTES else json.loads(raw)
    except ValueError as exc:
        raise Fail(400, "invalid_request_error", "본문이 JSON 이 아니다") from exc
    if not isinstance(req, dict):
        raise Fail(400, "invalid_request_error", "본문은 JSON 객체여야 한다")
    return req


def _scrub(v):
    """외톨이 서로게이트(잘린 이모지 따위)를 U+FFFD 로 — httpx 가 본문을 UTF-8 로 만들다 실패해 상류에 보내지도 못하고 엉뚱한 500 으로 끝났고, Claude Code 가
    그것을 열 번 다시 보냈다(12-04 반대 검토)."""
    if isinstance(v, str):
        return _SURROGATE.sub("\ufffd", v)          # 짝이 맞는 둘은 파이썬 글에서 이미 한 글자다 — 남은 것은 모두 외톨이
    if isinstance(v, list):
        return [_scrub(x) for x in v]
    if isinstance(v, dict):
        return {k: _scrub(x) for k, x in v.items()}
    return v


def _has_image_parts(body: dict) -> bool:
    return any(isinstance(m.get("content"), list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"])
               for m in body.get("messages") or [] if isinstance(m, dict))


def _strip_image_parts(body: dict) -> dict:
    """그림을 못 받는 상류 — 그림 조각을 빼고 「[그림 N장 — 이 모델은 그림을 읽지 못해 뺐다]」 한 줄로(app 의 vision.strip_images 와 같은 글)."""
    msgs = []
    for m in body.get("messages") or []:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in c):
            n = sum(1 for p in c if isinstance(p, dict) and p.get("type") == "image_url")
            texts = [p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text"]
            m = {**m, "content": "\n".join(t for t in texts if t) + f"\n[그림 {n}장 — 이 모델은 그림을 읽지 못해 뺐다]"}
        msgs.append(m)
    return {**body, "messages": msgs}


def _sees_images(up: Upstream) -> bool:
    """그 상류가 그림을 받나 — 웹 챗 · 심의와 같은 탐침(vision.supports — 서버마다 한 번, 손잡이 CHAT_LLM_VISION · LLM_VISION)."""
    setting = os.environ.get("CHAT_LLM_VISION" if up.name == "chat" else "LLM_VISION", "auto")
    return _vision.supports(setting, up.url, up.key, up.model)


def _prepare(req: dict, up: Upstream, user: str) -> tuple[dict, int, list, str]:
    """번역 · 서로게이트 고치기 · 어림 · 대화 머리 — 한도 자리를 잡기 전에 다 한다(그 사이 예외가 나도 자리가 새지 않는다). BadRequest 는 400."""
    body = to_openai(req, model=up.model, max_tokens_cap=MAX_TOKENS, temperature_default=TEMPERATURE)
    try:
        json.dumps(body, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        body = _scrub(body)
    return body, estimate_tokens(req), body.get("stop") or [], _affinity_key(req, user)


async def count_tokens(request):
    """POST /pc-llm/v1/messages/count_tokens — 상류에 묻지 않는 어림 {input_tokens}."""
    if not _user_of(request):
        return error_response(Fail(403, "permission_error", "X-HWAX-User 머리가 없다 — 포털을 거쳐 부른다"))
    try:
        req = await _body_of(request)
    except Fail as f:
        return error_response(f)
    return JSONResponse({"input_tokens": estimate_tokens(req)})


async def messages(request, *, glm: tuple[str, str, str]):
    """POST /pc-llm/v1/messages — Anthropic Messages(stream 참 · 거짓). glm 은 app 의 (VLLM_BASE_URL, VLLM_MODEL, VLLM_API_KEY)."""
    user = _user_of(request)
    if not user:
        return error_response(Fail(403, "permission_error", "X-HWAX-User 머리가 없다 — 포털을 거쳐 부른다"))
    try:
        req = await _body_of(request)
    except Fail as f:
        return error_response(f)
    requested = str(req.get("model") or "")
    up = resolve(request.app.state, requested, glm)
    STATS["calls"] += 1
    _count_model(requested)
    big = len(await request.body()) > OFFLOOP_BYTES
    try:
        body, est, stops, affinity = await asyncio.to_thread(_prepare, req, up, user) if big else _prepare(req, up, user)
    except BadRequest as exc:
        STATS["errors"] += 1
        return error_response(Fail(400, "invalid_request_error", str(exc)))
    except Exception as exc:  # noqa: BLE001 — 자리를 잡기 전이라 새지 않는다. 까닭을 숨기지 않고 400 으로
        STATS["errors"] += 1
        return error_response(Fail(400, "invalid_request_error", f"요청을 옮기지 못했다({type(exc).__name__})"))
    if _has_image_parts(body) and not await asyncio.to_thread(_sees_images, up):
        # 그림을 못 받는 상류(텍스트 전용 GLM)에 image_url 을 보내면 400 이고, 그림이 이력에 남아 그 세션의 뒤 요청이 모두 실패했다(12-04 반대 검토)
        body = _strip_image_parts(body)
    if not await LIMITER.acquire(user, SLOT_WAIT_S):
        STATS["rate_limited"] += 1
        return error_response(Fail(429, "rate_limit_error",
                                   f"PC LLM 길이 바쁘다 — 동시 {MAX_INFLIGHT}건 · 사람당 {PER_USER}건 상한에서 {SLOT_WAIT_S:g}초를 기다렸다. "
                                   "잠시 뒤 다시 보낸다", RETRY_AFTER_S))
    released = {"done": False}

    def _release() -> None:
        if not released["done"]:
            released["done"] = True
            LIMITER.release(user)

    call = _Call(up, body, stream=bool(req.get("stream")), affinity=affinity)
    if not req.get("stream"):
        try:
            # 사람이 끊으면 상류 호출도 거둔다 — 다 받을 때까지(최대 LLM_TIMEOUT_S) 자리를 쥐고 GLM 이 버려질 답을 만들었다(12-04 반대 검토)
            opener = asyncio.ensure_future(call.open())
            while not opener.done():
                await asyncio.wait({opener}, timeout=1.0)
                if not opener.done() and await request.is_disconnected():
                    opener.cancel()
                    _say(f"{up.name} — 사람이 끊어 비스트리밍 상류 호출을 거뒀다 · 모델 {requested[:40]!r}")
                    return JSONResponse({"type": "error", "error": {"type": "api_error", "message": "클라이언트가 끊었다"}}, status_code=499)
            opener.result()
            msg = message_from_openai(call.full, model=requested, msg_id="msg_" + secrets.token_hex(12), input_estimate=est,
                                      stop_sequences=stops)
            _record(up, user, call.full.get("usage"), call.full.get("model"))
            return JSONResponse(msg)
        except Fail as f:
            STATS["errors"] += 1
            _say(f"{up.name} 실패 — {f.status} {f.etype} · 모델 {requested[:40]!r}")
            return error_response(f)
        except ValueError:
            STATS["errors"] += 1
            return error_response(Fail(500, "api_error", "상류 LLM 의 답 꼴을 읽지 못했다(choices 없음)"))
        finally:
            await call.aclose()
            _release()
    return await _stream(call, up, user, requested, est, stops, _release)


async def _stream(call: _Call, up: Upstream, user: str, requested: str, est: int, stops: list, release):
    tr = StreamTranslator(model=requested, input_estimate=est, stop_sequences=stops)
    loop = asyncio.get_running_loop()
    head = loop.create_future()
    q: asyncio.Queue = asyncio.Queue()

    async def _produce() -> None:
        try:
            try:
                await call.open()
            except Fail as f:
                if not head.done():
                    head.set_exception(f)
                return
            head.set_result(True)
            if call.full is not None:
                for ev in tr.from_full(call.full):
                    q.put_nowait(ev)
                model_said = call.full.get("model")
            else:
                model_said = None
                async for chunk in call.chunks():
                    model_said = model_said or chunk.get("model")
                    for ev in tr.feed(chunk):
                        q.put_nowait(ev)
                for ev in tr.finish():
                    q.put_nowait(ev)
            _record(up, user, tr.usage, model_said)
        except Fail as f:
            STATS["errors"] += 1
            _say(f"{up.name} 스트림 실패 — {f.status} {f.etype} · 모델 {requested[:40]!r}")
            q.put_nowait(_sse_error(f))
        except (ValueError, KeyError, TypeError) as exc:
            STATS["errors"] += 1
            _say(f"{up.name} 답 꼴을 읽지 못했다 — {type(exc).__name__} · 모델 {requested[:40]!r}")
            q.put_nowait(_sse_error(Fail(500, "api_error", f"상류 LLM 의 답 꼴을 읽지 못했다({type(exc).__name__})")))
        finally:
            if not head.done():              # 뜻밖의 예외 · 취소 — 기다리는 쪽이 멈추지 않게
                head.set_exception(Fail(500, "api_error", "상류 호출이 머리 전에 끝났다"))
            await call.aclose()
            q.put_nowait(None)

    task = asyncio.create_task(_produce(), name="pc-llm-upstream")

    def _on_close() -> None:
        if not task.done():
            task.cancel()                    # 구독이 끊겼다 — 상류도 끊는다(finally 가 관문 · 연결을 돌려준다)
        if head.done() and not head.cancelled():
            head.exception()                 # 읽지 않은 예외 경고를 막는다
        release()

    try:
        await asyncio.wait({head}, timeout=HEAD_WAIT_S)
    except BaseException:
        _on_close()                          # 이 처리가 취소됐다 — 상류 · 한도 자리를 돌려준다
        raise
    if head.done() and head.exception() is not None:
        f = head.exception()
        STATS["errors"] += 1
        _say(f"{up.name} 실패 — {f.status} {f.etype} · 모델 {requested[:40]!r}")
        await asyncio.gather(task, return_exceptions=True)
        release()
        return error_response(f)

    async def _events():
        try:
            yield tr.start()
            while not head.done():
                done, _ = await asyncio.wait({head}, timeout=PING_S)
                if not done:
                    yield PING
            try:
                head.result()
            except Fail as f:
                STATS["errors"] += 1
                _say(f"{up.name} 실패(응답을 연 뒤) — {f.status} {f.etype} · 모델 {requested[:40]!r}")
                yield _sse_error(f)
                return
            get = None
            try:
                while True:
                    if get is None:
                        get = asyncio.ensure_future(q.get())
                    done, _ = await asyncio.wait({get}, timeout=PING_S)
                    if not done:
                        yield PING
                        continue
                    item, get = get.result(), None
                    if item is None:
                        break
                    yield item
            finally:
                if get is not None and not get.done():
                    get.cancel()
        finally:
            _on_close()

    return _ClosingStream(_events(), _on_close, media_type="text/event-stream", headers=SSE_HEADERS)


__all__ = ["Upstream", "resolve", "BadRequest", "to_openai", "estimate_tokens", "message_from_openai", "StreamTranslator",
           "message_events", "Fail", "classify", "prompt_too_long", "Limiter", "LIMITER", "health", "messages", "count_tokens"]
