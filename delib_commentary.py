# 심의 결정문 뒤 「의장 해설」 — 배경지식을 덧붙여 결론까지의 논리를 설명하는 후처리(모델 고르기 · 입력 맞추기 · 지시문 · 결정문 절)
"""의장 해설(HWAXPortal docs/delib-breadth W3 · DB-3 · DB-4).

**왜 있나.** 기본 심의는 서버 엔진(박스 LLM — cae00 은 GLM)이 돌고, 지시문이 모델 자체의 지식을 낮은 등급으로 다뤄 결정문이 지식카드 · 조회
밖으로 나가지 않는다(PLAN §0 ① ②). 결정문이 난 뒤 의장이 그 결론까지의 논리를 이 분야의 배경지식을 덧붙여 설명하는 절을 붙인다. **결정은
바꾸지 않는다** — 결정문 끝에 `■ 의장 해설 — <모델> · 배경지식 포함(결정의 근거가 아니다)` 절로 붙고(대화 · RA 보고서 · 잡 원장 ·
deliberate_result 가 그대로 받는다) 따로 사건 delib {kind: commentary, text, model, by} 을 낸다.

**모델.** 그 사람이 웹 챗 Claude 를 쓸 수 있으면(박스에 Claude 가 켜져 있고 요청 시점 권한에 feat:chat-claude — 또는 CLAUDE_CHAT_FOR=all)
Claude, 아니면 이 심의의 LLM. Claude 로 가는 것은 심의 내용을 사외 API 로 보내는 일이라 이미 그 반출을 허가받은 사람에게만 간다(DB-4 — 새 권한을
만들지 않는다). 판정은 웹 챗 심의 입구(app._with_delib_images)가 그 사람의 요청 시점 권한으로 하고 CLAUDE 에 건다. 권한을 모르는 입구(MCP 잡 ·
리스크 앱 러너 · 권한 칸이 없는 옛 호출)는 걸지 않는다 — 그 심의는 늘 이 심의의 LLM 으로 짓는다(사람이 허가받았는지 모르면 사외로 보내지 않는다).
Claude 가 실패하면 이 심의의 LLM 으로 그 창에 다시 맞춰 짓고 그렇다고 알린다.

**손잡이** DELIB_COMMENTARY — auto(기본 — 위 규칙) · llm(늘 이 심의의 LLM — 사외로 보내지 않는다) · off(짓지 않는다 — 단계도 내지 않는다).
모르는 값은 llm 으로 읽는다 — 사외로 보내지 않는 쪽이고, 켜 둔 기본을 오타 하나로 말없이 끄지 않는다. 요청마다 읽는다(재기동 없이 바뀐다).

**짓지 않는 곳.** 의장이 결정문을 못 낸 단 · 리스크 심사 계열(D-18 — chair_template risk-review, 리스크 앱 러너가 띄운 패널 started_by=app).

**입력.** 질문 · 결정문(이번에 붙인 쉬운 설명은 뺀다 — 결정문을 쉬운 말로 옮긴 글이다) · 라운드별 좌석 입장(한 줄 요약 · 해석 · 우려 · 일반지식 ·
마지막 라운드의 입장) · 소수 의견(마지막 라운드에 동의가 아닌 좌석) · 근거 목록의 제목(호출자 근거 [e:N] · 좌석 조회). 고른 모델의 창에 엔진의
후처리 텍스트 턴 셈(deliberation._text_turn_room)으로 맞추고, 넘치면 칸마다 무게대로 나눠 줄인 뒤 카드(의장 해설 입력 상한 초과)로 알린다.
"""
from __future__ import annotations

import contextvars
import os

import external_llm

KNOB = "DELIB_COMMENTARY"
MODES = ("auto", "llm", "off")
STAGE = "commentary"
HEAD = "■ 의장 해설"
TAIL = "배경지식 포함(결정의 근거가 아니다)"
BG = "[배경지식]"
# 웹 챗 심의 입구(app._with_delib_images)가 거는 칸 — 그 사람이 해설을 Claude 로 받을 수 있으면 {llm, model, effort, ctx, max_tokens}, 아니면 None.
# 시험이 다시 읽지(reload) 않는 이 모듈에 둔다 — deliberation 을 다시 읽어도 변수가 같다(delib_resume 과 같은 까닭).
CLAUDE: contextvars.ContextVar = contextvars.ContextVar("delib_commentary_claude", default=None)

_PLAIN_SEP = "\n\n---\n\n■ 쉬운 설명\n"     # 엔진이 쉬운 설명을 결정문에 붙이는 꼴(deliberation 4c)
_FLOOR = 7000                              # 좁은 창의 입력 바닥 — 쉬운 설명과 같은 값(dev 16K 창에서도 넘지 않던 값)
# 창이 모자랄 때 칸마다의 무게 — 결정문이 해설의 대상이고, 좌석 입장이 논리 사슬의 재료다. 짧은 칸은 무게와 상관없이 다 받는다(_alloc).
_WEIGHT = {"question": 1, "decision": 4, "positions": 3, "dissent": 1, "evidence": 1}
_LABEL = {"question": "질문", "decision": "결정문", "positions": "좌석 입장", "dissent": "소수 의견", "evidence": "근거 목록"}
_ARGS_MAX = 160                            # 근거 목록에 싣는 조회 인자의 길이 — 제목만 싣는다(결과 본문은 싣지 않는다)
_SEAT_FLOOR = 200                          # 좌석 입장을 줄일 때 한 줄의 바닥(_fit_rows floor)
_ROW_MARK = 26                             # 줄인 줄 하나가 더 쓰는 길이 — 줄바꿈 1 + 표식 ' …[12,345자 중 앞 1,234자]' 넉넉히
_warned: set = set()

SYSTEM = ("당신은 방금 끝난 심의를 주재한 의장입니다. 결정은 이미 났고 바꾸지 않습니다. 그 결론에 이른 논리를 따라가며 이 분야의 일반 지식을 "
          "덧붙여, 읽는 사람이 왜 그런 결론인지 이해하도록 설명합니다. 한국어로, 과장 없이 씁니다.")

PROMPT = """아래는 끝난 심의의 질문 · 결정문 · 라운드별 좌석 입장 · 소수 의견 · 근거 목록이다. 결정문의 결론과 결정 항목을 바꾸거나 새 결정을 내리지 말고, 아래 네 절로 「의장 해설」을 써라. 머리말 없이 네 절만 쓴다.

### 1. 결론까지의 논리
근거 → 판단 → 결론의 사슬을 따라간다. 결정 항목마다 어느 발언(라운드 · 좌석 키)과 어느 근거([e:N] · 조회)에 기대는지 밝히고, 근거에서 결론으로 건너뛴 곳(비약)이 있으면 그 자리를 짚는다.

### 2. 배경지식으로 본 설명
이 분야의 일반 지식(메커니즘 · 표준 · 흔한 실패 양상)으로 결론을 풀어 설명하거나 보강하거나 반박한다. 이 절의 항목은 모두 「[배경지식]」으로 시작한다. 수치는 「일반적으로 ~ 범위」 꼴로만 쓰고, 그 수치를 결정의 근거로 삼지 않는다.

### 3. 심의가 다루지 않은 것
빠진 관점 · 숨은 가정 · 다음에 확인할 것을 적는다.

### 4. 믿을 만한 정도
근거가 단단한 부분과 약한 부분을 갈라 적는다.

규칙 — 어느 절이든 심의 기록(결정문 · 좌석 발언 · 근거 목록)에 없는 내용을 쓰면 그 문장 앞에 「[배경지식]」을 붙인다. 출처 없는 구체 수치(특정 측정값 · 시험 결과 · 제품 사양)를 지어내지 않는다. 문장은 마침표로 끝낸다.

[질문]
{question}

[결정문]
{decision}

[라운드별 좌석 입장]
{positions}

[소수 의견]
{dissent}

[근거 목록 — 제목만]
{evidence}"""


def mode() -> str:
    """손잡이 DELIB_COMMENTARY — auto · llm · off. 모르는 값은 llm(사외로 보내지 않는 쪽)이고 값마다 한 번 로그에 남긴다."""
    raw = (os.environ.get(KNOB) or "auto").strip().lower()
    if raw in MODES:
        return raw
    if raw not in _warned:
        _warned.add(raw)
        print(f"[deliberation] ⚠ {KNOB}={raw[:40]!r} 를 모른다 — llm(이 심의의 LLM)으로 읽는다(auto · llm · off)")
    return "llm"


def model_label(llm, ext: bool = False) -> str:
    """이 심의의 LLM 의 모델 표시 — 과제 인사이트 카드와 같은 칸을 읽는다(deliberation insight_card 의 model)."""
    if ext:
        return "외부 응답자"
    return str(getattr(llm, "model_name", None) or getattr(llm, "model", None) or "") or "심의 LLM"


def choose(opts, llm, *, chair_failed: bool, ext: bool = False) -> dict | None:
    """이번 단의 해설을 지을 길 — None 이면 짓지 않는다(단계 사건도 내지 않는다). 돌려주는 것은 {by, llm, model, ctx, out[, effort, fallback]} —
    ctx 는 그 모델의 창(토큰 — 0 이면 이 심의의 창), out 은 출력 몫(토큰), fallback 은 Claude 가 실패했을 때 지을 이 심의의 LLM 길이다."""
    if chair_failed:
        return None
    if getattr(opts, "chair_template", "") == "risk-review" or getattr(opts, "started_by", "") == "app":
        return None         # D-18 — 리스크 심사의 좌석 · 결정문 규칙은 그쪽 설계가 정한다
    m = mode()
    if m == "off":
        return None
    box = {"by": "llm", "llm": llm, "model": model_label(llm, ext), "ctx": 0, "out": getattr(llm, "max_tokens", None) or 0}
    c = CLAUDE.get() if m == "auto" else None
    if not c:
        return box
    return {"by": "claude", "llm": c["llm"], "model": str(c.get("model") or "claude"), "effort": c.get("effort"),
            "ctx": int(c.get("ctx") or 0), "out": int(c.get("max_tokens") or 0), "fallback": box}


def _room(D, path: dict, fixed: int) -> int:
    """그 모델의 창에서 입력이 쓸 길이(자) — 엔진의 후처리 텍스트 턴 셈(_text_turn_room) 그대로다. Claude 는 그 창(CLAUDE_CHAT_CONTEXT_TOKENS)으로
    센다 — 엔진의 창 셈이 읽는 칸(external_llm.ctx_override)을 셈하는 동안만 그 값으로 세운다."""
    tok = external_llm.ctx_override.set(path["ctx"]) if path.get("ctx") else None
    try:
        return D._text_turn_room(fixed, _FLOOR, path.get("out") or 0)
    finally:
        if tok is not None:
            external_llm.ctx_override.reset(tok)


def _alloc(sizes: dict, budget: int) -> dict:
    """칸마다의 몫(자). 합이 budget 안이면 다 준다. 넘으면 무게(_WEIGHT)대로 나누되, 제 몫보다 짧은 칸은 그대로 주고 남는 몫을 나머지 칸이 다시
    무게대로 나눈다(_fit_rows 의 물 채우기를 무게로)."""
    if sum(sizes.values()) <= budget:
        return dict(sizes)
    caps, left, live = {}, budget, dict(sizes)
    while live:
        w = sum(_WEIGHT[k] for k in live)
        small = [k for k, n in live.items() if n * w <= left * _WEIGHT[k]]
        if not small:
            break
        for k in small:
            caps[k] = live.pop(k)
            left -= caps[k]
    w = sum(_WEIGHT[k] for k in live) or 1
    for k in live:
        caps[k] = max(1, left * _WEIGHT[k] // w)
    return caps


def _listed(D, v) -> str:
    items = v if isinstance(v, list) else ([v] if v else [])
    return "; ".join(D._item_text(x, 0) for x in items if x)


def parts(D, *, question: str, decision: str, plain: str, rounds: list, personas: list, last: list, evidence, pool,
          undecided: bool, dr) -> dict:
    """해설 입력의 칸 — {question, decision, dissent, evidence: 글, positions: [(줄 열쇠, 줄)]}. 좌석 입장은 라운드 · 좌석마다 한 줄이다(줄이면
    좌석마다 같은 몫으로 — 뒤 라운드 · 뒤 좌석이 통째로 빠지지 않게). 일반지식(general)은 그 칸이 있을 때만 싣는다."""
    core = decision.replace(_PLAIN_SEP + plain, "", 1) if plain else decision
    n = len(rounds)
    rows = []
    for i, (lst, _t) in enumerate(rounds, start=1):
        for o in lst or []:
            if not isinstance(o, dict):
                continue
            bits = []
            short = o.get("position_short") or o.get("final_position") or o.get("deepen") or o.get("lens")
            if short:
                bits.append(f"한 줄 요약: {D._norm_ws(short)}")
            for key, label in (("reads", "해석"), ("concerns", "우려"), ("general", "일반지식")):
                txt = _listed(D, o.get(key))
                if txt:
                    bits.append(f"{label}: {D._norm_ws(txt)}")
            if i == n and n > 1:
                bits.append(f"입장: {D._stance_label(o, undecided)}")
            if bits:
                key = f"{dr(i)}R · {o.get('persona')}"
                rows.append((key, f"[{key}] " + " / ".join(bits)))     # 머리를 줄 안에 둔다 — 줄일 때 머리째 센다(_fit_rows 는 앞을 남긴다)
    by_seat = {o.get("persona"): o for o in last or [] if isinstance(o, dict)}
    dissent = []
    for p in personas or []:
        o = by_seat.get(p.get("key"))
        if o is None:
            dissent.append(f"[{p.get('key')}] 미표명 — 마지막 라운드에 응답하지 못했다")
            continue
        stance = D._stance_label(o, undecided)
        if stance != "동의":
            pos = o.get("final_position") or o.get("position_short") or ""
            dissent.append(f"[{p.get('key')}] {stance} — {D._norm_ws(pos)}".rstrip(" —"))
    ev = []
    for i, e in enumerate(evidence or [], start=1):
        if not isinstance(e, dict):
            continue
        meta = (f" · {e['tool']}" if e.get("tool") else "") + (f"({str(e['args'])[:_ARGS_MAX]})" if e.get("args") else "")
        ev.append(f"· [e:{i}{'|' + str(e['key']) if e.get('key') else ''}] {e.get('source') or '챗'}{meta}")
    seen = set()
    for r, seat, tool, args, _out in pool or []:
        sig = (tool, str(args))
        if sig in seen:
            continue
        seen.add(sig)
        ev.append(f"· 조회 {dr(r)}R {seat} · {tool}({str(args)[:_ARGS_MAX]})")
    return {"question": str(question or "").strip(), "decision": core.strip(), "positions": rows,
            "dissent": "\n".join(dissent), "evidence": "\n".join(ev)}


def prompt(D, path: dict, p: dict) -> tuple[str, list]:
    """(사람 메시지, 줄인 칸 설명 목록) — 그 모델의 창에 맞춘다. 줄였으면 목록이 빈 목록이 아니다."""
    empty = PROMPT.format(question="", decision="", positions="", dissent="", evidence="")
    room = _room(D, path, len(SYSTEM) + len(empty))
    rows = p["positions"]
    pos_txt = "\n".join(t for _k, t in rows)
    sizes = {"question": len(p["question"]), "decision": len(p["decision"]), "positions": len(pos_txt),
             "dissent": len(p["dissent"]), "evidence": len(p["evidence"])}
    caps = _alloc(sizes, room)
    cut = []
    got = {}
    for k in ("question", "decision", "dissent", "evidence"):
        got[k] = D._cut_mark(p[k], caps[k]) if sizes[k] > caps[k] else p[k]
        if sizes[k] > caps[k]:
            cut.append(f"{_LABEL[k]} {sizes[k]:,}자 중 앞 {caps[k]:,}자")
    if sizes["positions"] > caps["positions"]:
        # 줄마다 같은 몫(짧은 줄이 남긴 몫은 긴 줄에) — 줄바꿈 · 줄인 표식(…[N자 중 앞 M자]) 몫을 먼저 떼고, 바닥은 몫을 넘지 않게(좌석이 아주
        # 많아도 칸 몫 안)
        budget = max(1, caps["positions"] - _ROW_MARK * len(rows))
        fitted, share = D._fit_rows(rows, budget, floor=min(_SEAT_FLOOR, budget // max(1, len(rows))))
        got["positions"] = "\n".join(t for _k, t in fitted)
        cut.append(f"{_LABEL['positions']} {sizes['positions']:,}자를 줄마다 {share:,}자까지")
    else:
        got["positions"] = pos_txt
    human = PROMPT.format(**{k: (v or "(없음)") for k, v in got.items()})
    return human, cut


def section(text: str, model: str) -> str:
    """결정문 끝에 붙는 절 — 쉬운 설명과 같은 꼴(구분선 뒤 머리 한 줄)."""
    return f"\n\n---\n\n{HEAD} — {model} · {TAIL}\n{text}"


async def run(path: dict, *, question: str, decision: str, plain: str, rounds: list, personas: list, last: list,
              evidence, pool, undecided: bool, dr, out: dict):
    """해설을 짓는다 — SSE 조각을 낸다. 지었으면 out 에 decision(절을 붙인 결정문) · text · model · by 를 채운다. 못 지었으면 out 을 비워 두고
    결정문은 그대로다(쉬운 설명과 같다 — 경고 commentary_skipped). Claude 가 실패하면 이 심의의 LLM 으로 한 번 더 짓는다(경고 commentary_claude_failed)."""
    import deliberation as D  # noqa: PLC0415 — 엔진이 이 모듈을 들인다(늦게 읽어 서로 물지 않는다)

    yield D._sse("status", {"step": "의장 해설 — 배경지식을 덧붙여 결론까지의 논리를 설명", "tool": None})
    p = parts(D, question=question, decision=decision, plain=plain, rounds=rounds, personas=personas, last=last,
              evidence=evidence, pool=pool, undecided=undecided, dr=dr)
    tries = [path] + ([path["fallback"]] if path.get("fallback") else [])
    for i, t in enumerate(tries):
        human, cut = prompt(D, t, p)
        if cut:
            # 좁은 창에서만 난다(넓은 창은 다 읽는다). 결정문 · 발언 자체는 줄이지 않았다 — 해설의 입력이다.
            yield D._delib("evidence", source="의장 해설 입력 상한 초과", included=False, notice=True,
                           text=f"의장 해설({t['model']})은 " + " · ".join(cut) + " 읽고 썼다 — 뒤쪽은 해설에 반영되지 않았을 수 있다"
                                "(결정문 · 발언 전문은 그대로다). 모델 창이 작아서다.")
        try:
            text = (await D._llm_text(t["llm"], SYSTEM, human)).strip()
            if not text:
                raise ValueError("빈 답이 왔다")
        except Exception as exc:  # noqa: BLE001 — 해설은 덧붙이는 것이다. 못 지어도 결정문은 그대로 간다
            if i + 1 < len(tries):
                why = f"{type(exc).__name__}: {str(exc)[:120]}"
                print(f"[deliberation] ⚠ 의장 해설을 Claude 로 짓지 못했다: {exc!r}")
                yield D._sse("status", {"step": f"⚠ 의장 해설을 Claude 로 짓지 못했다 — {why} · 이 심의의 LLM 으로 짓는다", "tool": None})
                yield D._sse("warning", {"code": "commentary_claude_failed",
                                         "message": f"의장 해설을 Claude({t['model']})로 짓지 못했다 — {why}. 이 심의의 LLM "
                                                    f"({tries[i + 1]['model']})으로 지었다."})
                continue
            for c in D._skip_notice("commentary_skipped", "의장 해설을 만들지 못했다", exc=exc, llm=t["llm"],
                                    after="결정문은 그대로입니다."):
                yield c
            return
        out.update(text=text, model=t["model"], by=t["by"], decision=decision + section(text, t["model"]))
        # 별도 사건으로도 낸다 — 화면이 결정문과 나뉜 카드(접힘)로 그리고, 잡 원장 · 포털 서버 사본이 칸으로 남긴다.
        yield D._delib("commentary", text=text, model=t["model"], by=t["by"])
        return
