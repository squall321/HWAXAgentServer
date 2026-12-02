# 시험이 실 잡 원장·비우기 깃발에 쓰지 못하게 세 경로(DELIB_JOB_DIR·DRAIN_STATE_PATH·전문가 고르기 기준선 박스 자리 SEAT_EVAL_DIR)를 시험 세션 내내 임시 디렉터리로 돌려 두고, 셸이 내보낸 외부 응답자 값(EXTERNAL_LLM_*) · 호출 추적 스위치(CALL_TRACE_URL) · 프롬프트 앞부분 고정 손잡이(CHAT_STABLE_PREFIX) · 다른 허브 id 막이 · 상태 기다림 손잡이(CHAT_XHUB_ID_GATE · CHAT_STATUS_WAIT_POLL_S · CHAT_STATUS_TOOLS) · 패널 표지 손잡이(CHAT_UI_HOST · UI_RESOURCE_MAX_BYTES) · PC 폴더 손잡이(CHAT_LOCAL_FOLDER) · 웹 챗의 Claude 손잡이(CLAUDE_CHAT_*) · 토큰 절감 2판 스위치(DELEGATE_ENABLED · DRAFT_ENABLED · TRANSFORM_ENABLED · RESULT_ASK_ENABLED) · 공용 GLM 관문 손잡이(LLM_GATE*) · PC 에이전트 GLM 길 한도(PC_LLM_*) · 목적 묶음 손잡이(CHAT_TOOL_PURPOSE 등)를 지우며, 챗 자기검증(CHAT_SELF_CHECK) · 심의 의장 해설(DELIB_COMMENTARY) · 상태 기다림(CHAT_STATUS_WAIT_MAX_S) · 확인 관문(CHAT_CONFIRM_GATE) · 심의의 일반 시각 지정석(DELIB_GENERALIST_SEAT)을 끈다, 형제 포털 리포의 코어 어휘표 · 운영자 정의(확인 관문 목록)는 시험마다 '없음' 으로 두며, 심의 MCP 의 앱 자리(mcp_server._APP)는 시험 끝에 시험 앞의 것으로 되돌린다, 심의 기본값 묶음(preset)의 박스 덧씌우기도 시험마다 '없음' 으로 둔다
"""시험마다 `delib_jobs.JOB_DIR` 을 임시 경로로 바꿔 끼우지만 그건 **시험이 끝나면 풀린다.**

끝난 뒤에 도는 뒷정리가 하나라도 있으면(버려진 심의 태스크의 finally 가 그렇다) 그 기록은 모듈의 기본
경로에 쓰인다. 기본 경로는 실 원장(/data 쪽 delib-jobs)이라, 시험 기록이 운영 중인 서버의 심의 목록에 뜬다 —
2026-10-07 에 실제로 한 건이 그렇게 쓰였다(대기열 시험이 깨진 채로 끝났을 때).

모듈이 읽는 기본 경로 자체를 임시 디렉터리로 돌려 두면, 바꿔 끼운 것이 풀린 뒤에도 실 원장에는 닿지 않는다.
"""
import atexit
import os
import shutil
import sys
import tempfile
from collections import OrderedDict

import pytest

_JOB_DIR = tempfile.mkdtemp(prefix="hwax-delib-jobs-test-")
os.environ["DELIB_JOB_DIR"] = _JOB_DIR      # delib_jobs 가 import 될 때 읽는다 — 시험 모듈보다 먼저 돈다
atexit.register(shutil.rmtree, _JOB_DIR, ignore_errors=True)

# 비우기 깃발(review_gate.DrainState)도 같은 까닭으로 돌린다. 기본 경로는 <ARTIFACT_DIR>/review-drain.json 이고 ARTIFACT_DIR 의
# 기본값은 실 /data 를 가리키는 심링크다 — 시험이 세운 깃발이 떠 있는 서버의 카드 대조를 멈추면 안 된다(읽기도 실 깃발에 흔들린다).
_DRAIN_DIR = tempfile.mkdtemp(prefix="hwax-drain-test-")
os.environ["DRAIN_STATE_PATH"] = os.path.join(_DRAIN_DIR, "review-drain.json")
atexit.register(shutil.rmtree, _DRAIN_DIR, ignore_errors=True)

# 전문가 고르기 기준선의 박스 자리(seat-eval/ — 평가 기록 · 실사용 질문 · 그림자 기록, HWAXPortal docs/request-1029 design-e5)도 같은 까닭으로 돌린다.
# 기본은 잡 원장의 형제라, 위 임시 원장의 형제(/tmp/seat-eval)가 되어 시험 세션끼리 섞인다. 실사용 질문 모으기 · 그림자 기록의 셸 값도 지운다 —
# 모으기를 켠 셸에서 돌리면 챗 턴 시험의 발화가 쌓인다. 켜는 시험은 제 손으로 켠다(tests/test_seat_questions.py · tests/test_persona_links.py).
_SEAT_DIR = tempfile.mkdtemp(prefix="hwax-seat-eval-test-")
os.environ["SEAT_EVAL_DIR"] = _SEAT_DIR
atexit.register(shutil.rmtree, _SEAT_DIR, ignore_errors=True)
# 사람별 LLM 토큰의 자리(usage_tokens — HWAXPortal docs/ops-dashboard OD-53)도 같은 까닭으로 돌린다. 기본은 잡 원장의 형제 usage/ 라, 위 임시 원장의
# 형제(/tmp/usage)가 되어 시험 세션끼리 섞인다 — 시험의 LLM 호출 셈이 이 박스의 실 자리에 쌓이지 않게. 흘려 받는 호출의 사용량 요청 손잡이도 지운다.
_USAGE_DIR = tempfile.mkdtemp(prefix="hwax-usage-tokens-test-")
os.environ["USAGE_TOKENS_DIR"] = _USAGE_DIR
atexit.register(shutil.rmtree, _USAGE_DIR, ignore_errors=True)
os.environ.pop("LLM_STREAM_USAGE", None)
# SEAT_ONTO(좌석 추천의 온톨로지 신호 — HWAXPortal docs/expert-ontology 6.4)도 같다 — 켠 셸에서 돌리면 추천 인자가 달라진다.
for _k in ("SEAT_QUESTIONS_COLLECT", "SEAT_QUESTIONS_DAYS", "SEAT_QUESTIONS_LABELERS", "PERSONA_SHADOW_LOG", "SEAT_ONTO"):
    os.environ.pop(_k, None)

# 셸이 내보낸 외부 응답자 값(EXTERNAL_LLM_ENABLED 와 그 손잡이)을 지운다 — 스위치를 켠 셸에서 돌리면 import 때 과제 도구가 등록되고 꺼진
# 서버를 전제한 시험이 붉어지고 전체 시험이 끝나지 않았다(검토 2라운드). 켜야 하는 시험은 제 손으로 켠다(monkeypatch).
# EXTERNAL_LLM_CONTRACT_UPDATE 는 서버 설정이 아니라 계약 예제를 다시 뜨라는 시험 손잡이라 남긴다.
for _k in [k for k in os.environ if k.startswith("EXTERNAL_LLM_") and k != "EXTERNAL_LLM_CONTRACT_UPDATE"]:
    del os.environ[_k]

# 호출 추적 스위치(CALL_TRACE_URL)도 같은 까닭으로 지운다 — 켠 셸에서 돌리면 시험의 LLM·도구 호출 기록이 그 셸이 가리키는 Phoenix 로 간다.
# 켜야 하는 시험은 제 손으로 켠다(tests/test_call_trace.py).
os.environ.pop("CALL_TRACE_URL", None)

# 프롬프트 앞부분 고정 손잡이(CHAT_STABLE_PREFIX)도 같은 까닭으로 지운다 — app 이 import 때 한 번 읽는 값이라, 박스 우회 값(=0, HWAXPortal
# docs/request_261030.md OB-91)을 내보낸 셸에서 돌리면 기본 꼴(안내는 사람 발화 머리)을 보는 W-3 · HA-26 시험이 붉어진다. 끈 꼴을 보는 시험은
# 제 손으로 app._STABLE_PREFIX 를 바꾼다(tests/test_request_1029.py).
os.environ.pop("CHAT_STABLE_PREFIX", None)

# 챗 자기검증(CHAT_SELF_CHECK — 기본 켬)은 시험에서 끈다 — 챗 턴 시험들이 LLM 호출 수 · 흘린 글을 그대로 센다. 검증을 보는 시험은 제 손으로
# 켠다(tests/test_chat_self_check.py · HWAXPortal docs/chat-self-check).
os.environ["CHAT_SELF_CHECK"] = "0"

# 심의 의장 해설(DELIB_COMMENTARY — 기본 auto, HWAXPortal docs/delib-breadth W3)도 시험에서 끈다 — 켜 두면 결정문 뒤에 LLM 호출이 하나 더 붙어,
# 심의 시험들이 세는 LLM 호출 수 · 사건 차례 · 결정문 글이 바뀐다. 해설을 보는 시험은 제 손으로 켠다(tests/test_delib_commentary.py). 요청마다 읽는
# 값이라 monkeypatch.setenv 로 바꾼다.
os.environ["DELIB_COMMENTARY"] = "off"

# 챗 상태 기다림(CHAT_STATUS_WAIT_MAX_S — 기본 600초)도 시험에서 끈다 — 켜 두면 상태 도구가 '도는 중' 을 준 턴 시험이 10초씩 자고, 되풀이 꼬리 ·
# 반복 경고를 보는 시험의 글이 바뀐다. status_wait 가 import 때 한 번 읽는 값이다. 기다림을 보는 시험은 제 손으로 켠다(모듈 속성 —
# tests/test_status_wait.py · HWAXPortal docs/request-1030 HA-28 · design-integration C-5).
os.environ["CHAT_STATUS_WAIT_MAX_S"] = "0"

# 확인 관문(CHAT_CONFIRM_GATE — 기본 켬, app 이 import 때 한 번 읽는다)도 같은 까닭으로 끈다 — 챗 턴 시험들이 잡 · 쓰기 꼴 도구 대역(run_job ·
# submit_job …)을 부르고 호출 수 · 흘린 글을 센다. 관문을 보는 시험은 제 손으로 켠다(app.CHAT_CONFIRM_GATE — tests/test_confirm_gate.py ·
# HWAXPortal docs/request-1030 design-integration C-5).
os.environ["CHAT_CONFIRM_GATE"] = "0"

# 심의의 일반 시각 지정석(DELIB_GENERALIST_SEAT — 기본 켬, deliberation 이 import 때 한 번 읽는다)도 같은 까닭으로 끈다 — 심의 시험들이 앉은 좌석 목록 ·
# LLM 호출 수 · 좌석 어림을 그대로 센다. 그 좌석을 보는 시험은 제 손으로 켠다(deliberation._GENERALIST — tests/test_delib_breadth_w2.py · HWAXPortal
# docs/delib-breadth W2b).
os.environ["DELIB_GENERALIST_SEAT"] = "0"

# 다른 허브 id 막이(CHAT_XHUB_ID_GATE — 기본 켬) · 상태 기다림의 간격과 더할 상태 도구(CHAT_STATUS_WAIT_POLL_S · CHAT_STATUS_TOOLS)는 지운다 —
# 셋 다 import 때 한 번 읽는 값이라 박스 값(우회 =0 · 덧붙인 도구 이름)을 내보낸 셸에서 돌리면 기본 꼴을 보는 시험이 흔들린다. 다른 허브 id 막이는
# 켠 채(기본) 둔다 — 허브를 건너는 호출만 막아 남의 턴 시험의 호출 수 · 글이 바뀌지 않는다. 켠 꼴 · 끈 꼴은 그 행 시험이 app._XHUB_GATE 로 고정한다
# (tests/test_request_1030_ha30.py · HWAXPortal docs/request-1030 design-integration C-5).
for _k in ("CHAT_XHUB_ID_GATE", "CHAT_STATUS_WAIT_POLL_S", "CHAT_STATUS_TOOLS"):
    os.environ.pop(_k, None)

# 패널 표지 손잡이(CHAT_UI_HOST · UI_RESOURCE_MAX_BYTES — ui_panels 가 import 때 한 번 읽는다)도 지운다 — 박스 우회 값(=0)을 내보낸 셸에서 돌리면
# 기본 꼴(표지를 따른다 · 256 KiB)을 보는 시험이 흔들린다. 끈 꼴은 그 시험이 ui_panels.ON 으로 고정한다(HWAXPortal docs/request-1027 HA-20).
for _k in ("CHAT_UI_HOST", "UI_RESOURCE_MAX_BYTES"):
    os.environ.pop(_k, None)

# PC 폴더 손잡이(CHAT_LOCAL_FOLDER — local_folder 가 import 때 한 번 읽는다)도 같은 까닭으로 지운다 — 박스 우회 값(=0)을 내보낸 셸에서 돌리면 기본 꼴
# (폴더 칸을 따른다)을 보는 시험이 흔들린다. 끈 꼴은 그 시험이 local_folder.ON 으로 고정한다(tests/test_local_folder.py · HWAXPortal docs/local-workspace).
os.environ.pop("CHAT_LOCAL_FOLDER", None)

# 웹 챗의 Claude 손잡이(CLAUDE_CHAT_* — 기동 때 읽는다)도 지운다 — 박스 .env 를 내보낸 셸에서 돌리면 기동 절차를 여는 시험이 Claude 를 켜고 그 박스의
# 키 파일을 읽는다. 켜는 시험은 제 손으로 켠다(가짜 키 파일 · 가짜 전송 — tests/test_chat_claude.py).
for _k in [k for k in os.environ if k.startswith("CLAUDE_CHAT_")]:
    del os.environ[_k]

# 토큰 절감 2판 스위치(DELEGATE_ENABLED · DRAFT_ENABLED · TRANSFORM_ENABLED · RESULT_ASK_ENABLED — offload 가 import 때 한 번 읽는다)와 위임 동시 상한도
# 지운다 — 켠 셸에서 돌리면 도구 · 창구가 등록되어 꺼진 서버를 전제한 시험(목록이 바이트까지 같다)이 흔들린다. 켜는 시험은 제 손으로 켠다
# (tests/test_offload.py — 새 FastMCP 에 _register_offload(on=…) · 원장에 register_kind).
for _k in ("DELEGATE_ENABLED", "DRAFT_ENABLED", "TRANSFORM_ENABLED", "RESULT_ASK_ENABLED", "DELEGATE_MAX_RUNNING"):
    os.environ.pop(_k, None)

# 공용 GLM 관문 손잡이(LLM_GATE 와 셋 — 기동 때 읽는다, HWAXPortal docs/token-saving TS-18)도 지운다 — 켠 셸에서 돌리면 LLM 콜백 목록을 맞대는 시험
# (tests/test_call_trace.py)이 흔들리고 한도가 걸리면 시험의 LLM 호출이 기다린다. 켜는 시험은 제 손으로 켠다(tests/test_llm_gate.py).
for _k in ("LLM_GATE", "LLM_GATE_TOTAL", "LLM_GATE_LIMITS", "LLM_GATE_WAIT_S"):
    os.environ.pop(_k, None)

# PC 에이전트 GLM 길의 한도 손잡이(PC_LLM_* — anthropic_compat 이 import 때 한 번 읽는다, HWAXPortal docs/local-workspace §3.3)도 지운다 — 박스 값을
# 내보낸 셸에서 돌리면 기본 한도(4 · 2 · 32768)를 전제한 시험이 흔들린다. 다른 한도를 보는 시험은 모듈 속성으로 고정한다(tests/test_anthropic_compat.py).
for _k in ("PC_LLM_MAX_INFLIGHT", "PC_LLM_PER_USER", "PC_LLM_MAX_TOKENS"):
    os.environ.pop(_k, None)

# 목적 묶음 손잡이(CHAT_TOOL_PURPOSE · CHAT_PURPOSE_BUDGET · DELIB_SEAT_PURPOSE · OFFLOAD_PURPOSE · ROUTINE_PURPOSE — import 때 한 번 읽는다)도 지운다 —
# 박스 값(on · 끔 · 다른 예산)을 내보낸 셸에서 돌리면 기본(그림자 — 묶음은 종전 그대로)을 전제한 시험이 흔들린다. 켜는 시험은 모듈 속성으로 고정한다
# (tests/test_purpose_budget.py · HWAXPortal docs/mcp-modernize M3).
for _k in ("CHAT_TOOL_PURPOSE", "CHAT_PURPOSE_BUDGET", "DELIB_SEAT_PURPOSE", "OFFLOAD_PURPOSE", "ROUTINE_PURPOSE"):
    os.environ.pop(_k, None)


@pytest.fixture(autouse=True)
def _no_core_vocab(monkeypatch, tmp_path):
    """코어 어휘표 격리 — 기본은 '없음'(코어 규칙 기본 글)이다. 형제 리포의 실제 표를 읽는 시험은 본문에서 app.CORE_VOCAB_PATH 를 다시 건다
    (tests/test_request_1029.py). 안 걸면 포털 리포의 표가 챗 시스템 프롬프트를 바꾸고, 모듈 상태라 앞 시험의 것이 뒤 시험에 남는다
    (HWAXPortal docs/request-1029 C-11). app 을 import 하지 않는 시험은 건드리지 않는다."""
    app_mod = sys.modules.get("app")
    if app_mod is not None and hasattr(app_mod, "CORE_VOCAB_PATH"):
        monkeypatch.setattr(app_mod, "CORE_VOCAB_PATH", tmp_path / "no-core-vocab.json")
        # 박스 덧씌우기도 늘 '없음' — 실제 표를 읽는 시험에도 박스의 core_vocab.local.json 이 끼어들지 않게 한다(E-7 ②)
        monkeypatch.setattr(app_mod, "CORE_VOCAB_LOCAL_PATH", tmp_path / "no-core-vocab.local.json")
        monkeypatch.setattr(app_mod, "_CORE_VOCAB", {"mtime": None, "data": None, "error": "없음", "overlay": None})


@pytest.fixture(autouse=True)
def _no_preset_overlay(monkeypatch, tmp_path):
    """심의 기본값 묶음(preset)의 박스 덧씌우기(delib_presets.local.json — gitignore) 격리 — 기본은 '없음'(추적 표만)이다. 덧씌우기를 보는 시험은
    본문에서 delib_presets.LOCAL_PATH 를 다시 건다(tests/test_dl05_presets.py · HWAXPortal docs/request-1117 DL-05). 읽은 표는 모듈 상태라 앞 시험의
    것이 뒤 시험에 남지 않게 비운다. delib_presets 를 import 하지 않는 시험은 건드리지 않는다."""
    mod = sys.modules.get("delib_presets")
    if mod is not None and hasattr(mod, "LOCAL_PATH"):
        monkeypatch.setattr(mod, "LOCAL_PATH", tmp_path / "no-delib-presets.local.json")
        monkeypatch.setattr(mod, "_CACHE", {"key": None, "presets": {}, "errors": [], "overlay": {"present": False}})


@pytest.fixture(autouse=True)
def _no_ra_formats(monkeypatch, tmp_path):
    """RA 템플릿 박스 파일(형제 포털 리포 infra/ra-formats.local.json) 격리 — 기본은 '없음'(종전 'deliberation' v1)이다. 안 걸면 등록을 마친
    박스에서 시험을 돌릴 때 초안 인자의 템플릿 id 가 달라져 종전 인자를 단언하는 시험이 박스마다 갈린다. 파일을 보는 시험은 ra_formats.PATH 를
    다시 건다(tests/test_ra_formats.py)."""
    import ra_formats as _rf

    monkeypatch.setattr(_rf, "PATH", tmp_path / "no-ra-formats.local.json")
    monkeypatch.setattr(_rf, "_STATE", {"key": "아직 읽지 않음", "map": {}, "error": None})


@pytest.fixture(autouse=True)
def _no_confirm_lists(monkeypatch, tmp_path):
    """확인 관문의 운영자 정의(형제 포털 리포 infra/personas/he-team.json) 격리 — 기본은 '없음'(잡 시작 바닥 목록만)이다. 목록을 보는 시험은 본문에서
    app.CONFIRM_LISTS_PATH 를 다시 건다(tests/test_confirm_gate.py). 안 걸면 포털 리포의 목록이 관문 판정을 바꾸고, 읽은 목록 · 카드 저장분은 모듈
    상태라 앞 시험의 것이 뒤 시험에 남는다(코어 어휘표 _no_core_vocab 와 같은 꼴 — HWAXPortal docs/request-1030 design-integration C-5)."""
    app_mod = sys.modules.get("app")
    if app_mod is not None and hasattr(app_mod, "CONFIRM_LISTS_PATH"):
        monkeypatch.setattr(app_mod, "CONFIRM_LISTS_PATH", tmp_path / "no-he-team.json")
        # 박스 덧씌우기도 '없음' — 실제 정의를 읽는 시험(형제 포털 리포)에도 이 박스의 he-team.local.json 이 끼어들지 않게(HWAXPortal docs/he-team-overlay)
        monkeypatch.setattr(app_mod, "CONFIRM_LISTS_LOCAL_PATH", tmp_path / "no-he-team.local.json")
        monkeypatch.setattr(app_mod, "_CONFIRM_LISTS", {"key": None, "writes": frozenset(), "confirm": frozenset(), "error": "없음",
                                                        "overlay": None})
        monkeypatch.setattr(app_mod, "_CONFIRM_PENDING", OrderedDict())


@pytest.fixture(autouse=True)
def _no_leaked_mcp_app(monkeypatch):
    """심의 MCP 의 앱 자리(mcp_server._APP) 격리 — 시험 끝에 시험 앞의 것으로 되돌린다. 기동 절차(app.lifespan)를 실제로 여는 시험(tests/
    test_llm_limits._boot 와 그 사본들 · 줄 · heartbeat 시험)과 재기동을 흉내 내는 시험은 mcp_server.bind 로 제 앱을 걸고 풀지 않는다(내려가는
    unbind 도 그대로 둔다). 모듈 상태라 뒤 시험의 진행 조회(quiet_ok_s)가 그 앱의 심의 LLM 을 읽었다 — DELIB_LLM_MAX_RETRIES 를 셈할 수 없을
    만큼 크게 건 기동 시험(tests/test_external_llm_review2_fixes) 뒤에서 deliberate_status 가 OverflowError 로 넘어져 파일 순서에 따라 붉었다
    (11-01). mcp_server 를 import 하지 않은 시험은 건드리지 않는다."""
    mod = sys.modules.get("mcp_server")
    if mod is not None and hasattr(mod, "_APP"):
        monkeypatch.setattr(mod, "_APP", mod._APP)
