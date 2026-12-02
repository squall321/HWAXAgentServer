# 심의를 MCP 도구로 열기 위한 잡 원장 — 심의는 수 분~수 시간이라 도구 호출 한 번으로 못 끝낸다.
"""심의 잡 원장 — start / status / result 3단으로 나눈 비동기 실행기.

**왜 필요한가.** 게이트웨이에 붙는 MCP 클라이언트(Claude Desktop·Claude Code·사내 챗)에서
심의를 시작할 방법이 없었다. 심의 엔진은 두 곳에 있는데 둘 다 MCP 로 안 보인다 —
`infra/pipeline/*.js` 는 Claude Code 의 Workflow 런타임 전용이고, 이 리포의 파이썬 엔진은
`POST /chat` 에 슬래시 트리거를 넣어야만 열린다. 그래서 MCP 클라이언트가 "심의" 를 찾으면
이름에 '심의' 가 든 유일한 도구군(발표자료 생성기)으로 수렴했다.

**왜 3단인가.** MCP 도구 호출은 동기 요청-응답이고 클라이언트 타임아웃이 보통 수십 초다.
심의는 라운드마다 좌석 수만큼 LLM 을 돌려 5분에서 수 시간이 걸린다. 한 호출로 끝내려 하면
반드시 타임아웃으로 끊기고, 그때 심의는 이미 GPU 를 쓰고 있다. 그래서 시작과 회수를 나눈다.

**본체는 건드리지 않는다.** `run_deliberation` 계열 async generator 를 그대로 구동하고
SSE 청크를 파싱해 진행 상태만 기록한다. 웹(SSE) 경로의 코드 경로는 변경이 없다.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import math
import os
import re
import signal
import threading
import time
import uuid
from urllib.parse import unquote
from pathlib import Path

import call_trace
import usage_tokens
import delib_resume
import review_gate

log = logging.getLogger("agent.delib_jobs")


def _env_int(name: str, default: int) -> int:
    """정수 설정을 읽는다 — 숫자가 아니면 경고하고 기본값이다(deliberation._env_int 와 같은 규칙).

    여기서 예외를 올리면 `import mcp_server` 가 죽고, app.py 는 경고 한 줄만 남긴 채 /mcp 없이 뜬다 —
    서버는 살아 있는데 게이트웨이에서 deliberate_* 가 전부 사라진다. env 키트의 줄을 줄 끝 설명째 옮겨
    적으면 그 값이 된다(start.sh 는 `#` 뒤를 떼지 않는다). 엔진 것을 가져다 쓰지 않는 까닭 — 이 모듈은
    deliberation 을 늦게 import 한다(start 의 주석)."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning("env %s=%r 정수 파싱 실패 — 기본값 %d 로 읽는다", name, raw[:60], default)
        return default

# 잡 산출물은 artifacts 와 같은 뿌리에 둔다(이관 시 함께 움직이도록 — ARTIFACT_DIR 이 /data 를 가리키면 여기도 따라간다).
_ART = os.environ.get("ARTIFACT_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "artifacts"))
# ⚠ realpath 로 먼저 푼다 — 리포의 artifacts 는 /data 로 가는 심링크라, 그냥 dirname 하면
# 원장만 홈 디스크에 남아 /data 이관·백업 대상에서 빠진다.
JOB_DIR = Path(os.environ.get(
    "DELIB_JOB_DIR", os.path.join(os.path.dirname(os.path.realpath(_ART).rstrip("/")), "delib-jobs")))

# 동시 실행 상한 — 심의 하나가 좌석 수만큼 LLM 을 물고 있어서, 무제한이면 vLLM 큐가 잠긴다.
# 0 이하는 기본값으로 읽는다 — `int("0" or 2)` 는 0 이라, 0 을 넣은 박스는 모든 시작이 '상한 0건' 에
# 걸렸다(빈 값만 기본값으로 가고 "0" 은 문자열이라 참이다). 사용자별 상한의 0 과 같은 뜻으로 맞춘다.
MAX_RUNNING = _env_int("DELIB_JOB_MAX_RUNNING", 2)
if MAX_RUNNING < 1:
    log.warning("env DELIB_JOB_MAX_RUNNING=%d 는 1 미만 — 기본값 2 로 읽는다", MAX_RUNNING)
    MAX_RUNNING = 2
# 사용자별 상한 — 한 사람이 전역 자리를 다 차지하지 못하게 한다. **기본은 전역 상한과 같다**(비우거나
# 0 이면 전역을 따른다 = 따로 걸리지 않는다). 전역 2 는 LLM 큐 보호선이고 용량은 여기서 잴 수 없어
# 기본 동작을 바꾸지 않는다 — 운영이 전역을 올리고 이 값을 낮춰 쓴다(예: 6 · 2). 자리가 없으면
# 줄을 세운다(아래 QUEUE_MAX).
_PER_USER = _env_int("DELIB_JOB_MAX_RUNNING_PER_USER", 0)
MAX_RUNNING_PER_USER = _PER_USER if _PER_USER > 0 else MAX_RUNNING
# 대기열 길이 — 자리가 없으면 거절하지 않고 줄을 세우고, 자리가 나면 스스로 시작한다. **0 이면 종전처럼
# 거절한다.** 종전엔 상한에 걸리면 거절뿐이라, 패널 14개를 돌리려는 사람이 빈 자리를 지켜보다 하나씩
# 다시 불러야 했다(S26U 피드백 1-9 ③). 줄은 먼저 선 순서로 빠지되, 제 사용자별 상한에 걸린 잡은
# 건너뛴다(_pump) — 한 사람이 줄 맨 앞을 차지해도 다른 사람은 간다. 다만 사용자별 상한이 전역과 같은
# 기본값에서는 건너뛸 일이 없어 한 사람의 잡 여럿이 줄을 통째로 차지할 수 있다 — 그게 싫으면 사용자별
# 상한을 전역보다 낮춘다.
QUEUE_MAX = max(0, _env_int("DELIB_JOB_QUEUE_MAX", 20))
# 도는 GLM 잡의 좌석 합 상한(HWAXPortal docs/delib-ops R4' · DO-D16) — 0 이면 끔(종전 — 잡 수만 센다). 위 셋은 **잡 수**를 세서 3석 심의도 20석
# 심의도 1건이다. 한 심의는 단계마다 좌석 수만큼 LLM 호출을 한꺼번에 내니(한도 6 에 20석 여섯이면 120개), LLM 서버가 받는 수를 묶으려면 좌석을
# 센다. 좌석이 앉기 전(자동 발굴 · 줄 선 잡)은 어림이다(_seats_est). 혼자면 상한보다 커도 돈다 — 아니면 그 잡은 영영 못 뜬다.
MAX_SEATS_RUNNING = max(0, _env_int("DELIB_JOB_MAX_SEATS_RUNNING", 0))

# 동시 한도 덮개(HWAXPortal docs/delib-ops R4) — 박스 파일(<잡 원장>/state/limits.json)이 위 셋(env 값) 위에 덮인다. **판정 때마다** 읽어(수십
# 바이트다) 재기동 없이 바뀐다. 쓰는 길은 루프백 POST /limits(app — /drain 과 같은 신뢰)이고 사람이 파일을 고쳐도 된다.
# 종전엔 셋이 import 때 한 번 읽는 상수라 한도 하나를 바꾸는 데 재기동이 들었고, 재기동은 도는 잡과 줄 선 잡을 닫았다(10-22 새벽 반나절).
# 내리면 도는 잡은 그대로 두고 새 시작만 줄인다. 깨진 파일은 읽지 않고(env 값으로 돈다) 사유를 limits() 에 싣는다(/health). 위 셋은 env 층으로
# 그대로 둔다 — 시험이 그 이름을 바꿔 끼운다.
_LIMIT_KEYS = ("max_running", "max_running_per_user", "queue_max", "max_seats_running")
# max_running_per_user 0 = 전역을 따른다 · max_seats_running 0 = 좌석 합 상한 없음
_LIMIT_LO = {"max_running": 1, "max_running_per_user": 0, "queue_max": 0, "max_seats_running": 0}
_LIMIT_HI = 1000          # 손잡이 하나의 위쪽 — 오타(60000)가 LLM 을 통째로 묶지 않게
_lim_cache: dict = {}

# 새 심의 멈춤(HWAXPortal docs/delib-ops R1) — 카드 대조 비우기 깃발(review_gate.DrainState)과 같은 규칙(수명 상한 6시간 · 주인 by · 사람의
# 고정 hold · 원자적 쓰기)의 **따로 된 파일**(<잡 원장>/state/delib-pause.json · scope delib). 켜져 있으면 새 잡(시작 · 이어하기)을 받지 않고
# 줄 선 잡도 띄우지 않는다(잡아 두고 재기동 — 줄은 시작 인자 파일로 재기동을 넘긴다, R2). 도는 잡은 끝까지 간다. 쓰는 길은 루프백
# POST /drain {scope: "delib"}(app). 종전엔 이 스위치가 없어 운영이 '아무도 안 거는 때' 를 기다렸고, 그 사이 줄 선 잡이 빈자리에 들어갔다(10-22).
PAUSE_HOLD_RETRY_S = 600      # 사람이 고정한 멈춤(끝 시각 없음)의 '약 N분 뒤' — 풀 때를 모르니 10분 뒤 다시 보라고 한다
_PAUSE: dict = {}
# 줄을 다시 보는 간격(초) — 멈춤이 수명으로 풀리거나 사람이 한도 덮개를 손으로 고친 것을 이만큼 안에 따라간다. 종전엔 줄은 잡이 끝날 때만
# 움직였다(그때뿐이라 바깥 사정이 바뀌어도 다음 잡이 끝날 때까지 그대로였다).
PUMP_TICK_S = 15.0
_TICKER = None
# 시작 인자 파일(R2 · R3) — 잡마다 시작 인자 전부(근거 본문 · 좌석 · 사람 의견 · 손잡이 · 신원 — **토큰 없음**)를 <잡 원장>/args/<id>.json(0600)에
# 적는다. 재기동 정리가 줄 선 잡을 같은 차례로 다시 세우고(reap_orphans), 재기동으로 끊긴 잡의 이어하기가 처음 인자를 그대로 쓴다. 끝나면
# 지운다(끊긴 잡만 남긴다 — 이어 돌리면 지운다). 끊긴 잡의 것도 ARGS_KEEP_S 가 지나면 재기동 정리가 지운다(근거 본문이 남지 않게).
_ARGS_DIR = "args"
ARGS_KEEP_S = 7 * 86400
# 진행 일지(HWAXPortal docs/request-1027/design-ha09-ha20.md HA-09 S0) — 도는 잡의 사건을 <잡 원장>/journal/<id>.jsonl(폴더 0700 · 파일 0600)에
# 한 줄씩 덧붙인다. 원장은 띄울 때와 끝날 때만 쓰는데, 재기동(TERM)은 uvicorn 0.49 가 정상 종료를 마친 뒤 같은 신호를 다시 올려 잡 태스크의
# finally(원장 쓰기)가 돌 틈이 없고 KILL · 메모리 고갈은 아무것도 돌지 않는다 — 끊긴 잡의 원장은 늘 띄울 때 모양(stage start · 턴 0)이었고,
# 끝난 라운드 뒤부터 잇는 길(R3)과 끝난 단 건너뛰기(체크포인트)가 실제 재기동에서는 걸리지 않고 처음부터 돌았다. 줄은 os.write 로 곧바로
# 커널에 넘긴다(프로세스가 죽어도 남는다 — 전원이 나갈 때만 마지막 묶음을 잃는다). 재기동 정리(reap_orphans)가 원장 위에 같은 _apply 를
# 다시 돌려 접는다 — 접은 원장은 죽기 직전의 메모리와 같다. 토큰은 없다(사건에 토큰이 실리지 않는다 — 시작 인자 파일과 같은 규칙). 끝(done ·
# error · cancelled)이면 원장을 쓴 다음 지우고, 끊긴 잡의 것은 시작 인자 파일과 같이 이어 돌릴 때까지 · ARGS_KEEP_S 동안 둔다(_drop_args).
_JOURNAL_DIR = "journal"
JOURNAL_V = 1                 # 일지 꼴 번호 — 머리 줄과 다르면 접지 않는다
JOURNAL_MAX_BYTES = max(1, _env_int("DELIB_JOURNAL_MAX_MB", 64)) * 1024 * 1024
_JOURNAL_EVENTS = ("status", "delib", "warning", "error", "result")       # _apply 가 읽는 사건 — 토큰 조각 · ping · done 은 적지 않는다
_JOURNAL_SYNC = ("stage", "personas", "checkpoint", "decision", "outcome")  # 이 delib 사건 뒤에는 fsync — 라운드 · 단 · 결정문 · 보고서 경계
# 내려갈 때(lifespan 종료 — mcp_server.unbind) 도는 잡이 접히기를 기다리는 상한(초). 취소된 잡의 finally 가 interrupted 와 원장을 쓴다.
# start.sh 의 uvicorn 정상 종료 상한(AGENT_GRACEFUL_S) 뒤에 오므로 둘의 합이 TERM 뒤 KILL 까지(AGENT_STOP_GRACE_S)보다 작아야 한다.
SHUTDOWN_WAIT_S = 1.0
_REQUEUED = 0                 # 이번 기동에서 다시 세운 줄 선 잡 수(/health.delib_requeued — update-all 이 재기동 뒤 찍는다, O2)
_FOLDED = 0                   # 이번 기동의 재기동 정리가 진행 일지를 접은 잡 수(/health.delib_folded — HA-09 S1 A5.5)
_JOURNAL_ERRORS = 0           # 기동 뒤 진행 일지 · 재개 자료를 쓰다 실패한 수(/health.delib_journal.errors)
_JOURNALS: dict = {}          # 도는 잡의 진행 일지(잡 id → _Journal) — 내려갈 때 늦게 접히는 잡의 재개 요약을 여기서 읽는다(shutdown)
INTERRUPTED_MSG = ("서버 재기동으로 중단됨 — deliberate_continue(previous_job_id=이 잡) 한 번으로 끝난 라운드 뒤부터 남은 라운드만 이어 돈다"
                   "(사람 의견은 비워도 된다 · 처음 인자를 그대로 쓴다). 처음부터 다시 시작하려면 deliberate_start")
# 재개 자료(일지의 e:* 줄 — HA-09 S1 · S2 · S3 · S4)가 있는 잡의 안내 — 주인이 바꾼 값 없이 이으면 같은 잡이 끊긴 라운드의 이미 말한 좌석 뒤부터
# 그대로 돌고, 결정문 뒤에서 끊겼으면 끝난 단계(의장 · 보고서 · 위키)를 다시 하지 않는다(A5.4 · A5.3 넷째). 다단 심의 · 시험 설계는 끊긴 단 안에서
# 잇는다(A5.3 끝).
INTERRUPTED_MSG_EXACT = ("서버 재기동으로 중단됨 — deliberate_continue(previous_job_id=이 잡) 한 번으로 같은 잡에서 이어 돈다 — 끊기기 전에 끝난 "
                         "라운드는 좌석 · 근거 · 지식카드 · 발언을 다시 부르지 않고 되살리고, 끊긴 라운드는 이미 말한 좌석을 다시 부르지 않고 "
                         "나머지 좌석만 불러 원래 라운드 구조(심화 · 수렴) 그대로 잇는다. 의장 결정문 · 보고서 · 위키도 끊기기 전에 끝난 것은 다시 "
                         "하지 않는다(저장 도중 끊긴 보고서만 경고와 함께 새로 저장한다). 다단 심의 · 시험 설계는 끝난 단과 단 밖의 조회(좌석 전환 · "
                         "사내 자산 · 물성 근거 현황)도 다시 하지 않고 끊긴 단 안에서 잇는다. 주인이 사람 의견 · 손잡이를 바꾸지 않고 이을 때다 — 아니면 "
                         "끝난 라운드 뒤부터 요약으로 잇는다. 처음부터 다시 시작하려면 deliberate_start")
# 외부 응답자 심의(delib_opts.llm=external)의 자리 — 판단 호출이 전부 잡 주인의 Claude Code 워크플로로 가서 이 서버의 LLM 을 물지
# 않는다. 사람 속도의 워커를 기다리는 그 잡이 전역 자리(MAX_RUNNING)를 쥐면 남의 GLM 심의가 그 몇 시간 동안 줄에 묶였다(X-D6).
# 그래서 전역 상한·사용자별 상한(GLM 몫)에 세지 않고 주인(과제를 받는 사람)마다 이만큼만 돌린다 — 나머지는 줄에서 그 주인의 것이
# 끝나기를 기다린다. 도는 수(running_count — /health 의 delib_active·재기동 미룸)에는 그대로 든다(재기동하면 끊긴다).
EXTERNAL_PER_OWNER = 1
# 메모리 원장 보존 개수(파일은 지우지 않는다 — 결과 회수는 파일에서도 된다).
KEEP_IN_MEM = 200
# 좌석 발언 전사 보존 상한(턴 수). 넘으면 이후 발언은 버리고 그 사실을 한 줄 남긴다.
TURN_MAX = _env_int("DELIB_JOB_TURN_MAX", 400)
# 좌석에 주지 않은 근거(화면의 included=False 카드) 보존 상한 — 건수와 건당 글자. 이름을
# excluded 로 짓지 않는다 — 리스크 앱에서 그 말은 '사람이 뺀 근거' 다. 좌석별 자유 조회 실패 카드는
# 좌석 × 라운드로 불어나므로 막아 둔다. **먼저 온 것**을 남긴다 — 사전 근거의 드롭은 라운드가
# 돌기 전에 오고, 그게 호출자가 가장 먼저 알아야 하는 것이다.
# 그리고 **맨 나중에 온 것**도 조금 남긴다(OMITTED_TAIL). 먼저 온 것만 남기면 심의 맨 끝에 오는 알림
# (의장 전사 상한 초과)이 늘 빠진다 — 실패 카드가 자리를 다 채우는 큰 패널이 바로 의장 전사도 줄어드는
# 패널이라 둘은 같이 난다. 머리 30건은 그대로 두고, 그 뒤로는 마지막 몇 건만 굴리며 사이에서 빠진 수를 적는다.
OMITTED_MAX = 30
OMITTED_TAIL = 5
OMITTED_TEXT_MAX = 400

# ── 심의 메뉴 — 포털 웹의 정본 택소노미를 그대로 옮긴다 ──────────────────────────────
# 정본: HWAXPortal/frontend/src/components/chat/delibTaxonomy.ts (JOBS + JOB_ROUTING)
#   · 웹은 Job 을 골라 트리거 문자열 + delib_opts.chair_template 로 보낸다. 여기서도 같은 조합을 만든다.
#   · engine 은 어느 run_* 진입 함수로 가는지. chair 는 delib_opts.chair_template 값(없으면 서버가 세운다).
#   · 이 표가 웹과 어긋나면 같은 이름의 심의가 경로마다 다른 산출을 낸다 — 바꿀 땐 delibTaxonomy.ts 와 함께.
JOBS: dict[str, dict] = {
    "diagnosis": {
        "engine": "general", "chair": "diagnosis", "group": "판단", "label": "원인 규명",
        "what": "증거 위에서 지배원인을 좁힌다(FTA↔FMEA). 조치가 아니라 원인·cut set·미지영역까지가 산출.",
        "input": "불량 현상",
    },
    "option-select": {
        "engine": "general", "chair": "option-select", "group": "판단", "label": "안 선택",
        "what": "기준·가중을 먼저 합의하고 Pugh 2라운드로 고른다. 뒤집힘 임계까지 낸다.",
        "input": "비교할 안들과 결정 문제",
    },
    "credibility": {
        "engine": "general", "chair": "credibility", "group": "판단", "label": "신뢰 판정",
        "what": "NASA-7009 축별로 신뢰도를 채점하고 red-team 지정석이 결론을 깨본다. go/no-go 판정.",
        "input": "판정할 해석·결정",
    },
    "sim-plan": {
        "engine": "sim", "chair": None, "group": "계획", "label": "해석 설계",
        "what": "2단 심의. 메커니즘을 먼저 좁히고 그 위에서 CAE 좌석이 해석 계획서와 sim_spec 을 쓴다.",
        "input": "계산으로 풀 현상",
    },
    "test-plan": {
        "engine": "test-plan", "chair": None, "group": "계획", "label": "시험 설계",
        "what": "계측·CAE·프로그램 전문가가 고정 착석해 무엇을 먼저 측정할지 정한다. 시험 계획서·상관 계약.",
        "input": "확보하려는 물성·성능",
    },
    "build-plan": {
        "engine": "sim", "chair": None, "opts": {"build_plan": 1}, "group": "계획", "label": "구축 계획",
        "what": "메커니즘→해석 계획을 거쳐 반복 파라메트릭 모듈 구축 계획서까지 3단. P1~P4 게이트.",
        "input": "반복해서 돌릴 해석",
    },
    "risk-review": {
        "engine": "general", "chair": "risk-review", "group": "판단", "label": "리스크 심사",
        "what": "설계 변경·스냅샷의 위험을 도출하고 기준선 옹호 지정석과 겨뤄 판정한다. "
                "원장 연동 없이 단발로 도는 심사이고, 원장에 넣으려면 risk_submit_panel_result 를 이어 부른다.",
        "input": "심사할 설계 변경·해석 결과",
    },
    # 봉인 리스크 심사 — 소급 검증용. 웹 메뉴(delibTaxonomy.ts)에는 없다(MCP 전용).
    # 무엇을 닫는지는 여기 늘어놓지 않는다 — 엔진이 쥔다(deliberation._SEALED_CLOSE). 손잡이를 이 표에
    # 복제해 두면 엔진에 유입 경로가 하나 늘 때 이 표만 낡고, 봉인이라고 적힌 심의에 그 길이 열린다.
    "risk-review-sealed": {
        "engine": "general", "chair": "risk-review", "opts": {"sealed": 1},
        "group": "판단", "label": "리스크 심사(봉인)",
        "what": "소급 검증용 리스크 심사 — '사람이 찾기 전에, 그때 있던 자료만으로 심사가 찾았겠는가'. "
                "호출자가 준 자료(화두·evidence·human_note)만으로 돈다. 엔진이 심의 도중 바깥에서 자료를 "
                "가져오는 길을 한꺼번에 닫고 호출자가 다시 열 수 없으며, 봉인 사실과 닫은 경로가 잡 기록과 "
                "결정문 머리에 남는다. 닫는 것·닫지 않는 것은 옵션 안내의 sealed 를 보라.",
        "input": "그 시점 자료(evidence)와 심사할 설계 변경",
    },
    "mechanism": {
        "engine": "general", "chair": "mechanism", "group": "판단", "label": "메커니즘 규명",
        "what": "현상의 지배 물리를 좁힌다. 상태변수·지배방정식 후보·미지 파라미터·반증 관측까지. "
                "해석 설계(sim-plan) 1단만 따로 돌리고 싶을 때.",
        "input": "규명할 현상",
    },
    "default": {
        "engine": "general", "chair": None, "group": "자유", "label": "자유 심의",
        "what": "관련 전문가들이 여러 라운드로 자유롭게 심의한다. 위 틀에 안 맞거나 보고서를 통째로 심의할 때.",
        "input": "화두",
    },
}

# 옛 이름 → 정본 키. 초판(2026-09-05)이 general/sim 으로 열었으므로 깨지지 않게 남긴다.
JOB_ALIASES = {"general": "default", "sim": "sim-plan", "simulation": "sim-plan",
               "testplan": "test-plan", "test": "test-plan", "free": "default",
               "sealed": "risk-review-sealed", "risk-sealed": "risk-review-sealed"}


def resolve_job(name: str) -> str:
    j = (name or "default").strip().lower()
    j = JOB_ALIASES.get(j, j)
    if j not in JOBS:
        raise ValueError(f"알 수 없는 심의 종류 '{name}' — 가능한 값: {', '.join(JOBS)}")
    return j


# ── 심의가 아닌 잡 종류(HWAXPortal docs/token-saving offload-v2 3-1 — 위임 delegate) ─────────────────────────────────────────
# 같은 원장 · 줄 · 취소 · 재기동 넘김(줄 선 잡)을 쓰되 심의 메뉴(JOBS)에는 넣지 않는다 — 넣으면 심의 도구의 안내 글(job 목록)이 바뀌고,
# deliberate_continue 가 그 잡을 심의로 이어 돌린다. 이름은 늘 안다(원장에 남은 옛 잡을 가려야 한다 — 스위치를 끈 뒤에도). 띄울 것과 자리는
# 그 종류의 모듈이 켜졌을 때만 올린다(register_kind) — 꺼진 박스에는 이 종류의 잡이 새로 서지 않고, 재기동 뒤 줄에 남은 것은 닫힌다.
# 심의 자리(GLM — 전역 · 사용자별 · 좌석 합)에는 세지 않는다 — 챗 LLM 을 쓰고 제 상한(caps)이 따로 있다. 도는 수(running_count — /health 의
# delib_active · 재기동 미룸)에는 든다(재기동하면 끊긴다). 읽기는 주인만이다(can_read — 그 사람 시야로 읽은 원문 발췌다).
TASK_KINDS = ("delegate",)
_KINDS: dict[str, dict] = {}
_TASK_INTERRUPTED = "서버 재기동으로 중단됨 — 다시 맡기려면 같은 일을 다시 시작한다"


def register_kind(kind: str, *, label: str, entry, caps, interrupted: str = "") -> None:
    """심의가 아닌 잡 종류를 올린다 — entry(app, text, groups, opts, user_email) 는 SSE 조각(_parse_sse 꼴 — status · delib stage · warning ·
    error · result)을 내는 비동기 생성기이고, caps() 는 (전체 상한, 사람마다 상한)이다. interrupted 는 재기동으로 끊긴 잡의 안내다."""
    if kind not in TASK_KINDS:
        raise ValueError(f"모르는 잡 종류 {kind!r} — TASK_KINDS 에 먼저 적는다")
    _KINDS[kind] = {"label": label, "entry": entry, "caps": caps, "interrupted": interrupted or _TASK_INTERRUPTED}


def is_task(job: dict) -> bool:
    """심의가 아닌 잡(TASK_KINDS)인가 — 원장 · 목록 색인의 kind 로 본다."""
    return str((job or {}).get("kind") or "") in TASK_KINDS


def _kind_running(kind: str, owner: str = "") -> list[str]:
    """그 종류의 도는 잡 id — owner 를 주면 그 사람의 것만."""
    return [j["id"] for j in _JOBS.values() if j.get("status") == "running" and j.get("kind") == kind
            and (not owner or _owner(j) == owner)]

_JOBS: dict[str, dict] = {}
_TASKS: dict[str, asyncio.Task] = {}
# 줄 선 잡 — job_id → (잡 기록, 그 잡의 태스크를 만드는 함수). **넣은 순서가 순번이다.** 상태가 queued 인
# 잡과 이 사전의 키는 늘 같다.
# 띄울 함수는 메모리에만 있다. 재기동을 넘기는 것은 시작 인자 파일(<잡 원장>/args — 근거 본문 · 좌석 · 신원, **토큰 없음**)이다 —
# 재기동 정리(reap_orphans)가 그 파일로 같은 차례에 다시 세운다(HWAXPortal docs/delib-ops R2). 파일을 못 쓴 잡은 종전처럼 '다시 시작하라' 로 닫힌다.
_PENDING: dict[str, tuple] = {}
# 서버가 내려가는 중이면 참 — 자리가 나도 줄 선 잡을 띄우지 않는다(_pump). 내려갈 때는 도는 심의가 전부
# 취소되면서 자리가 한꺼번에 나는데, 그 자리에 줄 선 잡을 띄우면 뜨자마자 죽는다. 헛도는 조회를 쏘고, 죽은
# 모양에 따라 **결정문 없는 done** 으로 남는다(재기동 정리는 done 을 건드리지 않는다). 줄에 그대로 두면
# 다음 기동이 같은 차례로 다시 세운다(reap_orphans — 시작 인자 파일이 없으면 '다시 시작하라' 로 닫는다). 내려가며 접힌 도는 잡은
# interrupted 로 남는다(_drive — 사람이 접은 것과 가른다, 이어하기 R3).
_CLOSING = False


def closing(on: bool = True) -> None:
    """서버가 내려간다(on) / 다시 받는다(off) — app 의 기동·종료 절차가 mcp_server 를 거쳐 부른다."""
    global _CLOSING  # noqa: PLW0603 — 프로세스에 하나뿐인 원장의 상태다
    _CLOSING = on


def hook_exit_signals() -> bool:
    """내려가기 시작하는 그 자리에서 줄을 닫는다 — uvicorn 이 받는 종료 신호(TERM · INT)의 처리기 앞에 closing(True) 를 끼운다(기동 때 한 번 —
    mcp_server.bind). 끼웠으면 참.

    줄 닫기는 lifespan 종료(mcp_server.unbind)에서 했다. uvicorn 은 신호를 받으면 리스너를 닫고 열린 연결(웹 챗 답 · 웹 심의 구독)을
    AGENT_GRACEFUL_S 까지 기다린 **뒤에야** lifespan 종료를 돈다 — 그 사이 자리가 나면(도는 잡이 끝나거나 주기 펌프) 내려가는 프로세스가 줄 선
    잡을 띄웠고, 그 잡은 곧 interrupted 로 접혀 재기동 뒤 같은 차례로 다시 서지 못했다(R2 — HA-09 S0 반대 검토 10-31). uvicorn 의 처리기
    (Server.handle_exit — 바운드 메서드)일 때만 끼운다 — 다른 처리기(시험 · 기본 처리기)는 건드리지 않는다. 메인 스레드가 아니면(시험의
    TestClient) 아무것도 안 한다 — 신호 처리기는 메인 스레드에서만 건다. 도는 잡은 여기서 접지 않는다(lifespan 종료의 shutdown 이 접는다)."""
    if threading.current_thread() is not threading.main_thread():
        return False
    hooked = False
    for sig in (signal.SIGTERM, signal.SIGINT):
        prev = signal.getsignal(sig)
        if not callable(prev) or getattr(prev, "_delib_closing", False) or getattr(prev, "__name__", "") != "handle_exit":
            continue

        def _on_exit(signum, frame, _prev=prev):
            closing(True)
            _prev(signum, frame)
        _on_exit._delib_closing = True      # type: ignore[attr-defined] — 두 번 끼우지 않게
        signal.signal(sig, _on_exit)
        hooked = True
    return hooked


def _now() -> float:
    return time.time()


def _state_dir() -> Path:
    """원장 옆의 상태 파일 자리 — 한도 덮개 · 심의 멈춤 깃발. 원장의 glob("*.json") 에 걸리지 않게 하위 폴더다."""
    return JOB_DIR / "state"


# 권한 — 잡 폴더 안의 하위 폴더(args · state · list)는 0700, 원장 · 색인 파일은 0640, 상태 파일은 0600. 하위 폴더가 상위(공유 그룹 2775)를
# 따라 만들어지고 원장이 664 였다 — 근거 본문 · 사람 의견 · 화두가 든 파일이다(HWAXPortal docs/request-1027 HA-10). JOB_DIR 자체는
# 건드리지 않는다(운영이 정한 자리 · 같은 그룹의 백업이 읽는다). 고칠 수 없으면(남의 파일 · 읽기 전용) 조용히 둔다 — 기록이 먼저다.
_LEDGER_MODE = 0o640
_STATE_MODE = 0o600


def _private_dir(d: Path) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    try:
        if d.stat().st_mode & 0o7777 != 0o700:
            os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _chmod_quiet(f: Path, mode: int) -> None:
    try:
        os.chmod(f, mode)
    except OSError:
        pass


def limits_path() -> Path:
    return _state_dir() / "limits.json"


def pause_path() -> Path:
    return _state_dir() / "delib-pause.json"


def pause_state() -> review_gate.DrainState:
    """새 심의 멈춤 깃발(R1) — 잡 원장 자리마다 하나(시험이 JOB_DIR 을 바꿔 끼운다). 규칙은 review_gate.DrainState 그대로다."""
    p = str(pause_path())
    st = _PAUSE.get(p)
    if st is None:
        # 깃발은 DrainState 가 쓴다(파일 0600) — 쓸 때 폴더를 0700 으로(읽기는 아무것도 만들지 않는다 — 거절된 시작은 흔적이 없다)
        st = _PAUSE[p] = review_gate.DrainState(p, scopes=("delib",), dir_mode=0o700)
    return st


def pause_info() -> dict | None:
    """멈춤이 켜져 있으면 그 상태(DrainState.snapshot 꼴 + retry_after_s — 다시 해 볼 때까지 초), 아니면 None. 깃발 파일을 못 읽거나 깨졌으면
    꺼짐이다(DrainState 규칙 — 멈춤은 운영 손잡이라 못 읽어 막지 않는다)."""
    st = pause_state()
    snap = st.snapshot()
    if not snap.get("on"):
        return None
    until = snap.get("until")
    left = math.ceil(float(until) - st.clock()) if until is not None else PAUSE_HOLD_RETRY_S
    return {**snap, "retry_after_s": max(60, int(left))}


def pause_message(info: dict) -> str:
    mins = max(1, round(info["retry_after_s"] / 60))
    why = f" — {str(info['reason'])[:200]}" if info.get("reason") else ""
    return (f"새 심의를 잠시 멈췄다(점검 중{why}) — 약 {mins}분 뒤 다시 하라(retry_after_s={info['retry_after_s']}). "
            "도는 심의는 끝까지 가고, 줄 선 심의는 그대로 기다린다.")


class DelibPaused(RuntimeError):
    """새 심의 멈춤으로 거절한다 — MCP 두 도구는 이 글을 도구 오류로, 웹 트리거는 SSE error(code delib_paused)로 낸다."""

    def __init__(self, info: dict):
        self.info = info
        self.retry_after_s = int(info["retry_after_s"])
        super().__init__(pause_message(info))


class DelibFinishing(RuntimeError):
    """마무리 중인 잡의 접기를 거절한다(cancel) — 웹 멈춤 창구의 409 finishing 과 같은 뜻이다. MCP deliberate_cancel 은 이 글을 도구 오류로 낸다
    (루틴 · 게이트웨이의 접기도 오류를 '접지 못했다' 로 읽는다)."""

    def __init__(self, job_id: str):
        super().__init__(f"{job_id} 는 접지 않는다(finishing — 마무리 중) — 의장이 결정문을 이미 냈다(끊기기 전에 낸 것도 같다). 남은 것은 "
                         "요약 · 쉬운 설명 · Report Archive 저장이라 접으면 다 만든 결정문이 버려지고 RA 에 들어간 초안은 번호를 잃는다. 곧 "
                         "끝난다 — deliberate_status 로 보고 deliberate_result 로 결정문을 받는다. 다단 심의는 그 단의 결정문 뒤 다음 단에서 "
                         "다시 접을 수 있다")


def _paused() -> bool:
    try:
        return pause_info() is not None
    except Exception:  # noqa: BLE001 — 깃발을 판정하지 못하면 꺼짐으로 읽는다(DrainState 와 같은 쪽)
        log.exception("새 심의 멈춤을 읽지 못했다 — 꺼짐으로 읽는다")
        return False


def _args_path(job_id: str) -> Path:
    return JOB_DIR / _ARGS_DIR / f"{job_id}.json"


def _write_args(job_id: str, args: dict) -> bool:
    """시작 인자 파일을 쓴다(0600 · 원자적). 못 쓰면(디스크 · 권한 · JSON 이 아닌 값) 거짓 — 그 잡은 종전처럼 재기동을 넘기지 못한다."""
    d = JOB_DIR / _ARGS_DIR
    tmp = d / f".{job_id}.{os.getpid()}.tmp"
    try:
        data = json.dumps({"v": 1, **args}, ensure_ascii=False)
        _private_dir(d)
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(tmp, _args_path(job_id))
        return True
    except (OSError, TypeError, ValueError) as exc:
        log.warning("[delib-job %s] 시작 인자 파일을 못 썼다 — 이 잡은 재기동을 넘기지 못한다: %r", job_id, exc)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def _read_args(job_id: str) -> dict | None:
    try:
        a = json.loads(_args_path(job_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return a if isinstance(a, dict) and a.get("v") == 1 and isinstance(a.get("question"), str) else None


def _drop_args(job_id: str) -> None:
    """시작 인자 파일과 진행 일지를 지운다 — 둘은 같은 규칙이다(끊긴 잡의 것만 이어 돌릴 때까지 남긴다 · 근거 본문 · 발언이 든다)."""
    for p, what in ((_args_path(job_id), "시작 인자 파일을"), (_journal_path(job_id), "진행 일지를")):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("[delib-job %s] %s 못 지웠다: %r", job_id, what, exc)


def _journal_path(job_id: str) -> Path:
    return JOB_DIR / _JOURNAL_DIR / f"{job_id}.jsonl"


def _journal_form(ev: str, data: dict, turns_before: int) -> dict | None:
    """일지에 적을 꼴 — _apply 가 읽는 것 그대로라 접으면 메모리와 같다. 적지 않는 것(None) — _apply 가 안 읽는 사건(토큰 조각 · ping · done ·
    모르는 이름). 줄여 적는 것 둘은 _apply 가 상태에 넣지 않고 마지막 일(last_step)만 고치는 사건이다 — 좌석에 준 근거 카드(included 가 거짓이
    아닌 것 — 원장도 본문을 싣지 않는다)는 이름만, 전사 상한(TURN_MAX)을 넘은 턴은 좌석과 라운드만 적는다."""
    if ev not in _JOURNAL_EVENTS:
        return None
    if ev == "delib":
        kind = data.get("kind")
        if kind == "evidence" and data.get("included") is not False:
            return {"kind": "evidence", "source": str(data.get("source") or "")[:80]}
        if kind == "turn" and turns_before >= TURN_MAX:
            return {k: data[k] for k in ("kind", "persona", "round", "display_round") if k in data}
    return data


def _journal_head(job_id: str) -> dict:
    """일지 머리 — 일지 꼴 번호 · 잡 id · 재개 자료 꼴 번호(rv) · 엔진 판(eng — deliberation.py 의 지문). 접기는 앞 둘만, 되살리기는 넷 다 본다."""
    return {"k": "j:head", "v": JOURNAL_V, "id": job_id, "rv": delib_resume.RESUME_SCHEMA, "eng": delib_resume.ENGINE}


class _Journal:
    """잡 하나의 진행 일지 — 덧붙이기만 한다(_drive 가 열고 닫는다). 줄마다 os.write 로 커널에 넘기고(사용자 공간 버퍼가 없다 — 프로세스가
    죽어도 쓴 줄은 남는다) 경계 사건(_JOURNAL_SYNC) 뒤에만 fsync 한다. 쓰기가 한 번이라도 실패하면 그 잡은 더 쓰지 않는다 — 경고 한 번이고,
    재기동하면 거기까지 접힌다(일지가 없던 때보다 나빠지지 않는다). 상한(JOURNAL_MAX_BYTES)에 닿으면 그 사실을 한 줄 적고 멈춘다 — 접은 원장이
    그 줄까지의 메모리와 같게(앞부분만 — 단계 · 턴 · 체크포인트가 서로 어긋나지 않는다).

    엔진의 재개 자료(e:* — delib_resume, HA-09 S1)도 같은 파일에 덧붙인다(engine). 접기는 그 줄을 읽지 않는다. 받은 e:* 줄은 track(좌석 단위
    재개 요약)이 센다. carry 는 제자리 이어하기가 옮겨 쓸 앞 시도의 재개 자료다 — 머리 뒤에 먼저 적는다(다음 재기동에도 남게)."""

    def __init__(self, job_id: str, carry=()):
        self.job_id, self.fd, self.size = job_id, None, 0
        self.track = delib_resume.Tracker()
        self.eoff = ""              # 엔진 줄을 멈춘 까닭(e:resume_off) — 비면 적는다
        # 제자리 이어하기의 끊긴 자리에서 끊기기 전에 원장에 실린 알림(HA-09 — delib_resume.Seen, _drive 가 건다) — 엔진 줄(e:round_in ·
        # e:round_end …)이 켜고 끄고, _drive 가 같은 알림을 원장 · 일지에 다시 싣지 않는다(again)
        self.seen: "delib_resume.Seen | None" = None
        head = _journal_head(job_id)
        try:
            _private_dir(JOB_DIR / _JOURNAL_DIR)
            if carry:
                # 제자리 이어하기(같은 잡 id 가 다시 뜬다) — 앞 시도의 공개 사건은 이미 원장에 접혔고 재개 자료만 carry 로 옮겨 쓴다. 이 파일이 그
                # 재개 자료의 유일한 사본이라 비우지(O_TRUNC) 않는다 — 머리와 carry 를 임시 파일에 다 쓰고 fsync 한 뒤 바꿔 넣고(_rewrite_journal —
                # _reopen 과 같다) 그 파일에 덧붙인다. 비우고 다시 적던 동안 죽으면(KILL · 메모리 고갈 · 전원) 끝난 라운드가 디스크에서 사라졌다
                # (검토 10-31 — 다음 이어하기가 처음부터 돌았다). 어느 때 죽어도 디스크에는 옛 파일이나 새 파일 하나가 통째로 있다.
                _rewrite_journal(job_id, carry)
                self.fd = os.open(_journal_path(job_id), os.O_WRONLY | os.O_APPEND)
                self.size = os.fstat(self.fd).st_size
            else:
                # 잡 하나에 일지 하나 — 남은 파일은 앞의 것이 아니라 비운다(두 번 접히지 않게).
                self.fd = os.open(_journal_path(job_id), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_APPEND, 0o600)
            os.fchmod(self.fd, 0o600)
        except OSError as exc:
            self._fail(exc)
            return
        if carry:
            for rec in (head, *carry):
                self.track.feed(rec)
            return
        self._line(head, sync=True)
        if self.fd is not None:
            self.track.feed(head)

    def _fail(self, exc) -> None:
        global _JOURNAL_ERRORS  # noqa: PLW0603 — 기동 뒤 실패 수(/health)
        _JOURNAL_ERRORS += 1
        log.warning("[delib-job %s] 진행 일지를 쓰지 못했다 — 재기동하면 여기까지만 원장에 접힌다: %r", self.job_id, exc)
        self.close()

    def _write(self, data: bytes, sync: bool) -> None:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(self.fd, view):]
            self.size += len(data)
            if sync:
                os.fsync(self.fd)
        except OSError as exc:
            self._fail(exc)

    def _sync(self) -> None:
        try:
            os.fsync(self.fd)
        except OSError as exc:
            self._fail(exc)

    def _line(self, rec: dict, *, sync: bool = False) -> None:
        if self.fd is None:
            return
        try:
            data = (json.dumps({"t": _now(), **rec}, ensure_ascii=False) + "\n").encode("utf-8")
        except (TypeError, ValueError) as exc:
            self._fail(exc)
            return
        if self.size + len(data) > JOURNAL_MAX_BYTES and rec.get("k") != "j:cap":
            log.warning("[delib-job %s] 진행 일지가 상한 %dMB 에 닿았다 — 그 뒤 진행은 재기동을 넘기지 못한다(설정 DELIB_JOURNAL_MAX_MB)",
                        self.job_id, JOURNAL_MAX_BYTES // (1024 * 1024))
            self._line({"k": "j:cap", "max_mb": JOURNAL_MAX_BYTES // (1024 * 1024)}, sync=True)
            self.close()
            return
        self._write(data, sync)

    def again(self, ev: str, data: dict) -> bool:
        """끊긴 자리에서 끊기기 전에 원장에 이미 실린 알림을 이은 실행이 다시 냈나(참이면 _drive 가 원장 · 일지에 싣지 않는다 — Seen)."""
        return self.seen is not None and self.seen.again(ev, data)

    def event(self, ev: str, data: dict, t: float, turns_before: int) -> None:
        """_drive 가 _apply 한 사건 하나 — 시각은 그 사건을 반영한 때(updated_at)다(접으면 그 값이 된다)."""
        form = _journal_form(ev, data, turns_before)
        if form is not None:
            self._line({"t": t, "k": ev, "d": form}, sync=ev == "delib" and data.get("kind") in _JOURNAL_SYNC)

    def engine(self, rec: dict, *, sync: bool = False) -> None:
        """엔진의 재개 자료 한 줄(e:* — delib_resume.write 가 부른다). 일지 상한의 4분의 3에 닿거나 JSON 으로 못 적으면 그 까닭을 한 줄
        (e:resume_off) 적고 엔진 줄만 멈춘다 — 공개 사건은 상한까지 계속 적어 접기는 그대로 되고, 그 잡의 이어하기는 요약으로 간다(A5.1)."""
        if self.seen is not None:
            self.seen.gate(rec)         # 적든 못 적든 엔진이 그 자리에 든 · 그 자리를 맺은 것은 같다 — 원장 쪽 거름은 일지 쓰기와 따로 간다
        if self.fd is None or self.eoff:
            return
        try:
            data = (json.dumps({"t": _now(), **rec}, ensure_ascii=False) + "\n").encode("utf-8")
        except (TypeError, ValueError) as exc:
            self._engine_off(f"JSON 으로 적지 못했다 — {type(exc).__name__}", error=True)
            return
        if self.size + len(data) > JOURNAL_MAX_BYTES - JOURNAL_MAX_BYTES // 4:
            self._engine_off(f"일지 상한 {JOURNAL_MAX_BYTES // (1024 * 1024)}MB 의 4분의 3에 닿았다 — 설정 DELIB_JOURNAL_MAX_MB")
            return
        self._write(data, sync)
        if self.fd is not None:
            self.track.feed(rec)

    def _engine_off(self, why: str, *, error: bool = False) -> None:
        global _JOURNAL_ERRORS  # noqa: PLW0603
        if error:
            _JOURNAL_ERRORS += 1
        self.eoff = why
        log.warning("[delib-job %s] 재개 자료를 더 적지 않는다(%s) — 이 잡을 이으면 요약으로 잇는다", self.job_id, why)
        self.track.feed({"k": "e:resume_off", "why": why})
        self._line({"k": "e:resume_off", "why": why}, sync=True)

    def close(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


def _journal_rec(raw: bytes):
    try:
        rec = json.loads(raw)
    except ValueError:
        return None
    return rec if isinstance(rec, dict) else None


def _fold_journal(job: dict, track: "delib_resume.Tracker | None" = None) -> int:
    """재기동 정리 — 끊긴 잡의 진행 일지를 원장에 접는다. 접은 사건 수를 돌려준다.

    원장은 도는 동안 띄울 때 모양 그대로다(_launch 뒤로는 끝날 때까지 쓰지 않는다). 그 위에 일지의 사건을 같은 _apply 로 다시 돌리면 죽기
    직전의 메모리와 같아진다 — 단계 · 라운드 · 좌석 · 턴(상한 TURN_MAX 그대로) · 체크포인트 · 결과. 마지막 시각(updated_at)은 마지막 사건의
    시각이다(_close_orphan 이 끝난 시각으로 쓴다 — 종전엔 띄운 시각이 끝난 시각으로 남았다). 반쯤 쓴 마지막 줄(쓰는 도중에 죽었다)은 버린다.
    머리가 없거나 꼴 번호 · 잡 id 가 다른 일지는 접지 않는다(원장 그대로 — 종전과 같다). 엔진의 재개 자료(e:*)는 접지 않고 track 에 센다
    (좌석 단위 재개 요약 — HA-09 S1)."""
    try:
        raw = _journal_path(job["id"]).read_bytes()
    except FileNotFoundError:
        return 0
    except OSError as exc:
        log.warning("[delib-job %s] 진행 일지를 읽지 못했다 — 접지 않는다: %r", job["id"], exc)
        return 0
    lines = raw.split(b"\n")
    lines.pop()                   # 마지막 조각 — 줄바꿈으로 끝났으면 빈 것이고, 아니면 반쯤 쓴 줄이다
    head = _journal_rec(lines[0]) if lines else None
    if not (head and head.get("k") == "j:head" and head.get("v") == JOURNAL_V and head.get("id") == job["id"]):
        if lines:
            log.warning("[delib-job %s] 진행 일지의 머리가 이 판의 꼴이 아니다 — 접지 않는다", job["id"])
        return 0
    n = bad = 0
    capped, last = False, None
    if track is not None:
        track.feed(head)
    for ln in lines[1:]:
        rec = _journal_rec(ln)
        if rec is None:
            bad += 1
            if track is not None:
                track.bad += 1
            continue
        k, d, t = rec.get("k"), rec.get("d"), rec.get("t")
        if k in _JOURNAL_EVENTS and isinstance(d, dict):
            _apply(job, k, d)
            n += 1
            if isinstance(t, (int, float)) and not isinstance(t, bool):
                last = float(t)
        elif k == "j:cap":
            capped = True
        elif track is not None:
            track.feed(rec)         # 재개 자료(e:*) — 원장에 접지 않고 센다(모르는 이름은 Tracker 가 버린다)
    if last is not None:
        job["updated_at"] = last
    notes = ([f"진행 일지가 상한 {JOURNAL_MAX_BYTES // (1024 * 1024)}MB 에 닿아 그 뒤 진행은 원장에 없다 — 이어 돌면 그 앞까지의 끝난 라운드 "
              "뒤부터다(설정 DELIB_JOURNAL_MAX_MB)"] if capped else []) + (
        [f"진행 일지의 깨진 줄 {bad}개를 건너뛰고 접었다"] if bad else [])
    for msg in notes:
        job["warnings"] = (job.get("warnings") or [])[-9:] + [msg]
        job["warnings_total"] = int(job.get("warnings_total") or 0) + 1
    log.info("[delib-job %s] 재기동 정리 — 진행 일지 %d건을 원장에 접었다(단계 %s · 턴 %d)", job["id"], n, job.get("stage"),
             len(job.get("turns") or []))
    return n


def _journal_track(job_id: str) -> "delib_resume.Tracker":
    """일지 파일을 읽어 재개 요약을 센다 — 일지를 쥔 _Journal 이 없을 때(줄에서 뜨자마자 접힌 제자리 이어하기 · 늦게 접힌 잡). 머리가 이 잡의
    것이 아니면 빈 셈이다."""
    t = delib_resume.Tracker()
    try:
        lines = _journal_path(job_id).read_bytes().split(b"\n")
    except OSError:
        return t
    lines.pop()
    head = _journal_rec(lines[0]) if lines else None
    if not (head and head.get("k") == "j:head" and head.get("v") == JOURNAL_V and head.get("id") == job_id):
        return t
    for ln in lines:
        rec = _journal_rec(ln)
        if rec is not None:
            t.feed(rec)
        else:
            t.bad += 1
    return t


def _stages(job: dict) -> tuple:
    """그 잡의 단 열쇠(delib_resume.STAGES — 엔진 종류로 정해진다): 한 단 심의 (main), 해석 설계 · 구축 계획 (sim-1, sim-2, sim-3), 시험 설계 (tp).
    모르는 종류면 빈 것이다(되살리지 않는다). 재개 자료는 단 열쇠로 적고 읽는다(HA-09 S4 — 종전엔 한 단 심의만 라운드 · 좌석 단위로 이었다)."""
    try:
        return delib_resume.STAGES.get(JOBS[resolve_job(str(job.get("job") or job.get("kind") or "default"))]["engine"], ())
    except (KeyError, ValueError):
        return ()


def _done_sk(job: dict):
    """원장의 체크포인트가 말하는 끝난 단(다단 심의 — sim-1 · sim-2). 끊긴 단이 그 단이면 단 사이에서 끊긴 것이다(HA-09 S4)."""
    ck = job.get("checkpoint")
    return ck.get("stage") if isinstance(ck, dict) and isinstance(ck.get("stage"), str) else None


def _stop_after(job: dict) -> int:
    try:
        return int((job.get("opts") or {}).get("stop_after_round") or 0)
    except (TypeError, ValueError):
        return 0


def _mark_interrupted(job: dict, track=None) -> None:
    """도는 잡을 재기동으로 끊긴 것으로 적는다 — 상태 · 안내 · 좌석 단위 재개 요약(seat_resume — HA-09 S1 A5.4). track 은 그 잡의 일지가 받은
    e:* 줄의 셈이다(없으면 일지 파일을 읽는다). 재개 자료가 있으면 안내가 '같은 잡에서 끊긴 라운드부터' 를 말한다."""
    if is_task(job):
        # 심의가 아닌 잡 — 라운드 · 좌석 재개 자료가 없다. 이어 돌리지 않고 다시 맡기라고 적는다(읽기만 하는 일이라 다시 해도 바뀌는 것이 없다).
        job["status"] = "interrupted"
        job["error"] = (_KINDS.get(job["kind"]) or {}).get("interrupted") or _TASK_INTERRUPTED
        return
    if track is None:
        track = _journal_track(job["id"])
    sr = track.summary(stages=_stages(job), stop_after_round=_stop_after(job), done_sk=_done_sk(job))
    job["status"], job["seat_resume"] = "interrupted", sr
    job.pop("finishing", None)      # 끊긴 잡에는 접기 막음이 없다 — 다시 이으면 _reopen 이 재개 자료로 다시 정한다
    job["error"] = INTERRUPTED_MSG_EXACT if sr["ok"] else INTERRUPTED_MSG


def _limit_value(k: str, v) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not (_LIMIT_LO[k] <= v <= _LIMIT_HI):
        raise ValueError(f"{k} 는 {_LIMIT_LO[k]}~{_LIMIT_HI} 의 정수다(받은 값 {str(v)[:40]})")
    return v


def _limits_file() -> tuple[dict, dict, str]:
    """(덮개 값, 메타 {by · reason · set_at}, 사유) — 파일이 없으면 ({}, {}, ""). 깨졌거나 못 읽으면 ({}, {}, 사유).
    판정 때마다 읽는다 — 수십 바이트라 싸다. 바뀐 때 · 크기로 캐시하면 같은 크기의 값을 같은 틱에 고쳐 쓴 것을 놓친다(사람이 손으로
    6 을 8 로 고치는 것이 그 꼴이다). 경고는 사유가 바뀔 때만 남긴다."""
    p = limits_path()
    vals, meta, err = {}, {}, ""
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("JSON 객체가 아니다")
        for k in _LIMIT_KEYS:
            if raw.get(k) is not None:
                vals[k] = _limit_value(k, raw[k])
        meta = {m: raw[m] for m in ("by", "reason", "set_at") if raw.get(m) is not None}
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        vals, meta = {}, {}
        err = (f"읽지 못했다({type(exc).__name__})" if isinstance(exc, OSError) else f"깨졌다({str(exc)[:160]})") + " — env 값으로 돈다"
    if err and _lim_cache.get("err") != err:
        log.warning("동시 한도 덮개 %s %s", p, err)
    _lim_cache["err"] = err
    return vals, meta, err


def limits() -> dict:
    """지금 걸린 동시 한도 셋과 출처 — {max_running, max_running_per_user, queue_max, source{키: file|env}, by, reason, set_at, error}.
    사용자별 상한은 덮개에 없으면 env 를 따르되, env 도 따로 적지 않았으면(전역을 따르던 값) 덮인 전역을 따른다."""
    over, meta, err = _limits_file()
    mr = over.get("max_running", MAX_RUNNING)
    if over.get("max_running_per_user"):
        pu = over["max_running_per_user"]
    elif "max_running_per_user" in over or (_PER_USER <= 0 and MAX_RUNNING_PER_USER == MAX_RUNNING):
        pu = mr                     # 0(전역을 따른다) · env 도 전역을 따르던 박스
    else:
        pu = MAX_RUNNING_PER_USER
    return {"max_running": mr, "max_running_per_user": pu, "queue_max": over.get("queue_max", QUEUE_MAX),
            "max_seats_running": over.get("max_seats_running", MAX_SEATS_RUNNING),
            "source": {k: ("file" if k in over else "env") for k in _LIMIT_KEYS}, **meta,
            **({"error": err} if err else {})}


def max_running() -> int:
    return limits()["max_running"]


def max_running_per_user() -> int:
    return limits()["max_running_per_user"]


def queue_max() -> int:
    return limits()["queue_max"]


def set_limits(values: dict, *, by: str, reason: str = "", reset: bool = False) -> dict:
    """덮개를 고친다 — 준 칸만 바꾸고(None 이면 그 칸의 덮개를 지운다) reset 이면 파일째 지운다. 원자적으로 쓰고, 올렸으면 그 자리에서 줄을
    띄운다(_pump). 틀린 값은 ValueError. 돌려주는 것은 limits()."""
    by = str(by or "").strip()[:120]
    if not by:
        raise ValueError("by(바꾼 주체)가 비었다")
    if reset:
        try:
            limits_path().unlink()
        except FileNotFoundError:
            pass
    else:
        bad = sorted(set(values) - set(_LIMIT_KEYS))
        if bad:
            raise ValueError(f"모르는 칸 {bad[:5]} — 받는 칸은 {'·'.join(_LIMIT_KEYS)}")
        cur, _meta, _err = _limits_file()
        new = dict(cur)
        for k, v in values.items():
            if v is None:
                new.pop(k, None)
            else:
                new[k] = _limit_value(k, v)
        d = _private_dir(_state_dir())
        tmp = d / f".limits.{os.getpid()}.tmp"
        tmp.write_text(json.dumps({**new, "by": by, "reason": str(reason or "")[:300], "set_at": _now()},
                                  ensure_ascii=False), encoding="utf-8")
        _chmod_quiet(tmp, _STATE_MODE)
        tmp.replace(limits_path())
    _lim_cache.clear()
    out = limits()
    log.info("동시 한도 %s — 전역 %d · 사용자별 %d · 줄 %d · 좌석 합 %s (by %s)", "덮개를 지웠다" if reset else "바꿨다",
             out["max_running"], out["max_running_per_user"], out["queue_max"], out["max_seats_running"] or "끔", by)
    _pump()
    return out


def _path(job_id: str) -> Path:
    return JOB_DIR / f"{job_id}.json"


# 목록 색인 — 목록 한 행(summary)과 목록·재기동 정리가 고르는 데 쓰는 칸만 담은 작은 파일. 원장 파일은 넓은 창에서 턴마다
# say·say_full 을 함께 적어 수백 KB~수 MB 가 된다 — 목록 한 번이 남의 잡을 지나가며 그 파일을 최대 LIST_SCAN_MAX 개 통째로
# 읽었고(300 × 2~6MB), 재기동 정리는 전부 읽었다(검토 A-ledger-growth). 원장과 같은 걸음에서 쓰고(_persist), 색인에 적은 원장의
# (mtime_ns, 크기)가 지금 원장과 다르거나 색인이 없으면(옛 원장·쓰기 실패·다른 판이 원장만 고쳐 씀) 원장을 읽고 다시 쓴다
# (_list_load). 시각을 견주지 않는다 — 다른 박스에서 옮겨 온 원장처럼 mtime 이 앞서 있으면 '색인이 더 새것' 이 영영 안 선다.
# 원장 옆 하위 폴더라 원장의 glob("*.json") 에 걸리지 않는다.
_LIST_DIR = "list"
# subject(심의 주제 — 과제 · 차수 · 글 · 설계 자료, HWAXPortal docs/project-insight-graph M1)는 주제로 거르는 목록(deliberate_list(subject))이 원장을
# 통째로 읽지 않고 이 색인만으로 가른다. 주제가 없는 잡의 색인에는 칸이 없다(아래 _list_rec 은 잡에 있는 칸만 옮긴다).
_LIST_KEYS = ("id", "job", "kind", "label", "status", "question", "chair_template", "stage", "step", "round",
              "total_rounds", "report_id", "error", "started_at", "updated_at", "finished_at", "queued_at", "user",
              "last_step", "owner_aff", "tool_mode", "resumed_by", "resumed_from", "seat_resume", "attempts", "finishing",
              "subject",
              # 심의 묶음이 띄운 잡의 표지 {id, key, token}(HWAXPortal docs/request-1117 DL-02) — 묶음이 재기동 뒤 '띄우는 중' 이던 항목의 잡을 색인으로
              # 찾는다(같은 key 를 두 번 띄우지 않게). 묶음 밖 잡의 색인에는 칸이 없다.
              "batch")


def _list_path(job_id: str) -> Path:
    return JOB_DIR / _LIST_DIR / f"{job_id}.json"


def _list_rec(job: dict) -> dict:
    """목록 한 행에 쓰는 칸만 — summary() 가 원장 대신 이것을 받아도 같은 행이 나온다(턴은 수, 좌석은 키, 체크포인트는 유무)."""
    rec = {k: job[k] for k in _LIST_KEYS if k in job}
    rec["opts"] = {"sealed": (job.get("opts") or {}).get("sealed"),
                   # 외부 응답자로 돈 잡만 그 표지를 싣는다(summary 의 llm·tool_mode) — 나머지 잡의 색인은 종전 모양이다.
                   **({"llm": "external"} if _external(job) else {})}
    rec["seats"] = [{"key": s.get("key")} for s in (job.get("seats") or [])]
    rec["turn_count"] = len(job.get("turns") or [])
    rec["checkpoint"] = bool(job.get("checkpoint"))
    return rec


def _external(job: dict) -> bool:
    """외부 응답자(판단 LLM 이 잡 주인의 Claude Code 워크플로)로 돈 잡인가 — 잡 기록의 걸린 값으로 본다."""
    return (job.get("opts") or {}).get("llm") == "external"


def _tool_mode(job: dict) -> str:
    """외부 응답자 잡의 좌석 자유 조회 길 — tools(글 왕복) · evidence_only. 칸이 없는 잡은 글 왕복 전에 돈 것이라 evidence_only 다."""
    return job.get("tool_mode") or "evidence_only"


def _stamp(st: os.stat_result) -> list:
    """원장 파일의 도장 — 색인이 어느 원장에서 나왔는지(_list_load 가 지금 원장과 견준다)."""
    return [st.st_mtime_ns, st.st_size]


def _write_list(job: dict, st: os.stat_result) -> None:
    _private_dir(JOB_DIR / _LIST_DIR)
    tmp = _list_path(job["id"]).with_suffix(".json.tmp")
    tmp.write_text(json.dumps({**_list_rec(job), "src": _stamp(st)}, ensure_ascii=False), encoding="utf-8")
    _chmod_quiet(tmp, _LEDGER_MODE)
    tmp.replace(_list_path(job["id"]))


# 이 프로세스가 마지막으로 쓴 원장의 도장(잡 id → (mtime_ns, 크기)) — 끝 쓰기가 그 뒤에 다른 프로세스가 원장을 고쳤는지 본다(_closed_elsewhere).
_WROTE: dict[str, list] = {}


def _persist(job: dict) -> None:
    """재기동 뒤에도 결과를 회수할 수 있게 파일로 남긴다. 실패해도 심의는 계속 간다.

    원장을 쓴 다음 그 원장의 도장을 담아 목록 색인을 쓴다(_list_load). 그 도장은 이 프로세스가 쓴 판으로 적어 둔다(_WROTE)."""
    try:
        JOB_DIR.mkdir(parents=True, exist_ok=True)
        tmp = _path(job["id"]).with_suffix(".json.tmp")
        tmp.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
        _chmod_quiet(tmp, _LEDGER_MODE)
        tmp.replace(_path(job["id"]))
        st = _path(job["id"]).stat()
        _WROTE[job["id"]] = _stamp(st)
        _write_list(job, st)
    except OSError as exc:
        log.warning("잡 기록 실패 %s: %r", job.get("id"), exc)


def _load(job_id: str) -> dict | None:
    try:
        return json.loads(_path(job_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _closed_elsewhere(job: dict) -> bool:
    """도는 잡의 끝 쓰기 전에 본다 — 이 프로세스가 마지막으로 쓴 뒤 다른 프로세스가 원장을 고쳤으면(재기동 정리가 interrupted 로 닫았고 그 위에
    이어하기가 resumed_by 를 적었을 수 있다) 참. 그때 끝 쓰기(_drive · _settle · shutdown)는 원장을 덮지 않고 시작 인자 파일 · 진행 일지도 두며
    그렇다고 적는다(HA-09 S0 반대 검토 10-31 — 재기동이 겹치면 옛 프로세스의 끝 쓰기가 resumed_by 를 지워 이어하기가 한 번 더 받아졌다). 판정은
    원장 파일의 도장(mtime_ns · 크기)이 이 프로세스가 쓴 그대로인가다 — 상태로 보면 이 프로세스가 내려가며 먼저 쓴 interrupted(shutdown 의 늦은
    길) 위에 남이 resumed_by 를 적은 것을 가르지 못한다. 이 프로세스가 쓴 적이 없는 잡(시험이 _drive 를 바로 부른다)은 running 이면 제 것이다.
    원장이 없거나 못 읽으면 거짓(종전처럼 쓴다)."""
    p = _path(job["id"])
    try:
        st = p.stat()
    except OSError:
        return False
    wrote = _WROTE.get(job["id"])
    if wrote is not None and _stamp(st) == wrote:
        return False
    rec = _list_load(p)
    if not rec or (wrote is None and rec.get("status") == "running"):
        return False
    log.warning("[delib-job %s] 원장을 다른 프로세스가 고쳤다(%s%s) — 이 프로세스의 끝(%s)은 원장에 쓰지 않는다(재기동이 겹쳤다)",
                job["id"], rec.get("status"), f" · 이어 돈 잡 {rec['resumed_by']}" if rec.get("resumed_by") else "", job.get("status"))
    return True


def _list_load(f: Path) -> dict | None:
    """목록·재기동 정리가 읽는 잡 — 색인의 도장이 지금 원장 파일과 같으면 색인을, 아니면 원장 전부를 읽고 색인을 다시
    쓴다(색인 이전의 옛 원장은 처음 한 번만 통째로 읽는다). 행은 summary() 로 만든다 — 색인에 없는 칸은 쓰지 않는다."""
    try:
        st = f.stat()
    except OSError:
        return None
    try:
        rec = json.loads(_list_path(f.stem).read_text(encoding="utf-8"))
        if isinstance(rec, dict) and rec.get("src") == _stamp(st):
            return rec
    except (OSError, ValueError):
        pass
    j = _load(f.stem)
    if j:
        try:
            _write_list(j, st)
        except OSError as exc:
            log.debug("목록 색인 쓰기 실패 %s: %r", f.stem, exc)
    return j


def get(job_id: str) -> dict | None:
    """메모리에 없으면 파일에서 — 재기동 이전 잡도 회수된다."""
    return _JOBS.get(job_id) or _load(job_id)


def running_count() -> int:
    return sum(1 for j in _JOBS.values() if j.get("status") == "running")


def running_human_count() -> int:
    """도는 잡 가운데 사람이 띄운 것(started_by ≠ app) — 카드 대조 관문의 절반 판정만 이 수를 본다(M3.md #26). 심의가 아닌 잡(TASK_KINDS)은
    세지 않는다 — 챗 LLM 을 쓴다(루틴과 같다)."""
    return sum(1 for j in _JOBS.values() if j.get("status") == "running" and j.get("started_by") != "app" and not is_task(j))


def _norm(who: str) -> str:
    """신원 이메일을 견주는 꼴로 — 게이트웨이가 헤더에 퍼센트 인코딩해 싣고(+ 가 %2B) 원장은 그 원문을 적어 둔다. 양쪽을 같은
    꼴로 풀어야 '+' 가 든 이메일에서 어긋나지 않는다(HWAXPortal docs/followups-1017 결정 6 조사)."""
    return unquote(str(who or "")).strip().lower()


def _owner(job: dict) -> str:
    return _norm(job.get("user"))


def _foreign(job: dict, viewer: str) -> bool:
    """그 잡이 viewer 에게 **남의 것**인가. 신원 없는 호출(서비스 계정 — 운영이 쓰는 길)에게는 남의 것이
    없고, 주인이 안 적힌 잡은 누구에게도 남의 것이 아니다(누구 것인지 알 수 없다). 접기·이어 붙이기가
    같은 규칙을 봐야 해서 한 곳에 둔다. **읽기(상태 · 결과 · 발언 · 이어하기 · 목록)는 can_read** 가 본다."""
    me = _norm(viewer)
    return bool(me and _owner(job) and _owner(job) != me)


def can_read(job: dict, viewer: str, viewer_aff: str = "", viewer_admin: bool = False) -> bool:
    """viewer 가 그 심의를 볼 수 있나(사용자 결정 10-18 — HWAXPortal docs/followups-1017 결정 6 · FU-D17).
    · 신원 없는 호출(서비스 계정 — 운영 · 워크플로가 쓰는 길) · 관리자 — 다 본다
    · 주인 — 본다
    · 같은 소속 — 잡을 열 때 적은 소속(owner_aff)과 지금 호출자의 소속이 같고 둘 다 비지 않았을 때(빈 소속끼리는 묶지 않는다)
    · 주인이 안 적힌 옛 잡 — 신원 없는 호출과 관리자만(누구 것인지 알 수 없다)
    심의가 아닌 잡(TASK_KINDS — 위임)은 주인만 본다 — 그 사람 시야로 읽은 원문 발췌라 같은 소속 · 관리자 · 신원 없는 호출에도 열지 않는다."""
    me = _norm(viewer)
    if is_task(job):
        return bool(me) and _owner(job) == me
    if not me or viewer_admin:
        return True
    owner = _owner(job)
    if not owner:
        return False
    if owner == me:
        return True
    aff = str(job.get("owner_aff") or "").strip()
    return bool(aff and str(viewer_aff or "").strip() == aff)


def _glm_running_count() -> int:
    """GLM 자리를 쓰는 도는 잡 수 — 전역 상한(MAX_RUNNING)이 이것을 본다. 외부 응답자 잡 · 심의가 아닌 잡은 세지 않는다(EXTERNAL_PER_OWNER ·
    그 종류의 caps)."""
    return sum(1 for j in _JOBS.values() if j.get("status") == "running" and not _external(j) and not is_task(j))


def _seats_of(job: dict) -> int:
    """그 잡이 쥐는(쥘) 좌석 수 — 앉은 좌석(엔진의 personas 사건 — 다단 심의는 지금 단의 좌석)이 있으면 그 수, 아직이면 시작 때 어림."""
    n = len(job.get("seats") or [])
    return n if n else max(1, int(job.get("seats_est") or 1))


def seats_running() -> int:
    """도는 GLM 잡의 좌석 합 — 좌석 합 상한(max_seats_running)이 이것을 본다. 외부 응답자 잡 · 심의가 아닌 잡은 세지 않는다."""
    return sum(_seats_of(j) for j in _JOBS.values() if j.get("status") == "running" and not _external(j) and not is_task(j))


def _seats_est(opts: dict) -> int:
    """좌석이 앉기 전의 어림 — 지정 좌석이 있으면 그 수(상한 DELIB_MAX_SEATS) + 1(종류마다 엔진이 더하는 반대석 · 고정석 몫), 없으면 자동 발굴
    기본(DELIB_PERSONAS + DELIB_COUNTER_SEATS) + 1. 넉넉한 쪽으로 어림한다 — 적게 어림하면 앉는 순간 상한을 넘는다. 앉으면 실제 수로 고친다.
    일반 시각 지정석(HWAXPortal docs/delib-breadth W2b)이 앉을 심의면 하나 더 — 좌석 상한 안에 앉으므로 지정 좌석이 상한을 채웠으면 세지 않는다."""
    from deliberation import (_COUNTER_SEATS, MAX_REQ_SEATS, N_PERSONAS, _generalist_on,  # noqa: PLC0415 — 늦은 import(순환 방지)
                              _resolve_opts)
    req = [p for p in (opts.get("personas") or []) if isinstance(p, dict)]
    n = min(len(req), MAX_REQ_SEATS) if req else N_PERSONAS + max(0, _COUNTER_SEATS)
    _gen = n < MAX_REQ_SEATS and _generalist_on(_resolve_opts({k: opts[k] for k in ("generalist", "chair_template", "started_by")
                                                               if k in opts}))
    return n + (1 if _gen else 0) + 1


def _running_of(owner: str) -> list[str]:
    """그 사람이 돌리고 있는 GLM 잡 id — 사용자별 상한(GLM 몫)이 본다. 신원 없는 호출은 누구의 것으로도 세지 않는다(start 의 주석).
    외부 응답자 잡 · 심의가 아닌 잡은 따로 센다(_external_running_of · _kind_running)."""
    return [j["id"] for j in _JOBS.values()
            if owner and j.get("status") == "running" and not _external(j) and not is_task(j) and _owner(j) == owner]


def _external_running_of(task_owner: str) -> list[str]:
    """그 주인(과제를 받는 사람 — 잡의 task_owner)이 돌리고 있는 외부 응답자 잡 id — 주인마다 EXTERNAL_PER_OWNER 건이다."""
    return [j["id"] for j in _JOBS.values()
            if task_owner and j.get("status") == "running" and _external(j) and j.get("task_owner") == task_owner]


def _launch(job: dict, spawn) -> None:
    job["status"], job["stage"] = "running", "start"
    job["started_at"] = job["updated_at"] = _now()
    _persist(job)
    task = spawn()
    _TASKS[job["id"]] = task
    task.add_done_callback(lambda t: _settle(job, t))
    log.info("[delib-job %s] 시작 job=%s chair=%s q=%.60s", job["id"], job["job"],
             job.get("chair_template"), job["question"])


def _pump() -> None:
    """빈 자리만큼 줄 앞에서부터 띄운다. **잡을 띄우는 곳은 여기 하나뿐이다.**

    자리 사정이 바뀌는 곳마다 부른다 — 새 요청, 끝남·취소·실패(_drive 의 finally), 본문에 들어가 보지도
    못하고 접힌 태스크(_settle). 세고 띄우는 사이에 await 가 없어 이벤트 루프가 끼어들지 못한다 — 그래서 자리
    하나에 둘이 뜨지 않고, 부른 뒤에는 '자리가 비었는데 뜰 수 있는 잡이 줄에 있다' 가 남지 않는다.
    제 사용자별 상한에 걸린 잡은 **건너뛴다** — 거기서 멈추면 한 사람이 줄 전체를 세운다. 외부 응답자 잡은 전역 자리를 보지 않고
    주인마다 EXTERNAL_PER_OWNER 건으로 뜬다 — 그래서 전역 자리가 차도 멈추지 않고 끝까지 본다(GLM 잡은 어차피 다 건너뛴다)."""
    if _CLOSING or _paused():
        return              # 멈춤(R1)이면 줄 선 잡을 띄우지 않는다 — 잡아 두고 재기동한다(풀리면 주기 펌프 · /drain 끄기가 띄운다)
    lim = limits()          # 한도는 판정 때마다 읽는다(R4) — 한 번 읽어 이 걸음 안에서 같은 값을 쓴다
    seat_cap = lim["max_seats_running"]
    seats = seats_running() if seat_cap > 0 else 0
    seat_hold = False       # 먼저 선 GLM 잡이 좌석을 기다리는 중 — 뒤의 GLM 잡이 그 좌석을 가로채지 않는다(큰 심의가 굶지 않게)
    for jid, (job, spawn) in list(_PENDING.items()):
        if is_task(job):
            # 심의가 아닌 잡 — 그 종류의 상한(전체 · 사람마다)만 본다(GLM 심의 자리와 따로다). 종류가 꺼졌으면 띄우지 않는다(줄에 남긴다).
            spec = _KINDS.get(job["kind"])
            if spec is None:
                continue
            k_all, k_user = spec["caps"]()
            if len(_kind_running(job["kind"])) >= k_all or len(_kind_running(job["kind"], _owner(job))) >= k_user:
                continue
        elif _external(job):
            if len(_external_running_of(job.get("task_owner") or "")) >= EXTERNAL_PER_OWNER:
                continue
        else:
            if _glm_running_count() >= lim["max_running"]:
                continue
            if len(_running_of(_owner(job))) >= lim["max_running_per_user"]:
                continue
            if seat_cap > 0:
                w = _seats_of(job)
                # 혼자면(도는 GLM 잡이 없으면) 상한보다 커도 띄운다 — 아니면 그 잡은 영영 못 뜬다
                if seat_hold or (_glm_running_count() > 0 and seats + w > seat_cap):
                    seat_hold = True
                    continue
                seats += w
        del _PENDING[jid]
        _launch(job, spawn)


def _settle(job: dict, task: asyncio.Task) -> None:
    """태스크가 끝나면 불린다 — _drive 의 finally 가 **돌지 못한** 잡의 자리를 돌려주는 그물이다.

    막 띄운 태스크가 첫 걸음을 떼기 전에 취소되면 코루틴 본문에 들어가 보지도 못해 finally 가 돌지
    않는다. 그러면 잡은 영영 running 이고 자리는 돌아오지 않는다. 줄을 섰던 잡은 job_id 가 이미 호출자
    손에 있어, 띄운 바로 그 틈에 deliberate_cancel 이 들어올 수 있다."""
    if job["status"] != "running":
        return      # _drive 가 제 손으로 끝냈다 — 자리도 거기서 넘겼다
    mine = not _closed_elsewhere(job)
    if _CLOSING:    # 서버가 내려가며 접혔다 — 사람이 접은 것이 아니다(_drive 와 같다)
        _mark_interrupted(job)      # 일지를 연 적이 없다 — 제자리 이어하기로 뜨던 잡이면 앞 시도의 일지(재개 자료)가 그대로다
    else:
        job["status"], job["error"] = "cancelled", "취소됨"
        if mine:
            _drop_args(job["id"])
    job["finished_at"] = job["updated_at"] = _now()
    if mine:
        _persist(job)
    if _TASKS.get(job["id"]) is task:
        del _TASKS[job["id"]]
    _pump()


def queue_info(job: dict) -> dict | None:
    """줄 선 잡의 순번, 줄을 서 있지 않으면 None. **수만 싣는다** — 앞에 선 잡이 누구 것이고 무엇을 묻는지는
    싣지 않는다. id 를 주면 그걸로 남의 심의를 들여다보고 접을 수 있고, 접으면 제 순번이 당겨진다."""
    if job["id"] not in _PENDING:
        return None
    pos = list(_PENDING).index(job["id"]) + 1
    # 무엇을 기다리는가 — 제 몫을 다 쓴 것이면 제 심의가 끝나야(또는 접어야) 차례가 오고, 그 사이
    # 뒤에 선 다른 사람이 먼저 갈 수 있다.
    if is_task(job):
        spec = _KINDS.get(job["kind"])
        if spec is None:
            why = f"이 서버에서 {job['kind']} 가 꺼져 있다 — 띄우지 않는다(접으려면 취소)"
        else:
            k_all, k_user = spec["caps"]()
            mine = len(_kind_running(job["kind"], _owner(job)))
            why = (f"{spec['label']}은 사람마다 {k_user}건씩 돈다 — 내 {spec['label']} {mine}건이 끝나야 차례가 온다" if mine >= k_user
                   else f"{spec['label']} 전체 상한 {k_all}건 — 도는 것이 끝나야 차례가 온다(심의 자리와는 따로다)")
    elif _external(job):
        mine = len(_external_running_of(job.get("task_owner") or ""))
        why = (f"외부 응답자 심의는 주인마다 {EXTERNAL_PER_OWNER}건씩 돈다 — 내 외부 응답자 심의 {mine}건이 끝나야 차례가 "
               "온다(GLM 심의 자리와는 따로다)")
    else:
        lim = limits()
        mine = len(_running_of(_owner(job)))
        if mine >= lim["max_running_per_user"]:
            why = (f"사용자별 상한 {lim['max_running_per_user']}건 — 내 진행 중 {mine}건이 끝나야 차례가 온다(그동안 뒤에 "
                   "선 다른 사람이 먼저 갈 수 있다)")
        elif _glm_running_count() < lim["max_running"] and lim["max_seats_running"] > 0:
            w = _seats_of(job)
            why = (f"좌석 합 상한 {lim['max_seats_running']}석 — 도는 심의가 좌석 {seats_running()}석을 쓰고 이 심의는 {w}석"
                   f"{'' if job.get('seats') else '(어림)'}이라, 자리가 나면 먼저 선 심의부터 차례로 든다")
        else:
            why = f"전역 상한 {lim['max_running']}건 — 진행 중인 심의가 끝나야 차례가 온다"
    return {"position": pos, "ahead": pos - 1, "length": len(_PENDING), "max": queue_max(), "why": why,
            "waited_s": round(_now() - (job.get("queued_at") or _now()), 1)}


def queue_state(user_email: str = "") -> dict:
    """대기열 현황 — 길이와 **그 사람의** 순번만. 남의 잡은 길이에 수로만 들어간다."""
    me = (user_email or "").strip().lower()
    return {"length": len(_PENDING), "max": queue_max(),
            "mine": [{"job_id": jid, "position": i + 1, "ahead": i}
                     for i, (jid, (job, _spawn)) in enumerate(_PENDING.items()) if me and _owner(job) == me]}


def _prune() -> None:
    if len(_JOBS) <= KEEP_IN_MEM:
        return
    # 줄 선 잡은 끝난 것이 아니다 — 끝난 시각이 없어, 걸러 내지 않으면 '가장 오래 전에 끝난 잡' 으로
    # 정렬돼 맨 먼저 버려진다(줄에는 있는데 원장에는 없는 잡이 된다).
    done = sorted((j for j in _JOBS.values() if j["status"] not in ("running", "queued")),
                  key=lambda j: j.get("finished_at") or 0)
    for j in done[: len(_JOBS) - KEEP_IN_MEM]:
        _JOBS.pop(j["id"], None)


def _parse_sse(chunk: bytes) -> tuple[str, dict]:
    """`event: X\\ndata: {...}\\n\\n` 한 덩이를 (이벤트명, 페이로드)로. 형식이 어긋나면 ('', {})."""
    try:
        text = chunk.decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return "", {}
    event, data = "", {}
    for line in text.splitlines():
        if line.startswith("event: "):
            event = line[7:].strip()
        elif line.startswith("data: "):
            try:
                data = json.loads(line[6:])
            except ValueError:
                data = {}
    return event, (data if isinstance(data, dict) else {})


def _event_label(event: str, data: dict) -> str:
    """방금 온 이벤트를 한 줄로 — 진행 조회의 last_step 이다(무엇이 마지막으로 일어났나). 진행이 아닌
    이벤트(토큰 조각·ping·모르는 이름)는 빈 문자열이다 — 적지 않는다."""
    if event == "status":
        return str(data.get("step") or "")[:160]
    if event == "delib":
        kind = data.get("kind")
        if kind == "turn":
            return f"좌석 발언 — {data.get('persona')} ({data.get('display_round') or data.get('round')}R)"
        if kind == "stage":
            return f"단계 — {data.get('stage')}"
        if kind == "evidence":
            return f"근거 — {str(data.get('source') or '')[:80]}"
        return str(kind or "")
    if event in ("warning", "error"):
        return f"{'경고' if event == 'warning' else '오류'} — {str(data.get('message') or '')[:120]}"
    return ""


# 전사 상한(TURN_MAX)에 닿을 때 전사에 넣는 줄과 같이 내는 경고의 꼬리 — 머리는 '전사 상한 {n}턴 초과'. _apply 가 내고, 제자리 이어하기(_reopen)가
# 끊긴 라운드의 턴을 뺄 때 같은 머리의 경고를 찾아 걷는다.
_CAP_NOTE_TAIL = " — 이후 발언은 기록하지 않는다"
_CAP_WARN_TAIL = (" — 이후 좌석 발언은 원장(deliberate_transcript)에 기록하지 않는다(결정문·보고서 회의록에는 실린다) "
                  "(설정 DELIB_JOB_TURN_MAX)")


def _turn_cap_row(x) -> bool:
    """전사의 상한 줄인가(_apply 가 넣는 note — 좌석이 없다). 전사에 좌석 없이 드는 줄은 이것뿐이다."""
    return isinstance(x, dict) and "persona" not in x and "note" in x


def _drop_turn_cap_warning(job: dict, note: str) -> None:
    """상한 줄(note)과 같이 낸 경고 하나를 걷는다(같은 머리 — 마지막 것부터). 경고 창(최근 10건)에서 밀려났어도 전체 수(warnings_total)는 하나
    줄인다 — 줄과 경고는 늘 같이 났다."""
    if note.endswith(_CAP_NOTE_TAIL):
        want, ws = note[:-len(_CAP_NOTE_TAIL)] + _CAP_WARN_TAIL, job.get("warnings") or []
        for i in range(len(ws) - 1, -1, -1):
            if ws[i] == want:
                del ws[i]
                break
    job["warnings_total"] = max(0, int(job.get("warnings_total") or 0) - 1)


def _apply(job: dict, event: str, data: dict) -> None:
    """SSE 이벤트 하나를 잡 상태에 반영. deliberation.py 의 이벤트 계약을 읽기만 한다."""
    # 마지막으로 일어난 일 — 상태줄뿐 아니라 좌석 발언·근거·단계 전환도 적는다. 상태줄(step)은 라운드가 도는
    # 동안 그대로라, 그것만 보면 좌석이 하나씩 발언하고 있는 것과 멈춘 것이 구분되지 않는다.
    if event and (label := _event_label(event, data)):
        job["last_step"] = label
    if event == "delib":
        kind = data.get("kind")
        if kind == "stage":
            job["stage"] = str(data.get("stage") or "")
            if job["stage"].startswith("r") and job["stage"][1:].isdigit():
                job["round"] = int(job["stage"][1:])
        elif kind == "personas":
            job["seats"] = data.get("personas") or []
            job["total_rounds"] = data.get("totalRounds")
            # 이 단의 턴이 시작되는 자리(HA-09 S4) — 다단 심의는 단마다 라운드를 1부터 센다. 제자리 이어하기(_reopen)가 끊긴 단의 턴만 뺀다.
            job["turns_from"] = len(job.get("turns") or [])
        elif kind == "finishing":
            # 마무리 표지 — 엔진은 의장 호출이 돌아온 바로 뒤에 낸다. 그 단의 결정문 사건까지 접기(cancel)를 거절한다(웹 멈춤의 409 finishing 과
            # 같다 — 요약 · 쉬운 설명 · Report Archive 저장 중에 접으면 다 만든 결정문이 버려진다). 다단 심의는 그 단의 결정문에서 풀린다.
            job["finishing"] = True
        elif kind == "decision":
            job["decision"] = data.get("text") or job.get("decision")
            job["finishing"] = False
            # 결정문 수치 대조(엔진의 numcheck — evidence.unsourced_numbers) — deliberate_result(view="summary") 가 옮긴다(HWAXPortal docs/token-saving
            # P4a). 사건에 없으면 걷는다 — 다단 심의는 마지막 단의 것이고, 대조하지 않은 결정문(체크포인트 · 의장 실패)에 앞 단의 대조가 남지 않게.
            if isinstance(data.get("numcheck"), dict):
                job["numcheck"] = data["numcheck"]
            else:
                job.pop("numcheck", None)
        elif kind == "outcome":
            job["report_id"] = data.get("report_id")
            job["title"] = data.get("title") or job.get("title")
            # 표결(집계 tally · 만장일치 · 좌석별 votes)과 RA 가 준 보고서 주소(url) — 웹 화면에만 가고 원장은 버리던 칸이다. 요약(view="summary")이
            # 옮긴다. 사건에 없으면 걷는다(다단 심의는 마지막 단의 것).
            for k in ("tally", "unanimous", "votes"):
                if k in data:
                    job[k] = data[k]
                else:
                    job.pop(k, None)
            if data.get("url"):
                job["report_url"] = data["url"]
            else:
                job.pop("report_url", None)
            # 보고서에 실은 도구 그림의 셈(HWAXPortal docs/report-figures RF-9 — 찾은 수 · 그림 칸으로 들어간 수 · 못 들어간 수와 까닭). 그림이 없던
            # 보고서는 칸이 없다(사건에 없으면 걷는다 — 다단 심의는 마지막 단의 것).
            if isinstance(data.get("figures"), dict):
                job["report_figures"] = data["figures"]
            else:
                job.pop("report_figures", None)
        elif kind == "plain":
            job["plain"] = data.get("text") or data.get("content")
        elif kind == "commentary":
            # 의장 해설(HWAXPortal docs/delib-breadth W3) — 결정문 끝에도 절로 붙어 있다. 어느 모델이 지었는지(by — claude · llm)를 칸으로 남긴다.
            job["commentary"] = {"text": data.get("text"), "model": data.get("model"), "by": data.get("by")}
        elif kind == "turn":
            # 좌석 발언. 이것이 없으면 결과만 있고 과정이 없는 심의가 된다(이어하기·원장 제출의 재료).
            # say 는 화면용으로 줄인 글이고, 줄였을 때는 줄이지 않은 발언이 say_full 로 함께 온다(transcript 가
            # 가려 내준다). 상한을 둔다 — 21석×6R 이 수십만 자라 원장 파일이 커진다(say_full 은 좁은 창에서
            # DELIB_TRANSCRIPT_CLIP 까지, 넓은 창은 끊지 않는다 — 보통의 21석 6라운드는 0.4M 자쯤이다).
            t = job.setdefault("turns", [])
            if len(t) < TURN_MAX:
                t.append({k: v for k, v in data.items() if k != "kind"})
            elif len(t) == TURN_MAX:
                t.append({"note": f"전사 상한 {TURN_MAX}턴 초과{_CAP_NOTE_TAIL}"})
                # 전사 안의 note 한 줄로는 deliberate_status 를 보는 호출자가 모른다 — 경고로도 한 번 알린다.
                job["warnings"] = (job.get("warnings") or [])[-9:] + [f"전사 상한 {TURN_MAX}턴 초과{_CAP_WARN_TAIL}"]
                job["warnings_total"] = int(job.get("warnings_total") or 0) + 1
        elif kind == "checkpoint":
            job["checkpoint"] = {k: v for k, v in data.items() if k != "kind"}
        elif kind == "insight":
            # 과제 인사이트의 카드 거리(HWAXPortal docs/project-insight-graph M2 · contracts §2) — 단마다 하나다(같은 단을 다시 내면 덮는다 — 제자리
            # 이어하기가 끝난 단을 다시 내도 하나). 포털이 끝난 잡 창구(app GET /insights/cards)로 읽어 들인다.
            stage = str(data.get("stage") or "default")
            job.setdefault("insights", {})[stage] = {k: v for k, v in data.items() if k != "kind"}
        elif kind == "evidence" and data.get("included") is False:
            # 좌석에 **주지 않은** 근거. 웹은 근거 패널에 카드로 뜨지만 MCP 호출자가 보는 것은
            # 이 원장뿐인데, 근거 카드를 통째로 안 적고 있었다 — 본문 키가 달라 근거 25건이
            # 전부 버려진 심의가 끝까지 돌았고 호출자는 결정문을 받고도 몰랐다(2026-10-07).
            # 좌석에 준 카드는 싣지 않는다(근거 본문만큼 원장이 커진다).
            ex = job.setdefault("evidence_omitted", [])
            txt = str(data.get("text") or "")
            # 잘랐으면 표식을 붙인다 — 없으면 호출자는 꼬리가 원래 없던 줄 안다.
            if len(txt) > OMITTED_TEXT_MAX:
                txt = txt[:OMITTED_TEXT_MAX] + f"… (앞 {OMITTED_TEXT_MAX}자만 · 전체 {len(txt):,}자)"
            # 그 상한을 바꾸는 설정 이름(knob) — 카드 글에는 없다(웹 사용자가 읽는 글이라 엔진이 따로
            # 싣는다). 호출자가 그 이름을 볼 곳은 여기뿐이라 붙여 둔다. 자른 **뒤에** 붙여야 안 잘린다.
            if data.get("knob"):
                txt += f" (설정 {data['knob']})"
            row = {"source": str(data.get("source") or ""), "text": txt}
            if len(ex) < OMITTED_MAX:
                ex.append(row)
            else:
                # 상한 뒤 — [머리 OMITTED_MAX 건] [안내 한 줄] [마지막 OMITTED_TAIL 건] 모양으로 둔다(온 순서 그대로).
                over = job["evidence_omitted_over"] = int(job.get("evidence_omitted_over") or 0) + 1
                tail = (ex[OMITTED_MAX + 1:] + [row])[-OMITTED_TAIL:]
                gap = over - len(tail)
                ex[OMITTED_MAX:] = [{"note": f"상한 {OMITTED_MAX}건 초과 — 그 뒤로 온 {over}건 중 "
                                             + (f"{gap}건은 기록하지 않고 " if gap else "")
                                             + f"마지막 {len(tail)}건만 아래에 남긴다"}] + tail
    elif event == "status":
        step = data.get("step")
        if step:
            # 설정 이름(knob)은 좌석에 주지 않은 카드와 같다 — 화면 글에는 없고 여기서 붙인다.
            step = str(step) + (f" (설정 {data['knob']})" if data.get("knob") else "")
            job["step"] = step
            job["steps"] = (job.get("steps") or [])[-29:] + [step]
            # 창(최근 30줄) 밖으로 밀려난 줄이 있는지 호출자가 알게 전체 수를 센다. 경고도 같다.
            job["steps_total"] = int(job.get("steps_total") or 0) + 1
    elif event == "result":
        content = data.get("content")
        if content:
            job["result_text"] = content
        if data.get("tool_mode") in ("tools", "evidence_only"):      # 외부 응답자 심의만 싣는다 — 실제로 돈 길
            job["tool_mode"] = data["tool_mode"]
        if isinstance(data.get("task"), dict):                       # 심의가 아닌 잡(TASK_KINDS)의 구조화된 결과 — 심의 엔진은 이 칸을 내지 않는다
            job["task_result"] = data["task"]
    elif event == "error":
        # 설정 이름(knob)은 여기서 붙인다(상태줄·카드·경고와 같다).
        job["error"] = (str(data.get("message") or "알 수 없는 오류")
                        + (f" (설정 {data['knob']})" if data.get("knob") else ""))
    elif event == "warning":
        # 설정 이름(knob)은 상태줄·카드와 같다 — 화면 글에는 없고 여기서 붙인다.
        job["warnings"] = (job.get("warnings") or [])[-9:] + [
            str(data.get("message") or "") + (f" (설정 {data['knob']})" if data.get("knob") else "")]
        job["warnings_total"] = int(job.get("warnings_total") or 0) + 1


async def _index_off_loop(job: dict, evidence) -> None:
    """큰 근거의 낱말 색인을 스레드에서 짓는다(delib_verify.index — CPU 를 쓰는 정규식이 이벤트 루프를 붙잡지 않게, 반대 검토 H1). 못 지으면 색인
    없이 간다(대조가 '근거 항목 출처는 모른다' 로 말한다)."""
    import delib_verify  # noqa: PLC0415
    try:
        job["evidence_index"] = await asyncio.to_thread(delib_verify.index, evidence)
    except Exception:  # noqa: BLE001 — 색인이 심의를 막지 않는다
        log.exception("[delib-job %s] 근거 색인을 짓지 못했다 — 색인 없이 간다", job["id"])
    finally:
        job.pop("evidence_index_pending", None)


async def _drive(job: dict, gen, index_ev=None) -> None:
    """생성기를 끝까지 소비한다. 구독자가 없어도 완주해야 저장(대화·보고서)까지 간다.

    반영한 사건은 진행 일지에도 한 줄씩 적는다(HA-09 S0) — 원장은 끝날 때 쓰는데, 프로세스가 죽으면 그 finally 가 돌지 않는다. 엔진은 같은
    일지에 재개 자료(e:*)를 덧붙인다 — 일지를 이 태스크의 문맥 변수(delib_resume.journal)에 건다(HA-09 S1). 제자리 이어하기면 되살릴 재개
    자료(delib_resume.restore — start 가 이 태스크의 문맥에만 건다)를 새 일지 머리 뒤에 먼저 옮겨 쓴다."""
    res = delib_resume.restore.get()
    mine = res is not None and res.job_id == job["id"]
    jr = _Journal(job["id"], carry=res.carry if mine else ())
    jr.seen = res.seen() if mine else None
    _JOURNALS[job["id"]] = jr
    tok = delib_resume.journal.set(jr)
    try:
        if index_ev is not None:
            await _index_off_loop(job, index_ev)
        async for chunk in gen:
            ev, data = _parse_sse(chunk)
            if jr.again(ev, data):
                # 끊긴 자리(라운드 · 결정문 단계)에서 끊기기 전에 원장에 실린 알림을 이은 실행이 같은 일을 다시 하며 또 냈다 — 다시 싣지 않는다(HA-09).
                # 종전엔 그 자리의 재개 자료 줄(e:gather · e:round_end · e:decision …)보다 먼저 원장에 닿은 알림(기준일 · not_visible · 그림 판독 ·
                # 조회 상한 · 라운드 머리 · 의장 전사 상한 카드와 경고)이 두 번 실렸다.
                continue
            turns_before = len(job.get("turns") or [])
            _apply(job, ev, data)
            job["updated_at"] = _now()
            jr.event(ev, data, job["updated_at"], turns_before)
            if ev == "delib" and data.get("kind") == "personas" and _PENDING:
                _pump()     # 좌석이 앉았다 — 어림보다 적으면 줄 선 잡이 들 자리가 났다(좌석 합 상한)
    except asyncio.CancelledError:
        if _CLOSING:
            # 서버가 내려가며 접혔다(정상 종료 — 루프가 남은 태스크를 취소한다). 사람이 접은 것이 아니다 — interrupted 로 남기고 시작 인자
            # 파일을 둔다(이어하기 — R3). 종전엔 '취소됨' 으로 남아, 재기동 한 번이 사람이 접은 것과 같아 보였다.
            _mark_interrupted(job, jr.track)
        else:
            job["status"] = "cancelled"
            job["error"] = "취소됨"
        raise
    except Exception as exc:  # noqa: BLE001 — 태스크 안 예외는 아무도 await 안 하면 무음이다
        log.exception("[delib-job %s] 심의 태스크 오류", job["id"])
        job["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        delib_resume.journal.reset(tok)
        jr.close()
        _JOURNALS.pop(job["id"], None)
        job["finished_at"] = _now()
        job["updated_at"] = job["finished_at"]
        job.pop("finishing", None)          # 끝난 잡에는 접기 막음이 없다(원장에 남기지 않는다)
        if job["status"] == "running":
            job["status"] = "error" if job.get("error") else "done"
        if not _closed_elsewhere(job):      # 다른 프로세스가 이미 고친 원장(재기동이 겹쳤다)은 덮지 않는다 — 시작 인자 파일 · 진행 일지도 그쪽 것이다
            _persist(job)
            if job["status"] != "interrupted":
                _drop_args(job["id"])       # 시작 인자 파일 · 진행 일지 — 원장을 쓴 **다음** 지운다(그 사이에 죽으면 원장이 끝난 잡이라 접지 않는다)
        _WROTE.pop(job["id"], None)        # 끝 쓰기 뒤에는 이 프로세스가 이 원장을 다시 쓰지 않는다(이어하기 표지는 새 잡의 일이다)
        _TASKS.pop(job["id"], None)
        _prune()
        _pump()      # 자리가 났다 — 끝났든 접혔든 터졌든. 상태를 바꾼 **같은 걸음에서** 넘겨준다


def _entry(spec: dict):
    """잡 종류의 진입 함수 — 늦게 import 한다(deliberation 이 app 을 다시 부르는 순환을 피한다)."""
    from deliberation import run_deliberation, run_sim_deliberation, run_test_plan  # noqa: PLC0415
    return {"general": run_deliberation, "sim": run_sim_deliberation, "test-plan": run_test_plan}[spec["engine"]]


def insight_armed(job: dict) -> bool:
    """이 잡이 과제 인사이트의 카드 거리를 짓나 — 주제가 확인(confirmed) · 주장(claimed)이고 리스크 심사 계열이 아니다(HWAXPortal
    docs/project-insight-graph contracts §1). 주제가 없거나 none 이면 짓지 않는다(과제 대상이 아닌 질문은 카드가 없다 — PLAN §3.4)."""
    import delib_subject  # noqa: PLC0415 — 주제 모듈은 늦게 읽는다(이 모듈의 다른 늦은 import 와 같다)
    s = job.get("subject")
    return (isinstance(s, dict) and s.get("sp_state") in (delib_subject.CONFIRMED, delib_subject.CLAIMED)
            and not delib_subject.risk_family(job.get("chair_template"), job.get("started_by")))


def _make_spawn(app, job: dict, entry, q: str, groups: list, opts: dict, user_email: str, user_pat: str, ext_kw: dict, ctx):
    """잡을 띄울 때 부를 것 — 시작(start)과 재기동 뒤 다시 세우기(_requeue)가 같은 것을 만든다. 주제를 단 잡이면(insight_armed) 그 태스크 문맥에
    과제 인사이트 무장 표지를 건다 — 줄 · 다시 세우기 · 제자리 이어하기가 다 이 자리를 지난다."""
    if insight_armed(job):
        from deliberation import INSIGHT_ARM, INSIGHT_CARRY  # noqa: PLC0415 — 순환 import 회피(_entry 와 같다)
        ctx.run(INSIGHT_ARM.set, True)
        ctx.run(INSIGHT_CARRY.set, {"tools": [], "untracked": []})   # 이 잡의 단 사이 잇기(다단 심의의 뒤 단이 앞 단의 근거를 담는다)

    def spawn() -> asyncio.Task:
        gen = entry(app, q, groups, opts or None, user_email, user_pat, None, **ext_kw)
        ctx.run(call_trace.tag, job=job["id"])   # 호출 추적 — 이 잡의 LLM·도구 호출에 잡 id(꺼져 있으면 아무것도 안 한다)
        # 사람별 LLM 토큰 · 누구의 일 — 이 잡의 호출은 잡 주인의 심의다(HWAXPortal docs/ops-dashboard OD-52 · OD-53)
        ctx.run(usage_tokens.tag, user=user_email or "", kind="delib")
        # 큰 근거의 낱말 색인(start 가 미룬 것 — evidence_index_pending)은 이 잡 태스크가 스레드에서 짓는다
        index_ev = (opts or {}).get("evidence") if job.get("evidence_index_pending") else None
        return ctx.run(asyncio.create_task, _drive(job, gen, index_ev=index_ev), name=f"delib-job-{job['id']}")
    return spawn


def _admission(delib_opts, user_email: str, owner: str = "") -> tuple:
    """동시 한도 판정 — (외부 응답자인가, 과제 주인, 도는 GLM 잡 수, 한도, 손잡이 이름, 신원, 그 사람의 도는 잡, 셀 사람, 걸린 상한 글들). start 가 거절 ·
    줄 세우기를 가르고, 묶음이 띄우기 전에 '지금 받나' 를 묻는다(accepts — 같은 판정을 두 벌 두지 않는다, HWAXPortal docs/request-1117 2차 검토 5)."""
    from deliberation import _wants_external  # noqa: PLC0415 — 아래의 늦은 import 와 같은 까닭(순환 방지)
    external = _wants_external(delib_opts)
    x_owner = str(owner or user_email or "").strip().lower() if external else ""
    total = _glm_running_count()
    lim = limits()          # 판정 때마다 읽는다(R4) — 박스 파일이 env 위에 덮인다
    _mr, _pu = lim["max_running"], lim["max_running_per_user"]
    # 거절 문구가 말하는 손잡이 — 값이 덮개에서 왔으면 덮개다(env 이름을 대면 그 값을 고쳐도 안 바뀐다).
    _knob = {k: ("박스 덮개 POST /limits" if lim["source"][k] == "file" else env)
             for k, env in (("max_running", "DELIB_JOB_MAX_RUNNING"), ("max_running_per_user", "DELIB_JOB_MAX_RUNNING_PER_USER"),
                            ("queue_max", "DELIB_JOB_QUEUE_MAX"), ("max_seats_running", "DELIB_JOB_MAX_SEATS_RUNNING"))}
    me = (user_email or "").strip().lower()
    mine = _external_running_of(x_owner) if external else _running_of(me)
    who = x_owner if external else me
    # 어느 상한에 걸렸는지 말한다 — 사용자별이면 제 것을 접으면 풀리고, 전역뿐이면 기다려야 한다.
    hit = []
    if external:
        if x_owner and len(mine) >= EXTERNAL_PER_OWNER:
            hit.append(f"외부 응답자 심의 주인마다 {EXTERNAL_PER_OWNER}건 — GLM 심의 자리와는 따로다")
    else:
        if total >= _mr:
            hit.append(f"전역 {_mr}건 — {_knob['max_running']}")
        if me and len(mine) >= _pu:
            hit.append(f"사용자별 {_pu}건 — {_knob['max_running_per_user']}")
        _sc = lim["max_seats_running"]
        if _sc > 0 and total > 0:
            _w, _sr = _seats_est(dict(delib_opts or {})), seats_running()
            if _sr + _w > _sc:
                hit.append(f"좌석 합 {_sc}석(도는 {_sr}석 + 이 심의 {_w}석 어림) — {_knob['max_seats_running']}")
    return external, x_owner, total, lim, _knob, me, mine, who, hit


def accepts(user_email: str, owner: str = "", delib_opts=None) -> bool:
    """start 가 지금 이 사람의 새 잡을 받나 — 새 심의 멈춤이 아니고, 상한에 안 걸렸거나 걸려도 줄에 자리가 있다(start 의 거절 두 갈래와 같은 판정).
    줄이 찼어도 상한에 안 걸린 사람은 받는다 — 남이 줄을 채워 이 사람의 묶음이 굶지 않게."""
    if _paused():
        return False
    *_rest, lim, _knob, _me, _mine, _who, hit = _admission(delib_opts, user_email, owner)
    return not hit or (lim["queue_max"] > 0 and len(_PENDING) < lim["queue_max"])


def start(app, job_kind: str, question: str, *, groups: list | None = None,
          delib_opts: dict | None = None, user_email: str = "", user_pat: str = "", owner: str = "",
          owner_aff: str = "", resume: "delib_resume.Resume | None" = None, subject: dict | None = None,
          refs: dict | None = None, batch: dict | None = None, dry_run: bool = False) -> dict:
    """심의를 백그라운드로 시작하고 잡 레코드를 즉시 돌려준다.

    resume 은 제자리 이어하기(HA-09 S1 · 사용자 결정 10-31 A-2 (가))의 재개 상태다 — MCP 입구(mcp_server._resume)가 주인의 일지에서 만들어
    **키워드로만** 넘긴다(요청 손잡이 delib_opts 로는 받지 않는다 — 받으면 남의 잡 id 로 그 사람의 재개 자료를 읽는 길이 된다). 주면 새 잡을
    만들지 않고 끊긴 그 잡(resume.job_id)을 같은 줄 규칙으로 다시 세우고(_reopen), 그 잡의 태스크 문맥에만 재개 상태를 건다 — 엔진이 끝난
    라운드를 되살린다. 상한 · 멈춤 · 거절 판정은 새 잡과 같다(걸리면 그 잡은 끊긴 채 그대로다).

    돌려주는 잡의 status 는 running(곧바로 시작했다)이거나 queued(자리가 없어 줄을 섰다 — 자리가 나면
    스스로 시작한다)다. 줄까지 찼으면(또는 QUEUE_MAX 가 0 이면) RuntimeError 로 거절한다.

    job_kind 는 JOBS 의 키(별칭 허용). 진입 함수는 여기서 늦게 import 한다 —
    deliberation 모듈이 app.py 를 다시 부르는 순환을 피한다.

    ⚠ 웹과 같은 조합을 만든다 — 트리거(어느 run_*)와 chair_template 을 한 곳에서 세운다.
    호출자가 준 delib_opts 위에 Job 표의 chair/opts 를 **덮어쓴다**(Job 이 정본).

    owner 는 외부 응답자 심의(delib_opts.llm=external)의 과제 주인이다 — MCP 호출자 길이 게이트웨이 헤더를 푼 이름을 준다
    (external_llm.header_owner). 비우면 user_email 이다. 잡 기록의 주인(user)은 user_email 그대로다.

    subject 는 서버가 꼴을 보고 SP 과제 key 를 다시 확인한 심의 주제다(delib_subject.confirm — HWAXPortal docs/project-insight-graph M1). 주면
    잡 기록의 subject 칸에 싣고(제자리 이어하기로 다시 연 잡이면 그 잡에), 안 주면 그 칸을 만들지 않는다 — 주제가 없는 심의의 원장은 종전 그대로다.
    요청 손잡이(delib_opts)로는 받지 않고 엔진에도 넘기지 않는다 — 부르는 쪽이 확인 상태를 지어내지 못하고, 결정문 · 보고서에 주제가 실리지 않는다.

    refs 는 근거 참조를 푼 결과다(delib_refs.resolve — HWAXPortal docs/request-1117 DL-01). delib_opts 의 evidence 는 이미 펼친 목록이고, 주면 풀이
    기록(refs — 본문 없음)을 잡 원장 evidence_refs 에, 빠진 참조의 까닭(omitted)을 evidence_omitted 맨 앞에 싣는다. 새 잡에만 쓴다(제자리 이어하기는
    그 잡의 기록 그대로다). 안 주면 원장은 종전 그대로다.

    batch 는 심의 묶음이 띄우는 잡의 표지 {id, key, token} 다(delib_batch — DL-02). 새 잡의 원장 · 목록 색인 batch 칸에 싣는다(요청 손잡이로는 받지
    않는다 · 엔진에 넘기지 않는다). 안 주면 칸이 없다.

    dry_run 이면 검사만 한다 — 멈춤 · 동시 한도는 보지 않고, 인자를 엔진이 읽는 대로 읽고 거절 규칙(봉인 · 기준일 · 외부 응답자)과 잡 꼴 짓기(좌석 어림 ·
    역할)까지 돌린 뒤 원장 · 줄 · 파일에 아무것도 남기지 않고 그 꼴을 돌려준다. 묶음이 항목을 받을 때 쓴다(반대 검토 M1 — 띄울 때 터지는 인자를 먼저
    거절한다)."""
    j = resolve_job(job_kind)
    spec = JOBS[j]
    q = (question or "").strip()
    if not q:
        raise ValueError("question 이 비어 있다 — 심의할 화두가 필요하다")
    paused = None if dry_run else pause_info()       # 새 심의 멈춤(R1) — 시작 · 이어하기 모두 여기를 지난다
    if paused:
        raise DelibPaused(paused)
    # ⚠ 거절 문구에 **남의 job_id 를 싣지 않는다.** 종전엔 진행 중인 잡 id 를 전부 찍었는데,
    #   deliberate_cancel·deliberate_result 는 id 만 받으므로 거절당한 사람이 남의 심의를 들여다보고
    #   접을 수 있었다(S26U 피드백 1-9). 제 것만 보여 준다 — 접을 수 있는 것도 그것뿐이다.
    #   신원 없는 호출(서비스 계정)끼리도 서로 남이다 — 빈 이름이 같다고 한 사람으로 묶지 않는다.
    #   그래서 사용자별 상한도 신원 있는 호출에만 건다(없는 호출은 전역 상한만 받는다).
    # 외부 응답자 잡(delib_opts.llm=external)은 GLM 자리(전역·사용자별) 대신 주인마다 EXTERNAL_PER_OWNER 건이다 — 어느 몫을 셀지 먼저
    # 가린다. 주인은 과제를 받는 사람이다(owner — 비면 user_email, 엔진과 같게 공백·대소문자만 맞춘다).
    external, x_owner, total, lim, _knob, me, mine, who, hit = _admission(delib_opts, user_email, owner)
    _mr, _pu, _qm = lim["max_running"], lim["max_running_per_user"], lim["queue_max"]
    # 상한에 걸려도 줄에 자리가 있으면 거절하지 않는다(아래에서 줄을 세운다). 거절은 줄을 끈 박스
    # (QUEUE_MAX=0 — 종전 문구 그대로)와 줄까지 찬 때뿐이다. 줄이 찼어도 상한에 안 걸린 사람은 막지 않는다.
    # '전체 n/상한' 은 GLM 자리의 수다 — 외부 응답자 잡의 거절 문구에는 싣지 않는다.
    if hit and _qm <= 0 and not dry_run:
        raise RuntimeError(
            f"동시 실행 상한에 걸렸다({' · '.join(hit)}) — "
            + (f"내 진행 중 {len(mine)}건{' ' + ', '.join(mine) if mine else ''}" if who
               else "신원 없는 호출이라 내 심의를 가려 보여 줄 수 없다")
            + ("" if external else f" · 전체 {total}/{_mr}") + ". "
            + ("내 심의가 끝난 뒤 다시 하거나 deliberate_cancel 로 내 것 하나를 접어라." if mine
               else "진행 중인 심의가 끝난 뒤 다시 하라."))
    if hit and len(_PENDING) >= _qm and not dry_run:
        waiting = [x["job_id"] for x in queue_state(me)["mine"]]
        raise RuntimeError(
            f"동시 실행 상한에 걸렸고({' · '.join(hit)}) 대기열도 찼다"
            f"({len(_PENDING)}/{_qm}건 — {_knob['queue_max']}) — "
            + (f"내 진행 중 {len(mine)}건{' ' + ', '.join(mine) if mine else ''}"
               f" · 내 대기 {len(waiting)}건{' ' + ', '.join(waiting) if waiting else ''}" if who
               else "신원 없는 호출이라 내 심의를 가려 보여 줄 수 없다")
            + ("" if external else f" · 전체 진행 {total}/{_mr}") + ". "
            + ("줄이 빠진 뒤 다시 하거나 deliberate_cancel 로 내 것 하나를 접어라." if mine or waiting
               else "줄이 빠진 뒤 다시 하라."))

    from deliberation import (_INT_KEYS, _SEALED_UNSUPPORTED, _as_of_refusal, _external_refusal,  # noqa: PLC0415
                              _resolve_opts, _role_req_max, _seal, _seat_key, _started_by)
    entry = _entry(spec)

    opts = dict(delib_opts or {})
    # 심의 주제는 키워드(subject)로만 받는다 — 요청 손잡이(MCP advanced 는 통째로 합쳐진다 · 시작 인자 파일)에 실어 와도 버린다. 남기면 확인되지 않은
    # 주제가 엔진(결정문 · RA 보고서 · 위키 원천의 길)과 원장의 손잡이 메아리(opts)에 들어간다(HWAXPortal docs/project-insight-graph PG-21).
    opts.pop("subject", None)
    if spec.get("chair"):
        opts["chair_template"] = spec["chair"]
    opts.update(spec.get("opts") or {})
    # 봉인(sealed) — 닫는 것은 엔진이다(_resolve_opts). 여기서는 잡 기록에 **실제로 걸린 값**이 남게
    # 닫힌 사본을 적는다. 엔진에는 호출자가 보낸 그대로 넘긴다 — 무엇을 열려다 닫혔는지를 엔진이
    # 화면과 원장에 남기려면 원래 값을 봐야 한다. 다단 엔진은 봉인이 서지 않으니 잡을 만들기 전에 막는다.
    applied, _ = _seal(opts)
    if applied.get("sealed") and spec["engine"] != "general":
        raise ValueError(_SEALED_UNSUPPORTED)
    # 손잡이는 엔진이 **읽은 값**으로 적는다. 보낸 값을 그대로 적으면 못 읽어 기본값으로 돈 것("끔")이나
    # 상한에서 줄인 것(rounds=99)이 걸린 값처럼 남는다 — 호출자가 손잡이를 끈 줄 아는 그 기록이 된다.
    # 근거 본문은 빼고 읽힌다(여기서 맞춰 자를 까닭이 없다 — 기록에는 건수만 남는다).
    _read = _resolve_opts({k: v for k, v in applied.items() if k != "evidence"})
    # timeout_s 도 같다 — 상한에서 죈 값을 적는다(보낸 20000 이 걸린 것처럼 남지 않게). 이어하기가 이 값을 넘긴다.
    # knowledge_query 도 같다 — 못 읽어 버린 좌석 항목을 센 수가 남지 않게. as_of(기준일)도 엔진이 읽은 값으로 적는다(틀린 꼴은 아래에서 거절한다).
    applied = {**applied, **{k: getattr(_read, k) for k in applied
                             if k in _INT_KEYS or k in ("voc", "timeout_s", "knowledge_query", "as_of")}}
    # 기준일(advanced.as_of)이 틀린 꼴이면 잡을 만들기 전에 거절한다 — 보낸 값으로 본다(위 applied 는 엔진이 읽은 값이라 틀린 꼴은 이미 비었다).
    # 외부 응답자(advanced.llm=external) — 받을 수 없으면(꺼진 서버·반출 동의 표지 없음·신원 없음) 잡을 만들기 전에 거절한다.
    # 받으면 잡 기록에 판단 LLM 을 적는다.
    _refused = _as_of_refusal(opts) or _external_refusal(app, applied, owner or user_email)
    if _refused:
        raise ValueError(f"{_refused['code']}: {_refused['message']}")
    if _read.llm == "external":
        applied = {**applied, "llm": "external"}
    elif "llm" in applied:
        applied = {**applied, "llm": _read.llm}

    job_id = resume.job_id if resume is not None else f"{j}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    job = _reopen(resume) if resume is not None else {
        # 좌석이 앉기 전의 어림 — 좌석 합 상한(max_seats_running)이 앉을 때까지 이 수로 센다(앉으면 seats 의 수).
        "seats_est": _seats_est(opts),
        "id": job_id, "job": j, "kind": j, "label": spec["label"], "question": q,
        "chair_template": opts.get("chair_template"), "opts": _opts_echo(applied),
        "status": "queued", "stage": "queued", "step": "", "steps": [],
        "seats": [], "round": 0, "total_rounds": None,
        # 호출자가 준 좌석 역할 — **줄이지 않은 것**(엔진이 읽는 상한까지). seats 는 엔진의 personas 이벤트에서
        # 오는데 그 역할은 소개 카드용 앞 280자뿐이다. 이어하기는 좌석을 여기서 되넘기므로, 레지스트리에 없는
        # 좌석(호출자가 지어 준 키 — 엔진이 원본을 다시 읽어 올 데가 없다)은 그 280자가 역할이 됐다.
        # seats 는 화면·목록이 읽는 모양이라 그대로 두고 역할 전문만 따로 적는다(mcp_server._carry_seats).
        # 길이는 엔진이 받는 것과 같다(_role_req_max — 좁은 창 2,000자, 넓은 창 창에서 유도). 종전엔 넓은 창에서도 2,000자로
        # 적어, 엔진은 전문을 받았는데 이어하기는 2,000자로 되넘겼다.
        "seat_roles": {_seat_key(p): str(p["role"])[:_role_req_max()]
                       for p in (opts.get("personas") or [])
                       if _seat_key(p) and isinstance(p.get("role"), str) and p["role"]},
        "decision": None, "result_text": None, "report_id": None, "plain": None,
        "turns": [], "checkpoint": None,
        "error": None, "warnings": [], "evidence_omitted": [],
        "started_at": None, "updated_at": _now(), "finished_at": None,
        "user": user_email or "",
        # 잡을 연 사람의 소속(게이트웨이가 실어 준 포털 원장의 그때 값) — 같은 소속 열람(can_read)이 이것과 견준다(결정 6, 10-18).
        "owner_aff": str(owner_aff or "").strip(),
        # 누가 띄웠나(M3.md #26) — app 이면 카드 대조 관문의 절반 판정에 세지 않는다(running_human_count).
        "started_by": _started_by(opts.get("started_by")),
        # 외부 응답자 잡만 — 과제를 받는 주인. 그 잡의 자리(주인마다 EXTERNAL_PER_OWNER 건)를 이 이름으로 센다(_pump). tool_mode 는
        # 좌석 자유 조회의 길(tools — 글 왕복 · evidence_only) — 여기서는 요청으로 적고, 엔진의 result 프레임이 실제로 돈 길로 고쳐 적는다.
        **({"task_owner": x_owner, "tool_mode": "tools" if _read.free_tools else "evidence_only"}
           if _read.llm == "external" else {}),
    }
    if subject is not None:
        job["subject"] = subject
    if dry_run:
        return job
    if refs is not None and resume is None:
        job["evidence_refs"] = list(refs.get("refs") or [])
        job["evidence_omitted"] = list(refs.get("omitted") or [])[:OMITTED_MAX] + list(job.get("evidence_omitted") or [])
    if batch is not None and resume is None:
        job["batch"] = {k: str(batch.get(k) or "") for k in ("id", "key", "token")}
    if resume is None and isinstance(opts.get("evidence"), list) and opts["evidence"]:
        # 근거 항목마다 낱말 색인(수 · ID · 부품 번호 · 넷 이름의 지문 — 본문 · 낱말 글자는 남기지 않는다) — 결정문 원천 대조(deliberate_verify,
        # HWAXPortal docs/request-1117 DL-04)가 끝난 뒤에도 '그 값이 든 근거 항목' 을 말하게. 근거 본문은 시작 인자 파일과 함께 끝나면 지워진다.
        # 작은 근거만 이 자리에서 짓는다 — 큰 근거는 잡 태스크가 이벤트 루프 밖(스레드)에서 짓는다(_drive — 반대 검토 H1).
        import delib_verify  # noqa: PLC0415 — 늦은 import(deliberation 을 읽는다 — 위의 늦은 import 와 같다)
        if delib_verify.scan_chars(opts["evidence"]) <= delib_verify.INDEX_SYNC_CHARS:
            job["evidence_index"] = delib_verify.index(opts["evidence"])
        else:
            job["evidence_index_pending"] = True
    _JOBS[job_id] = job
    # 시작 인자 파일(R2 · R3) — 줄이 재기동을 넘기고 끊긴 잡이 이어 돈다. 토큰을 쥔 잡은 적지 않는다(MCP 잡은 애초에 토큰이 없다).
    job["durable"] = (not user_pat) and _write_args(job_id, {
        "job_kind": j, "question": q, "groups": list(groups or []), "opts": opts,
        "user_email": user_email or "", "owner": owner or "", "owner_aff": owner_aff or ""})
    # 누구든 줄 끝에 세운 다음 줄을 한 번 돌린다 — 자리가 있으면 그 자리에서 곧바로 뜬다(종전과 같다).
    # 띄우는 곳을 _pump 하나로 두어야 '먼저 선 잡보다 방금 온 잡이 먼저 뜬다' 가 생기지 않는다.
    # ⚠ 태스크는 **이 요청의 컨텍스트에서** 만든다. 태스크는 만든 자리의 컨텍스트 변수를 물려받는데, 줄 선
    #   잡은 앞 심의의 뒷정리 안에서 뜬다 — 그대로 만들면 앞 심의가 세운 요청 단위 표식(자격 강등
    #   _pat_degraded · 유령 ID 출처 _turn_ids)을 달고 돈다. 곧바로 뜨는 잡은 종전과 같은 컨텍스트다.
    groups, ctx = list(groups or []), contextvars.copy_context()
    if resume is not None:
        ctx.run(delib_resume.restore.set, resume)      # 이 잡의 태스크만 재개 상태를 본다(요청 문맥에는 걸지 않는다)
    # 외부 응답자 잡은 과제 주인과 잡 id(과제 머리의 job_id — 워크플로가 맡은 잡의 과제만 답한다)를, 위키에 남기는 잡(delib_opts.wiki —
    # HWAXPortal docs/mxwp-wiki P8)은 잡 id(원천 열쇠)와 시작한 사람의 소속(범위)을 따로 넘긴다. 둘 다 아니면 진입 호출은 종전 그대로다.
    ext_kw = {"owner": owner or user_email, "job_id": job_id} if _read.llm == "external" else {}
    if _read.wiki:
        ext_kw.update(job_id=job_id, affiliation=str(owner_aff or "").strip())
    spawn = _make_spawn(app, job, entry, q, groups, opts, user_email, user_pat, ext_kw, ctx)
    _PENDING[job_id] = (job, spawn)
    _pump()
    if job["status"] == "queued":
        job["queued_at"] = job["updated_at"]
        _persist(job)       # 재기동하면 이 기록으로 '줄이 사라졌다' 를 알린다(reap_orphans)
        log.info("[delib-job %s] 대기 %d번째 job=%s q=%.60s", job_id, len(_PENDING), j, q)
    return job


def _task_spawn(app, job: dict, spec: dict, text: str, groups: list, opts: dict, user_email: str):
    """심의가 아닌 잡을 띄울 때 부를 것 — start_task 와 재기동 뒤 다시 세우기(_requeue)가 같은 것을 만든다. 태스크는 그 요청의 문맥 사본에서
    만든다(start 와 같은 까닭 — 줄 선 잡이 앞 잡의 뒷정리 안에서 뜰 때 그 잡의 표식을 물려받지 않게)."""
    ctx = contextvars.copy_context()

    def spawn() -> asyncio.Task:
        gen = spec["entry"](app, text, list(groups or []), dict(opts or {}), user_email)
        ctx.run(call_trace.tag, job=job["id"])
        ctx.run(usage_tokens.tag, user=user_email or "", kind="other")
        return ctx.run(asyncio.create_task, _drive(job, gen), name=f"task-job-{job['id']}")
    return spawn


def start_task(app, kind: str, text: str, *, groups: list | None = None, opts: dict | None = None, user_email: str = "",
               owner_aff: str = "") -> dict:
    """심의가 아닌 잡(TASK_KINDS — 위임)을 백그라운드로 시작하고 잡 기록을 곧바로 돌려준다 — status 는 running 이거나 queued(그 종류의 상한이 차서
    줄을 섰다 — 자리가 나면 스스로 시작한다). 심의와 같은 원장 · 줄 · 새 심의 멈춤 · 시작 인자 파일(줄이 재기동을 넘긴다)을 쓴다. 줄까지 찼으면
    RuntimeError, 멈춤이면 DelibPaused, 꺼진 종류면 ValueError."""
    spec = _KINDS.get(kind)
    if spec is None:
        raise ValueError(f"이 서버에서 {kind} 가 꺼져 있다")
    q = (text or "").strip()
    if not q:
        raise ValueError("맡길 일이 비어 있다")
    paused = pause_info()
    if paused:
        raise DelibPaused(paused)
    me = _norm(user_email)
    k_all, k_user = spec["caps"]()
    mine = _kind_running(kind, me)
    hit = ([f"사람마다 {k_user}건"] if me and len(mine) >= k_user else []) + (
        [f"전체 {k_all}건"] if len(_kind_running(kind)) >= k_all else [])
    lim = limits()
    if hit and (lim["queue_max"] <= 0 or len(_PENDING) >= lim["queue_max"]):
        # 거절 문구에는 내 잡만 싣는다(start 와 같은 까닭 — 남의 job_id 로 남의 일을 들여다보지 못하게)
        waiting = [jid for jid, (j, _s) in _PENDING.items() if me and _owner(j) == me]
        raise RuntimeError(f"{spec['label']} 상한에 걸렸고({' · '.join(hit)}) 줄도 찼다({len(_PENDING)}/{lim['queue_max']}건) — 내 진행 중 "
                           f"{len(mine)}건{' ' + ', '.join(mine) if mine else ''} · 내 대기 {len(waiting)}건. 끝난 뒤 다시 하거나 내 것을 접어라.")
    job_id = f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    job = {"id": job_id, "job": kind, "kind": kind, "label": spec["label"], "question": q, "chair_template": None,
           "opts": _opts_echo(dict(opts or {})), "status": "queued", "stage": "queued", "step": "", "steps": [],
           "seats": [], "round": 0, "total_rounds": None, "decision": None, "result_text": None, "report_id": None, "plain": None,
           "turns": [], "checkpoint": None, "error": None, "warnings": [], "evidence_omitted": [],
           "started_at": None, "updated_at": _now(), "finished_at": None, "user": user_email or "",
           "owner_aff": str(owner_aff or "").strip(), "started_by": "user"}
    _JOBS[job_id] = job
    job["durable"] = _write_args(job_id, {"job_kind": kind, "question": q, "groups": list(groups or []), "opts": dict(opts or {}),
                                          "user_email": user_email or "", "owner": "", "owner_aff": owner_aff or ""})
    _PENDING[job_id] = (job, _task_spawn(app, job, spec, q, list(groups or []), dict(opts or {}), user_email or ""))
    _pump()
    if job["status"] == "queued":
        job["queued_at"] = job["updated_at"]
        _persist(job)
        log.info("[task-job %s] 대기 %d번째 kind=%s q=%.60s", job_id, len(_PENDING), kind, q)
    return job


def _rewrite_journal(job_id: str, carry: list) -> None:
    """제자리 이어하기 — 끊긴 잡의 일지를 머리와 되살릴 재개 자료(carry)만으로 고쳐 쓴다(원자적 · 0600). 앞 시도의 공개 사건은 이미 원장에
    접혔다 — 남겨 두면, 줄에 다시 선 잡이 새 일지를 열기 전에 프로세스가 죽을 때 재기동 정리가 그것을 한 번 더 접는다(턴이 두 번). 못 쓰면
    OSError 를 올린다(이어하기가 요약으로 간다)."""
    d = _private_dir(JOB_DIR / _JOURNAL_DIR)
    tmp = d / f".{job_id}.{os.getpid()}.tmp"
    data = "".join(json.dumps({"t": _now(), **rec}, ensure_ascii=False) + "\n"
                   for rec in [_journal_head(job_id), *carry]).encode("utf-8")
    try:
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, _journal_path(job_id))
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _reopen(res: "delib_resume.Resume") -> dict:
    """제자리 이어하기(HA-09 S1 A5.4 · 사용자 결정 10-31 A-2 (가)) — 끊긴 그 잡을 다시 줄에 세울 꼴로 바꾼다. start 안에서 동기로 돈다 — 상태를
    보고 바꾸는 사이에 await 가 없어 같은 잡을 두 번 이을 수 없다(두 번째는 interrupted 가 아니라 거절된다). 시도마다 attempts 에 한 줄(끊긴
    시각 · 이은 시각 · 이은 사람 · 처음 부를 라운드 · 끊긴 단계 · 끊긴 단 sk)을 더한다. 끊긴 라운드에서 끊기기 전에 말한 턴은 원장에서 뺀다 — 엔진이 그
    좌석을 다시 부르지 않고 일지의 원 출력에서 그 턴을 다시 내고(S2) 나머지 좌석만 부르므로 전사에 좌석마다 한 번이다(원 출력은 적혔는데 턴은
    원장에 닿기 전에 죽은 좌석도 한 번 — 원 출력이 턴보다 먼저 적힌다). 그 라운드의 카드 · 경고는 남는다. 결정문 뒤에서 끊긴 잡은 뺄 턴이 없다
    — 엔진이 끝난 단계를 다시 하지 않고 결정문 · 결과를 끊기기 전의 것으로 다시 낸다(S3). 일지를 먼저 고쳐 쓴다 — 못 쓰면 잡은 그대로다."""
    jid = res.job_id
    job = _JOBS.get(jid) or _load(jid)
    if not job:
        raise ValueError(f"그런 심의 잡이 없다: {jid}")
    if job.get("status") != "interrupted" or job.get("resumed_by"):
        raise ValueError(f"{jid} 는 이어 돌릴 끊긴 잡이 아니다(지금 {job.get('status')}"
                         + (f" · 이어 돈 잡 {job['resumed_by']}" if job.get("resumed_by") else "") + ") — 같은 잡을 두 번 잇지 않는다. "
                         "deliberate_status 로 본다")
    _rewrite_journal(jid, res.carry)
    k, now = int(res.info.get("restored") or 0), _now()
    job["attempts"] = [*(job.get("attempts") or []), {"cut_at": job.get("finished_at"), "resumed_at": now, "by": res.by or "",
                                                      "round": k + 1, "stage": job.get("stage"), "sk": res.info.get("sk")}]
    # 끊긴 단의 턴만 본다(HA-09 S4) — 다단 심의는 단마다 라운드를 1부터 세어, 앞 단의 턴을 라운드 번호로 거르면 앞 단의 뒤 라운드가 빠진다. 끊긴
    # 단의 턴은 그 단의 personas 사건 뒤에 쌓였다(turns_from — 되살린 단도 그 사건을 다시 낸다). 그 앞의 턴은 앞 단 것이거나 이 단의 되살린
    # 라운드(k 이하) 것이라 한 단 심의는 종전과 같다.
    t, tf = job.get("turns") or [], job.get("turns_from")
    tf = tf if isinstance(tf, int) and not isinstance(tf, bool) and 0 <= tf <= len(t) else 0
    keep = [x for x in t[tf:] if not (isinstance(x.get("round"), int) and x["round"] > k)]
    if len(keep) < len(t) - tf:
        # 뺀 턴이 있으면 전사 상한(TURN_MAX)이 끊긴 라운드 안에서 찼을 수 있다 — 그 줄(round 없는 note — 상한에 닿은 뒤에는 턴이 붙지 않아 뺀
        # 턴보다 뒤다)과 같이 낸 경고도 걷는다. 남기면 다시 내는 턴이 상한을 또 채워 줄 · 경고가 둘이 되고, 남은 줄이 한 칸을 먹어 끊지 않은
        # 실행이 적은 턴 하나가 빠진다(검토 10-31). 걷으면 다시 내는 턴이 끊지 않은 실행과 같은 자리에서 상한을 채운다.
        for x in [x for x in keep if _turn_cap_row(x)]:
            keep.remove(x)
            _drop_turn_cap_warning(job, str(x["note"]))
    job["turns"] = t[:tf] + keep
    job.update(status="queued", stage="queued", error=None, finished_at=None, round=k, updated_at=now)
    job.pop("seat_resume", None)
    # 끊긴 단의 결정문이 끊기기 전에 나왔으면(e:decision) 다시 선 잡은 처음부터 마무리 중이다 — 엔진이 그 단의 finishing 표지를 다시 내기 전(줄 ·
    # 도구 로드 · 되살림)에 접으면 결정문 · 일지(재개 자료)가 함께 버려진다. 그 단의 결정문 사건이 막음을 푼다(_apply). 그 전에 끊겼으면 막지 않는다.
    job["finishing"] = _finishing_of(res)
    return job


def _finishing_of(res: "delib_resume.Resume") -> bool:
    """제자리로 다시 서는 잡이 처음부터 마무리 중인가 — 끊긴 단의 결정문 뒤 줄(e:decision)이 일지에 있다."""
    return bool(((res.info or {}).get("post") or {}).get("decision"))


def _finishing(job: dict) -> bool:
    """접기(cancel)를 거절하는 마무리 중인가 — 도는 잡 · 줄 선 잡에 막음 칸이 섰다(_apply · _reopen · _requeue). 진행 조회 · 목록의 finishing
    (summary)이 같은 판정을 보인다 — 부르는 쪽이 접기를 청하기 전에 거절될 것을 안다."""
    return job.get("status") in ("running", "queued") and bool(job.get("finishing"))


def resume_load(job: dict, *, groups: list | None) -> tuple:
    """주인의 이어하기 — 끊긴 잡의 진행 일지에서 되살릴 재개 자료를 읽는다(HA-09 S1). (delib_resume.Resume, "") 또는 (None, 못 쓰는 까닭).

    **남의 이어하기에서는 부르지 않는다**(HA-06 — mcp_server._resume 이 먼저 가른다). groups 를 주면 지금 그룹이 끊기기 전 그룹(e:pre)을 다
    가졌는지 본다 — 줄었으면 쓰지 않는다(사용자 결정 10-31 A-5 (가) — 그때 본 근거 · 지식카드 · 조회가 지금은 못 볼 것일 수 있다). 재기동
    정리가 줄에 다시 세울 때(_requeue)는 None 이다(이을 때 봤다). 시작 인자 파일이 없으면 끊기기 전 인자를 그대로 쓸 수 없어 쓰지 않는다."""
    if _read_args(job["id"]) is None:
        return None, "시작 인자 파일이 없다 — 끊기기 전 인자를 그대로 쓸 수 없다"
    try:
        raw = _journal_path(job["id"]).read_bytes()
    except FileNotFoundError:
        return None, "진행 일지가 없다"
    except OSError as exc:
        return None, f"진행 일지를 읽지 못했다({type(exc).__name__})"
    res, why = delib_resume.parse(raw, job["id"], journal_v=JOURNAL_V, stop_after_round=_stop_after(job), stages=_stages(job))
    if res is None:
        return None, why
    if res.info.get("sk") == _done_sk(job):
        # 끊긴 단이 이미 끝났다(원장의 체크포인트) — 다음 단에 들기 전에 끊겼다. 요약 길이 체크포인트로 건너뛴다(S4 — 진행 조회와 같은 규칙)
        return None, delib_resume.why_between(res.info["sk"])
    if groups is not None and not set(groups) >= set(res.groups):
        return None, ("끊긴 뒤 권한이 줄었다(지금 그룹이 끊기기 전 그룹을 다 갖지 않는다) — 그때 본 근거 · 지식카드 · 조회를 되살리지 "
                      "않는다")
    return res, ""


def _opts_echo(opts: dict) -> dict:
    """무엇이 실제로 걸렸는지 잡에 남긴다 — 부피 큰 값(evidence 본문)은 개수만. 글(사람 의견·이어받은 요약)은
    **전문**을 남긴다 — 종전엔 앞 117자 + '…' 로만 남아 원장으로는 좌석이 무엇을 받았는지 재현할 수 없었다.
    응답에 실을 때 줄이는 것은 _opts_view 다(화면용과 원장을 가른다)."""
    out = {}
    for k, v in (opts or {}).items():
        if k == "knowledge_query" and isinstance(v, dict):
            # 좌석별 검색어 사전은 항목 수만 — 진행 조회(applied_opts)가 좌석 수 × 600자를 매번 실어 나르지 않게.
            out[k] = {"seats": len(v)}
        elif isinstance(v, list):
            out[k] = len(v) if k in ("evidence", "personas") else v
        else:
            out[k] = v
    return out


def _opts_view(echo: dict) -> dict:
    """원장의 요청 값을 응답(applied_opts)에 싣는 모양 — 긴 글은 앞부분과 전체 길이만(전문은 원장 파일에 있다)."""
    return {k: ({"stage": v.get("stage")} if k == "resume_checkpoint" and isinstance(v, dict)     # 결정문 전문은 원장에 있다(HA-09)
                else v[:117] + f"… (전체 {len(v):,}자)" if isinstance(v, str) and len(v) > 120 else v)
            for k, v in (echo or {}).items()}


def cancel(job_id: str, *, by: str = "") -> dict:
    """진행 중이거나 줄 선 심의를 접는다. 동시 상한에 걸렸을 때 사람이 자리를 비울 수 있어야 한다.

    by 는 접으려는 사람이다. **신원이 다른 사람의 심의는 접지 못한다** — 시작 거절 문구는 '접을 수 있는
    것은 제 것뿐' 이라고 말해 왔는데 막는 코드는 없었고, 줄이 생긴 뒤로는 앞에 선 남의 잡을 접으면 제
    순번이 당겨진다. 신원 없는 호출(서비스 계정 — 운영이 쓰는 길)과 주인이 안 적힌 잡은 종전대로다."""
    job = _JOBS.get(job_id)
    if not job:
        raise ValueError(f"그런 심의 잡이 없다(또는 이미 이 프로세스 밖이다): {job_id}")
    if _foreign(job, by):
        # 누구 것인지는 말하지 않는다 — 주인의 계정도 남의 정보다.
        raise PermissionError(f"내가 시작한 심의가 아니다: {job_id} — 접을 수 있는 것은 제 것뿐이다")
    if _finishing(job):
        # 마무리 중(엔진의 finishing 표지부터 그 단의 결정문 사건까지 — _apply · 제자리로 다시 선 잡은 끊기기 전에 낸 결정문 e:decision — _reopen)
        # 이다. 웹 멈춤(app._web_cancel)의 409 finishing 과 같은 뜻으로 거절하고 잡은 끝까지 간다. 종전엔 접혀 결정문이 버려지고 RA 에 들어간 초안은
        # 번호가 잡에 닿지 않았다 — 제자리 이어하기의 일지(재개 자료)까지 지워졌다(A24 고침 단계 보고).
        raise DelibFinishing(job_id)
    if job_id in _PENDING:      # 줄 선 잡 — 태스크가 없다. 줄에서 빼면 끝이고, 도는 자리는 바뀌지 않는다
        del _PENDING[job_id]
        job["status"], job["error"] = "cancelled", "취소됨 — 줄을 선 채로 접었다(시작하지 않았다)"
        job["finished_at"] = job["updated_at"] = _now()
        _persist(job)
        _drop_args(job_id)
        return {"job_id": job_id, "status": "cancelled",
                "note": "대기열에서 뺐다 — 시작하지 않은 심의라 남은 것이 없다."}
    t = _TASKS.get(job_id)
    if job["status"] != "running" or t is None:
        return {"job_id": job_id, "status": job["status"], "note": "이미 끝난 잡이다 — 취소할 것이 없다"}
    t.cancel()
    return {"job_id": job_id, "status": "cancelling",
            "note": "취소를 요청했다. 잠시 뒤 deliberate_status 로 확인하라(저장은 중단된다)."}


def _tighten_existing() -> None:
    """기동 때 한 번 — 이 판 전에 넓게 만들어진 하위 폴더 · 원장 · 색인을 좁힌다(HA-10). 이미 좁으면 건드리지 않는다."""
    for sub in (_ARGS_DIR, _LIST_DIR, "state", _JOURNAL_DIR):
        if (JOB_DIR / sub).is_dir():
            _private_dir(JOB_DIR / sub)
    for pat, mode in ((JOB_DIR.glob("*.json"), _LEDGER_MODE), ((JOB_DIR / _LIST_DIR).glob("*.json"), _LEDGER_MODE),
                      ((JOB_DIR / "state").glob("*.json"), _STATE_MODE), ((JOB_DIR / _JOURNAL_DIR).glob("*.jsonl"), _STATE_MODE)):
        try:
            for f in pat:
                try:
                    if f.stat().st_mode & 0o7777 & ~mode:
                        _chmod_quiet(f, mode)
                except OSError:
                    pass
        except OSError:
            pass


def reap_orphans(app=None) -> int:
    """재기동 뒤 파일에 running·queued 로 남은 잡을 정리한다 — 닫은(interrupted) 수를 돌려준다.

    프로세스가 죽으면 태스크도 죽는데 파일은 running 인 채로 남는다 — 그대로 두면 영원히 '진행 중'으로 보이고 동시 상한 계산도
    어긋난다. 도는 잡은 interrupted 로 닫고 시작 인자 파일을 둔다 — deliberate_continue 한 번으로 남은 라운드만 이어 돈다(R3).
    줄 선 잡(queued)은 app 을 받았고 시작 인자 파일이 있으면 **처음 줄 선 차례대로 다시 세운다**(R2 — 띄우기는 주기 펌프 · 다음
    시작이 한다. 멈춤이 켜져 있으면 그대로 붙잡힌다). 파일이 없거나 깨졌으면(이 판 이전의 잡 · 쓰기 실패) 종전처럼 '시작하지 못했다' 로
    닫는다 — queued 로 두면 호출자는 오지 않을 차례를 영영 기다린다."""
    global _REQUEUED, _FOLDED  # noqa: PLW0603 — 이번 기동의 수(/health)
    n, back = 0, []
    _tighten_existing()
    try:
        for f in JOB_DIR.glob("*.json"):
            # 상태는 목록 색인에서 본다 — 끝난 잡의 원장(수 MB)까지 통째로 읽지 않는다. 고칠 잡만 원장 전부를 읽는다.
            rec = _list_load(f)
            if not (rec and rec.get("status") in ("running", "queued") and rec["id"] not in _JOBS):
                continue
            j = _load(f.stem)
            if not (j and j.get("status") in ("running", "queued") and j["id"] not in _JOBS):
                continue
            args = _read_args(j["id"]) if j["status"] == "queued" and app is not None else None
            if args is not None:
                back.append((j, args))
                continue
            track = None
            if j["status"] == "running":
                # 끊기기 전의 진행 — 원장은 띄울 때 모양이다(HA-09 S0). 닫기 전에 접어야 끝난 시각이 마지막 사건의 시각이다. 재개 자료(e:*)는
                # 접지 않고 세어 좌석 단위 재개 요약을 싣는다(S1)
                track = delib_resume.Tracker()
                if _fold_journal(j, track):
                    _FOLDED += 1
            _close_orphan(j, track=track)
            n += 1
    except OSError:
        pass
    requeued = 0
    for j, args in sorted(back, key=lambda x: x[0].get("queued_at") or x[0].get("updated_at") or 0):
        try:
            if _requeue(app, j, args):
                requeued += 1
            else:
                n += 1          # 제자리 이어하기로 줄 섰던 잡인데 재개 자료를 다시 못 읽었다 — 끊긴 채로 되돌렸다(_requeue)
        except Exception as exc:  # noqa: BLE001 — 한 잡이 깨져도 나머지는 다시 세운다
            log.warning("[delib-job %s] 줄에 다시 세우지 못했다 — 닫는다: %r", j.get("id"), exc)
            _close_orphan(j, why=(str(exc)[:160] if is_task(j) else f"{type(exc).__name__}"))
            n += 1
    _REQUEUED = requeued
    _sweep_args()
    if n:
        log.info("재기동 정리: running·queued 로 남은 잡 %d건을 interrupted 로", n)
    if requeued:
        log.info("재기동 정리: 줄 선 잡 %d건을 처음 차례대로 다시 세웠다", requeued)
    return n


def _close_orphan(j: dict, *, why: str = "", track=None) -> None:
    if j["status"] == "queued" and is_task(j):
        j["error"] = ("서버 재기동으로 대기열이 사라졌다 — 이 일은 시작하지 못했다" + (f"({why})" if why else "") + ". 다시 맡기려면 다시 시작한다")
        _drop_args(j["id"])
    elif j["status"] == "queued":
        j["error"] = ("서버 재기동으로 대기열이 사라졌다 — 이 심의는 시작하지 못했다"
                      + (f"(시작 인자를 다시 읽지 못했다 — {why})" if why else "") + ". deliberate_start 로 다시 시작해야 한다")
        _drop_args(j["id"])
    else:
        _mark_interrupted(j, track)         # 안내 · 좌석 단위 재개 요약(HA-09 S1)
    j["status"] = "interrupted"
    j["finished_at"] = j.get("updated_at") or _now()
    _persist(j)


def _requeue(app, job: dict, args: dict) -> bool:
    """재기동 전 줄 선 잡을 시작 인자 파일로 다시 세운다 — 띄우는 것은 start() 와 같은 _make_spawn 이다. 그룹은 줄에 설 때의 값이다(메모리
    줄도 같은 값으로 돈다 — HWAXPortal docs/delib-ops DO-D2 ③). 다시 세웠으면 참.

    제자리 이어하기로 줄 섰던 잡(attempts)은 재개 자료를 일지에서 다시 읽어 그 태스크 문맥에 건다(HA-09 S1) — 없이 띄우면 같은 잡이 처음부터
    돌아 원장에 남은 끝난 라운드의 턴과 겹친다. 못 읽으면(판이 바뀌어 꼴이 다르다 등) 띄우지 않고 끊긴 채로 되돌린다(거짓) — 주인이 다시 이으면
    요약으로 잇는다.

    심의가 아닌 잡(TASK_KINDS)은 그 종류가 지금 켜져 있을 때만 같은 차례로 다시 세운다 — 꺼졌으면 ValueError(부르는 쪽이 닫는다)."""
    if is_task(job):
        tspec = _KINDS.get(job["kind"])
        if tspec is None:
            raise ValueError(f"이 서버에서 {job['kind']} 가 꺼져 있다")
        spawn = _task_spawn(app, job, tspec, args["question"], list(args.get("groups") or []), dict(args.get("opts") or {}),
                            str(args.get("user_email") or ""))
        job.update(status="queued", stage="queued", durable=True, requeued=int(job.get("requeued") or 0) + 1, requeued_at=_now())
        _JOBS[job["id"]] = job
        _PENDING[job["id"]] = (job, spawn)
        _persist(job)
        return True
    spec = JOBS[resolve_job(str(args.get("job_kind") or job.get("job") or "default"))]
    ext_kw = ({"owner": args.get("owner") or args.get("user_email"), "job_id": job["id"]} if _external(job) else {})
    if (job.get("opts") or {}).get("wiki"):
        ext_kw.update(job_id=job["id"], affiliation=str(job.get("owner_aff") or "").strip())     # start() 와 같은 칸
    ctx = contextvars.copy_context()
    if job.get("attempts"):
        res, why = resume_load(job, groups=None)
        if res is None:
            att = job["attempts"][-1] if isinstance(job["attempts"][-1], dict) else {}
            job.update(status="interrupted", stage=att.get("stage") or job.get("stage"), error=INTERRUPTED_MSG,
                       finished_at=att.get("cut_at") or _now(),
                       seat_resume={"ok": False, "sk": None, "round": None, "spoken": [], "todo": [],
                                    "why": f"제자리 이어하기로 줄 섰다가 재기동했는데 재개 자료를 다시 읽지 못했다({why}) — 이으면 요약으로 잇는다"})
            log.warning("[delib-job %s] 제자리 이어하기로 줄 섰던 잡의 재개 자료를 다시 읽지 못했다 — 끊긴 채로 되돌린다: %s", job["id"], why)
            _persist(job)
            return False
        res.by = str(job["attempts"][-1].get("by") or "") if isinstance(job["attempts"][-1], dict) else ""
        ctx.run(delib_resume.restore.set, res)
        job["finishing"] = _finishing_of(res)       # _reopen 과 같다 — 원장의 값이 아니라 다시 읽은 재개 자료로 정한다
    spawn = _make_spawn(app, job, _entry(spec), args["question"], list(args.get("groups") or []), dict(args.get("opts") or {}),
                        str(args.get("user_email") or ""), "", ext_kw, ctx)
    job.update(status="queued", stage="queued", durable=True, requeued=int(job.get("requeued") or 0) + 1, requeued_at=_now())
    _JOBS[job["id"]] = job
    _PENDING[job["id"]] = (job, spawn)
    _persist(job)
    return True


def _sweep_args() -> None:
    """남은 시작 인자 파일 · 진행 일지를 치운다 — 원장이 없거나 끝난 잡(끝남과 지우기 사이에 죽었다)의 것, 끊긴 잡이라도 이어 돌렸거나
    ARGS_KEEP_S 가 지난 것. 근거 본문 · 발언이 원장 옆에 오래 남지 않게 한다. 둘은 잡마다 같은 규칙이다(_drop_args 가 함께 지운다) — 시작
    인자 파일을 못 쓴 잡(durable 거짓)의 일지도 여기서 본다. 고쳐 쓰다 남은 임시 파일은 잡 규칙과 따로 늘 치운다(_sweep_tmp)."""
    files = []
    for sub, pat in ((_ARGS_DIR, "*.json"), (_JOURNAL_DIR, "*.jsonl")):
        try:
            files += list((JOB_DIR / sub).glob(pat))
        except OSError:
            pass
    now = _now()
    for jid in dict.fromkeys(f.stem for f in files):
        if jid in _JOBS:
            continue
        rec = _list_load(JOB_DIR / f"{jid}.json")
        status = (rec or {}).get("status")
        if status in ("running", "queued"):
            continue
        if (status == "interrupted" and not rec.get("resumed_by") and not is_task(rec)        # 심의가 아닌 잡은 잇지 않는다 — 곧바로 치운다
                and now - float(rec.get("finished_at") or now) < ARGS_KEEP_S):
            continue
        _drop_args(jid)
    _sweep_tmp()


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:             # 남의 프로세스(PermissionError) — 살아 있다
        return True
    return True


def _sweep_tmp() -> None:
    """고쳐 쓰다 남은 임시 파일(.<잡 id>.<pid>.tmp — 시작 인자 파일 _write_args · 일지 _rewrite_journal)을 치운다. 기동 때 남은 것은 쓰던
    프로세스가 바꿔 넣기(os.replace) 전에 죽은 것이다(KILL · 메모리 고갈) — 읽는 곳이 없고(진짜 파일은 그대로다) 근거 본문 · 지식카드 · 원
    출력이 든다. 그 잡의 진짜 파일과 달리 끝나도 7일이 지나도 지우는 길이 없어 남았다(검토 10-31). 쓰던 프로세스가 아직 살아 있으면(재기동이
    겹쳤다) 둔다 — 그 프로세스가 곧 바꿔 넣거나 스스로 지운다. 이 프로세스의 것은 지운다(기동 정리는 쓰기와 같은 동기 구간에 겹치지 않는다)."""
    me = os.getpid()
    for sub in (_ARGS_DIR, _JOURNAL_DIR):
        try:
            tmps = list((JOB_DIR / sub).glob(".*.tmp"))
        except OSError:
            continue
        for p in tmps:
            pid = p.name[:-len(".tmp")].rsplit(".", 1)[-1]
            if pid.isdigit() and int(pid) != me and _pid_alive(int(pid)):
                continue
            try:
                p.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                log.warning("고쳐 쓰다 남은 임시 파일 %s/%s 를 못 지웠다: %r", sub, p.name, exc)


def resume_info(job: dict) -> dict | None:
    """재기동으로 끊긴(interrupted) 잡을 이어 돌릴 재료 — {rounds_done, total_rounds, rounds_left, args, resumed_by}. 아니면 None.

    끝난 라운드는 단계로 센다 — 라운드 N 에 들어서면(stage rN) 앞의 N-1 이 끝난 것이고, 의장 결정 이후 단계(decide · explain · commentary · report)면
    전부다.
    단계 rN 에서 끊긴 라운드는 일부 좌석만 말했을 수 있어 세지 않는다. 라운드를 세는 것은 단이 하나인 잡(단 열쇠 main · tp — 한 단 심의 · 시험
    설계)이다(HA-09 S4 — 종전엔 엔진 general 만 셌다). 다단 심의(sim-plan · build-plan)는 단 사이 승계가 엔진 안에 있어 요약 길(새 잡)이 끝난
    라운드로 잇지 않는다(rounds_done 0 — 체크포인트로 끝난 단을 건너뛰고 끊긴 단을 처음부터). 그 단 안을 잇는 것은 제자리 이어하기(seat_resume 의
    sk 가 그 단)다. rounds_left 는 이어 돌 라운드 수다 — 엔진의 하한이 2 라, 마지막 라운드나 결정문에서 끊긴 잡도 2라운드(앞 입장을 이어받은
    입장 · 수렴)를 돈다."""
    if job.get("status") != "interrupted":
        return None
    stages = _stages(job)
    one = len(stages) == 1                          # 라운드가 한 단의 것인 잡 — 원장의 단계 · 라운드가 그 단의 것이다
    total = int(job.get("total_rounds") or 0)       # 엔진이 좌석을 앉힐 때 적는다 — 그 전에 끊겼으면 끝난 라운드가 없다(목록 색인에도 이 칸뿐이다)
    stage = str(job.get("stage") or "")
    done = 0
    if one and total:
        if stage.startswith("r") and stage[1:].isdigit():
            done = max(0, min(total, int(stage[1:]) - 1))
        elif stage in ("decide", "explain", "commentary", "report"):
            done = total
    # 좌석 단위 재개 요약(HA-09 S1) — 끊기는 자리에서 적는다(_mark_interrupted). 없으면(이 판 이전에 끊긴 잡) 재개 자료가 없다고 답한다.
    # 끝난 라운드는 일지가 더 정확히 안다 — 라운드 끝 줄(e:round_end)은 그 라운드의 턴이 모두 원장에 접힌 뒤에 적히는데, 단계는 다음 라운드에
    # 들어서야 바뀐다(그 사이에 끊기면 단계로는 한 라운드 덜 센다). 제자리 이어하기로 다시 뜬 잡이 단계에 들기 전에 끊기면 단계는 start 다.
    sr = (job.get("seat_resume") if isinstance(job.get("seat_resume"), dict)
          else delib_resume.Tracker().summary(stages=stages, done_sk=_done_sk(job)))
    if one and total and sr.get("ok") and isinstance(sr.get("round"), int):
        done = max(done, min(total, sr["round"] - 1))
    ck = job.get("checkpoint")
    return {"rounds_done": done, "total_rounds": total or None,
            "rounds_left": (max(2, min(8, total - done)) if done else None),
            "args": _args_path(job["id"]).exists(), "resumed_by": job.get("resumed_by"),
            # 다단 심의의 끝난 단(HA-09) — 이으면 그 단까지 건너뛴다(sim-1 = 1단 · sim-2 = 2단까지 끝났다)
            "checkpoint": ck.get("stage") if isinstance(ck, dict) else None,
            # {ok, sk, round, spoken, todo, why} — ok 면 주인이 바꾼 값 없이 이을 때 같은 잡이 round 라운드부터 돈다(A5.4)
            "seat_resume": sr}


def queue_durability() -> dict:
    """/health 의 delib_queue_durable · delib_requeued — 줄 선 잡이 전부 시작 인자 파일을 가졌으면 참(재기동이 줄을 잃지 않는다 — 재기동
    판정이 줄 선 수를 막는 수로 세지 않는다, R2'). 줄이 비었으면 참이다. 하나라도 파일을 못 썼으면 거짓(그 잡은 재기동에 사라진다)."""
    return {"durable": all(job.get("durable") for job, _spawn in _PENDING.values()), "requeued": _REQUEUED}


def journal_health() -> dict:
    """/health 의 delib_journal — 진행 일지 · 재개 자료를 쓰는 판인가(on) · 한 잡의 일지 상한(max_mb) · 기동 뒤 쓰다 실패한 수(errors)."""
    return {"on": True, "max_mb": JOURNAL_MAX_BYTES // (1024 * 1024), "errors": _JOURNAL_ERRORS}


def folded() -> int:
    """/health 의 delib_folded — 이번 기동의 재기동 정리가 진행 일지를 원장에 접은 잡 수."""
    return _FOLDED


async def _tick() -> None:
    while True:
        await asyncio.sleep(PUMP_TICK_S)
        try:
            if _PENDING:
                _pump()
        except Exception:  # noqa: BLE001 — 한 번 실패로 줄 다시 보기를 멈추지 않는다
            log.exception("줄 다시 보기 실패 — 다음 간격에 다시 본다")


def start_ticker() -> None:
    """줄을 PUMP_TICK_S 마다 다시 본다 — 기동 때(mcp_server.bind, 도는 이벤트 루프 안). 루프 밖에서 부르면 아무것도 안 한다(시험)."""
    global _TICKER  # noqa: PLW0603
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _TICKER is None or _TICKER.done():
        _TICKER = loop.create_task(_tick(), name="delib-pump-tick")


def stop_ticker() -> None:
    global _TICKER  # noqa: PLW0603
    if _TICKER is not None:
        _TICKER.cancel()
        _TICKER = None


async def shutdown(wait_s: float | None = None) -> int:
    """서버가 내려간다(lifespan 종료 — mcp_server.unbind) — 도는 잡 태스크를 취소하고 wait_s(기본 SHUTDOWN_WAIT_S)까지 기다린다. 접은 잡 수를
    돌려준다(HA-09 S0).

    취소된 잡은 _drive 가 interrupted 로 적고 그 자리에서 원장에 진행을 쓴다(DO-D7 — 사람이 접은 것과 가른다). 종전엔 아무도 취소하지 않았다 —
    uvicorn 은 정상 종료를 마친 뒤 받은 신호를 다시 올려 프로세스가 그 자리에서 끝나므로, 루프가 남은 태스크를 취소하는 정리도 finally 도 오지
    않았다. 상한 안에 접히지 않은 잡(엔진이 취소를 늦게 받는다)은 메모리 상태 그대로 interrupted 로 쓴다. 쓰기가 끝내 안 돼도 진행 일지가 있다 —
    다음 기동이 접는다. 이 이벤트 루프의 태스크만 본다(시험이 남긴 다른 루프의 잡은 건드리지 않는다)."""
    closing(True)
    loop = asyncio.get_running_loop()
    live = {jid: t for jid, t in list(_TASKS.items()) if not t.done() and t.get_loop() is loop}
    for t in live.values():
        t.cancel()
    if live:
        await asyncio.wait(list(live.values()), timeout=SHUTDOWN_WAIT_S if wait_s is None else wait_s)
    late = []
    for jid in live:
        job = _JOBS.get(jid)
        if job is not None and job.get("status") == "running":      # finally 가 아직이다 — 메모리 상태 그대로 남긴다
            mine = not _closed_elsewhere(job)                       # 다른 프로세스가 이미 닫은 원장은 덮지 않는다(재기동이 겹쳤다)
            _jr = _JOURNALS.get(jid)                                # 그 잡의 일지가 센 재개 자료(HA-09 S1)
            _mark_interrupted(job, _jr.track if _jr is not None else None)
            job["finished_at"] = job["updated_at"] = _now()
            if mine:
                _persist(job)
            late.append(jid)
    if live:
        log.info("내려가는 중 — 도는 심의 잡 %d건을 interrupted 로 접어 원장에 남겼다%s", len(live),
                 f"(그 가운데 {len(late)}건은 상한 {SHUTDOWN_WAIT_S if wait_s is None else wait_s}초 안에 접히지 않아 메모리 상태 그대로)" if late else "")
    return len(live)


def summary(job: dict, *, full: bool = False) -> dict:
    """도구 응답용 축약. full 이면 결정문 전문을 싣는다."""
    # 걸린 시간은 **돈 시간**이다 — 줄을 선 시간은 따로 적는다(waited_s). 시작도 못 하고 접힌 잡은 0 이다.
    end = job.get("finished_at") or _now()
    elapsed = end - (job.get("started_at") or end)
    out = {
        "job_id": job["id"], "job": job.get("job") or job.get("kind"), "label": job.get("label"),
        "status": job["status"], "question": job["question"],
        "chair_template": job.get("chair_template"),
        "sealed": bool((job.get("opts") or {}).get("sealed")),
        "stage": job.get("stage"), "step": job.get("step"),
        "round": job.get("round"), "total_rounds": job.get("total_rounds"),
        "seats": [s.get("key") for s in (job.get("seats") or [])],
        "elapsed_s": round(elapsed, 1),
        "report_id": job.get("report_id"),
        **({"report_figures": job["report_figures"]} if isinstance(job.get("report_figures"), dict) else {}),
        # 목록 색인(_list_rec)은 턴 대신 수만 담는다.
        "turn_count": len(job["turns"] or []) if "turns" in job else int(job.get("turn_count") or 0),
        "checkpoint": bool(job.get("checkpoint")),
        "error": job.get("error"),
    }
    if _external(job):
        # 판단 LLM 이 외부 응답자였다 — tool_mode 는 좌석 자유 조회의 길(리스크 원장의 tool_mode 와 같은 말).
        out["llm"], out["tool_mode"] = "external", _tool_mode(job)
    if isinstance(job.get("subject"), dict):
        # 심의 주제(HWAXPortal docs/project-insight-graph M1) — 주제를 단 잡만 이 칸이 있다(없는 잡의 응답은 종전 그대로).
        out["subject"] = job["subject"]
    if job["status"] == "interrupted":
        # 재기동으로 끊겼다 — 끝난 라운드 수와 이어 돌 라운드 수(deliberate_continue 한 번으로 잇는다 — R3).
        out["resume"] = resume_info(job)
    if job.get("resumed_from"):
        out["resumed_from"] = job["resumed_from"]
    if job.get("attempts"):
        # 제자리 이어하기의 시도들(HA-09 S1) — [{cut_at, resumed_at, by, round, stage}]. 같은 job_id 로 끊긴 라운드부터 다시 돌았다.
        out["attempts"] = job["attempts"]
    if job["status"] == "running":
        # 마지막 이벤트 뒤 경과(초)와 그 이벤트. 종전엔 단계·상태줄·걸린 시간뿐이라, 같은 단계가 30분째면
        # LLM 을 기다리는 것인지 멈춘 것인지 알 수 없었다. 심의는 좌석 하나의 발언이 끝날 때까지 이벤트가 없다 —
        # 그 발언이 잇는 호출들((1 + 파싱 재시도)번, 호출마다 시도 횟수 포함)의 한도 안이면 기다리는 중이다
        # (mcp_server 가 그 값을 quiet_ok_s 로 붙인다. 상한은 아니다 — 자유 조회는 더 길게 잇는다).
        # ⚠ 이 값으로 잡을 끊지 않는다. 시간으로 죽은 것을 판정하면 긴 심의를 죽은 것으로 읽는다.
        out["idle_s"] = round(max(0.0, _now() - (job.get("updated_at") or _now())), 1)
        out["last_step"] = job.get("last_step") or job.get("step")
    if _finishing(job):
        # 마무리 중이다(엔진의 finishing 표지부터 그 단의 결정문까지 · 결정문 뒤에서 끊겨 같은 job_id 로 다시 선 잡은 줄에서부터) — 접기
        # (deliberate_cancel)는 거절되고(DelibFinishing) 잡은 결정문 · 보고서까지 간다. 종전엔 진행 조회에 그 표지가 없어 접어 보고서야 알았다.
        out["finishing"] = True
    q = queue_info(job)
    if q:
        out["queue"] = q
    elif job.get("queued_at"):
        out["waited_s"] = round((job.get("started_at") or end) - job["queued_at"], 1)
    if full:
        out["decision"] = job.get("decision") or job.get("result_text")
        out["plain"] = job.get("plain")
        if job.get("commentary"):
            out["commentary"] = job["commentary"]     # 의장 해설(W3) — 지은 심의만 칸이 있다(결정문 끝의 절과 같은 글)
        out["warnings"] = job.get("warnings") or []
        out["warnings_total"] = int(job.get("warnings_total") or len(out["warnings"]))
        out["evidence_omitted"] = job.get("evidence_omitted") or []
        out["steps"] = job.get("steps") or []
        out["steps_total"] = int(job.get("steps_total") or len(out["steps"]))
        out["seats_detail"] = job.get("seats") or []
        out["applied_opts"] = _opts_view(job.get("opts") or {})
        if job.get("checkpoint"):
            out["checkpoint_payload"] = job["checkpoint"]
    return out


def decision_summary(job: dict) -> dict:
    """deliberate_result(view="summary") 의 칸 — 결정에 필요한 것만, **원장에 있는 것만** 옮긴다(글을 짓지 않는다 — HWAXPortal docs/token-saving
    P4a · TS-5). 없는 칸은 null 이고 까닭을 missing 에 적는다(빈 값으로 말없이 두지 않는다).
    · decision — 결정문(full 의 decision 과 같은 글)
    · votes — 결과 사건의 집계(tally) · 만장일치 · 좌석별 표(seats — 마지막 라운드 입장, 응답 못 한 좌석은 미표명 · responded 거짓)
    · minority — 표가 '동의' 가 아닌 좌석(표 차례)의 마지막 라운드 발언(_minority)
    · numcheck — 결정문 수치 대조(엔진의 evidence.unsourced_numbers — 출처 없는 수치 전부 · 그 수 · 대조한 수치 수)
    · report_id · report_url — Report Archive 보고서 번호와 RA 가 준 주소"""
    st = job.get("status")
    missing: dict = {}

    def gone(k: str, why: str) -> None:
        missing[k] = f"아직 끝나지 않았다(status {st})" if st in ("queued", "running") else why

    decision = job.get("decision") or job.get("result_text") or None
    if decision is None:
        err = str(job.get("error") or "").strip()
        gone("decision", f"원장에 결정문이 없다(status {st}" + (f" — {err[:200]}" if err else "") + ")")
    votes = minority = None
    if isinstance(job.get("tally"), dict) and isinstance(job.get("votes"), list):
        votes = {"tally": job["tally"], "unanimous": job.get("unanimous"), "seats": job["votes"]}
        minority = _minority(job, job["votes"])
    else:
        gone("votes", "원장에 표결이 없다 — 결정문 단계까지 가지 못했거나(체크포인트 · 오류 · 취소) 이 판 이전에 돈 잡이다")
        gone("minority", "표결(votes)이 없어 소수 의견을 가를 수 없다")
    numcheck = job["numcheck"] if isinstance(job.get("numcheck"), dict) else None
    if numcheck is None:
        gone("numcheck", "원장에 결정문 수치 대조가 없다 — 의장 결정문이 없었거나(체크포인트 · 의장 실패 · 오류 · 취소) 이 판 이전에 돈 잡이다")
    rid, url = job.get("report_id"), job.get("report_url") or None
    if rid is None:
        gone("report_id", "보고서를 남기지 않는 심의다(save_report=0)" if (job.get("opts") or {}).get("save_report") == 0 else
             "원장에 보고서 번호가 없다 — 저장에 실패했거나 보고서 단계 전에 끝났다(결정문 끝의 안내를 본다)")
    if url is None:
        gone("report_url", "보고서 번호가 없다(report_id)" if rid is None else
             "RA 가 보고서 주소를 주지 않았다(또는 이 판 이전에 돈 잡) — 번호로 연다")
    return {"report_id": rid, "report_url": url, "votes": votes, "minority": minority, "numcheck": numcheck,
            "missing": missing, "decision": decision}


def _minority(job: dict, votes: list) -> list:
    """표가 '동의' 가 아닌 좌석의 마지막 라운드 발언 — 그 단(turns_from 뒤)의 마지막 라운드(total_rounds) 턴을 원장 전사에서 찾아 화면용 글을
    옮긴다(transcript 의 기본과 같은 꼴 — 줄였으면 say_clipped · say_full_chars, 전문은 deliberate_transcript(full=true)). 원장에 그 턴이
    없으면 say 는 null 이고 까닭을 단다 — 응답하지 못한 좌석(표의 responded 거짓) · 전사 상한(TURN_MAX)에 걸려 적히지 않은 발언."""
    t = job.get("turns") or []
    tf = job.get("turns_from")
    tf = tf if isinstance(tf, int) and not isinstance(tf, bool) and 0 <= tf <= len(t) else 0
    n = job.get("total_rounds")
    last = {x.get("persona"): x for x in t[tf:] if isinstance(x, dict) and x.get("persona") and x.get("round") == n}
    out = []
    for v in votes:
        if not isinstance(v, dict) or v.get("stance") == "동의":
            continue
        row = {"seat": v.get("seat"), "stance": v.get("stance")}
        turn = last.get(v.get("seat"))
        if turn is None:
            row["say"] = None
            row["missing"] = ("마지막 라운드에 응답하지 못했다" if v.get("responded") is False else
                              f"원장 전사에 이 좌석의 마지막 라운드 발언이 없다(전사 상한 DELIB_JOB_TURN_MAX {TURN_MAX}턴을 넘었을 수 있다)")
        else:
            tv = _turn_view(turn, False)
            row["say"] = tv.get("say")
            if tv.get("say_clipped"):
                row["say_clipped"] = True
                if tv.get("say_full_chars") is not None:
                    row["say_full_chars"] = tv["say_full_chars"]
        out.append(row)
    return out


def rounds_end(job: dict) -> int:
    """그 잡이 끝난 시점의 누적 라운드 번호 — 이어하기가 여기서부터 이어 센다."""
    prev_off = int((job.get("opts") or {}).get("rounds_so_far") or 0)
    return prev_off + int(job.get("total_rounds") or job.get("round") or 0)


def _turn_view(t: dict, full: bool) -> dict:
    """원장의 턴 하나를 응답 모양으로. say 는 화면용으로 줄인 글이고, 줄였을 때만 줄이지 않은 발언이
    say_full 에 있다. 기본은 줄인 글에 **줄였다는 표식**(say_clipped)과 온전한 길이를 붙여 준다. full 이면
    줄이지 않은 발언을 say 로 준다 — 저장 상한(DELIB_TRANSCRIPT_CLIP)에서도 잘렸으면 그때도 표식을 남긴다."""
    if "say_full" not in t:
        return t        # 줄이지 않은 턴 · 표식 이전에 돈 잡의 턴
    row = {k: v for k, v in t.items() if k != "say_full"}
    if full:
        row["say"] = t["say_full"]
        if int(t.get("say_full_chars") or 0) > len(t["say_full"]):
            row["say_clipped"] = True
        else:
            row.pop("say_full_chars", None)
    else:
        row["say_clipped"] = True
    return row


def transcript(job_id: str, *, rnd: int | None = None, seat: str = "",
               offset: int = 0, limit: int = 40, full: bool = False) -> dict:
    """좌석 발언 전사를 묶음(offset 부터 limit 턴)으로 돌려준다. 전량은 클라이언트 컨텍스트를 터뜨린다.

    기본은 화면에 뜨는 줄인 발언이다(줄인 턴은 say_clipped). full 이면 줄이지 않은 발언을 준다 — 한 묶음이
    몇 배로 커지므로 기본으로 주지 않는다. 묶음이 MCP 결과 상한보다 크면 도구(mcp_server)가 쪽으로 나눈다(mcp_pages).
    next_offset 은 다음 묶음의 시작(없으면 None), remaining 은 그 뒤에 남은 턴 수다 — 종전엔 total·offset·limit 만 줘서
    호출자가 다음 묶음을 셈해야 했다."""
    job = get(job_id)
    if not job:
        raise ValueError(f"그런 심의 잡이 없다: {job_id}")
    rows = job.get("turns") or []
    if rnd is not None:
        rows = [t for t in rows if t.get("round") == rnd or t.get("rnd") == rnd]
    if seat:
        rows = [t for t in rows if seat in str(t.get("persona") or t.get("key") or "")]
    total = len(rows)
    off = max(0, int(offset))
    lim = max(1, min(200, int(limit)))
    page = [_turn_view(t, full) for t in rows[off:off + lim]]
    clipped = sum(1 for t in page if t.get("say_clipped"))
    return {"job_id": job_id, **({"llm": "external", "tool_mode": _tool_mode(job)} if _external(job) else {}),
            "total": total, "offset": off, "limit": lim,
            "next_offset": off + lim if off + lim < total else None,
            "remaining": max(0, total - off - lim),
            "turns": page,
            "note": ("전사가 없다 — 이 잡은 전사 보존 이전에 돌았거나 아직 라운드에 못 갔다"
                     if not total else
                     f"이 묶음의 {clipped}턴은 say 가 화면용으로 줄인 글이다(say_clipped · 온전한 길이는 "
                     "say_full_chars). 줄이지 않은 발언은 full=true 로 받는다."
                     if clipped and not full else
                     f"이 묶음의 {clipped}턴은 저장 상한에서 잘린 발언이다(say_clipped · 온전한 길이는 "
                     "say_full_chars)." if clipped else None)}


# 목록을 만들 때 훑는 원장 파일 수의 상한. 남의 잡은 세지 않고 지나가므로(아래) 제 잡이 드문 사람은 파일을
# 더 깊이 훑는다 — 원장이 아주 큰 박스에서 목록 한 번이 파일 전부를 읽지 않게 막아 둔다.
LIST_SCAN_MAX = 300
# 날짜 · 글로 거르는 목록(deliberate_list since · until · query — HWAXPortal docs/request-1125 WD-08)은 최근 창보다 깊이 훑는다 — 보름 전 심의는 최근
# 300개 창 밖이라 못 찾았다. 목록 색인만 읽으므로(원장 전부가 아니다) 이 수까지는 가볍다. since 를 주면 그보다 오래 고쳐지지 않은 파일에서 멈춘다.
LIST_SCAN_DEEP_MAX = 5000


def list_order(j: dict) -> tuple:
    """목록 차례의 열쇠 — 시작 시각(줄 선 잡은 줄 선 시각), 같으면 job_id. 시각만 쓰면 같은 시각의 잡이 훑은 차례(원장 파일 mtime · 디렉터리
    차례)로 놓여 부를 때마다 뒤바뀔 수 있다(12-01 — 같은 초에 만든 잡 둘이 색인 길 · 원장 길에서 뒤바뀌어 시험이 가끔 붉었다)."""
    return (j.get("started_at") or j.get("queued_at") or 0, str(j.get("id") or ""))


def list_jobs(limit: int = 20, *, viewer: str = "", viewer_aff: str = "", viewer_admin: bool = False,
              where=None, info: dict | None = None, deep: bool = False, mtime_floor: float | None = None) -> list[dict]:
    """메모리 원장 + 파일 원장을 합쳐 최신순으로. viewer(신원 있는 호출자)에게는 **볼 수 있는 잡만**(can_read — 제 잡 · 같은
    소속의 잡, 관리자는 전부) 싣는다. 신원 없는 호출(서비스 계정 — 운영이 쓰는 길)은 종전대로 전부 본다.

    행마다 mine(내가 시작한 잡인가)과 owner(시작한 사람 — 사용자 결정 10-18 '같은 소속 것도 목록에, 주인 표시')를 싣는다.
    종전엔 남의 잡을 아예 싣지 않아 주인을 적을 일이 없었다(거절 · 순번 문구에서 남의 job_id 를 뺀 까닭과 같다 — 지금은
    볼 수 있는 잡만 싣는다).
    볼 수 없는 것을 **뺀 뒤에** limit 을 건다. 먼저 자르면 남의 최근 잡이 제 잡을 목록 밖으로 민다.

    where(잡 → 참거짓)를 주면 볼 수 있는 잡 가운데 그것이 참인 잡만 싣는다 — 주제로 거르는 목록(delib_subject.matches)이 쓴다. 거름은 목록 색인의
    칸으로 본다. info(사전)를 주면 훑은 원장 파일 수(scanned) · 훑는 창(window — 최근 몇 개를 보나) · 원장 파일 수(total — 원장 폴더를 다 읽지
    못했으면 None) · 볼 수 있는 잡이 limit 보다 더 있었나(more)를 적는다 — 창 밖의 옛 잡은 이 목록에 없다. deep 이면 창이 LIST_SCAN_DEEP_MAX 이고
    (날짜 · 글로 거르는 목록 — WD-08), mtime_floor(epoch 초)를 주면 그보다 앞서 고쳐진 파일에서 멈춘다(잡은 생긴 뒤에만 고쳐진다)."""
    me = _norm(viewer)

    def ok(j: dict) -> bool:
        # 심의가 아닌 잡(TASK_KINDS — 위임)은 심의 목록에 싣지 않는다 — 그 종류의 도구로 본다
        return not is_task(j) and can_read(j, viewer, viewer_aff, viewer_admin) and (where is None or bool(where(j)))
    seen = {jid: j for jid, j in _JOBS.items() if ok(j)}
    window = max(limit * 3, LIST_SCAN_DEEP_MAX if deep else LIST_SCAN_MAX)
    scanned = total = 0
    try:
        kept = 0
        files = sorted(JOB_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        total = len(files)
        for f in files[:window]:
            if kept >= limit * 3:
                break
            if mtime_floor is not None:
                try:
                    if f.stat().st_mtime < mtime_floor:
                        scanned = total     # 그 앞은 모두 더 오래됐다 — 다 본 셈이다(창이 끊은 것이 아니다)
                        break
                except OSError:
                    continue
            scanned += 1
            j = _list_load(f)        # 목록 색인 — 원장 파일(수 MB)을 통째로 읽지 않는다
            if not j or not ok(j):
                continue
            kept += 1
            if j["id"] not in seen:
                seen[j["id"]] = j
    except OSError:
        total = None        # 원장 폴더를 다 읽지 못했다(훑는 사이 지워진 파일 등) — 다 봤다고 말하지 않는다
    if info is not None:
        info.update(scanned=scanned, window=window, total=total)
    rows = sorted(seen.values(), key=list_order, reverse=True)
    if info is not None:
        info["more"] = len(rows) > limit        # 볼 수 있는 잡이 limit 보다 더 있다(목록이 잘렸다고 말하게 — HWAXPortal docs/mcp-modernize C8)
    return [{**summary(j), "mine": bool(me and _owner(j) == me), "owner": _owner(j)} for j in rows[:limit]]


# ── 과제 인사이트 — 끝난 MCP 잡의 카드 거리(HWAXPortal docs/project-insight-graph M2 · contracts §3.1) ─────────────────────────────
# 포털이 공유 비밀 창구(app GET /insights/cards)로 읽어 들인다 — 엔진이 밀지 않는다(PG-9: 어느 쪽이 내려가 있어도 다음 읽기에 따라잡는다). 내는 잡은
# 끝났고(done · error — 다단 심의의 끝난 앞 단은 결정문이 있다) 주인이 있고(@) 주제가 확인 · 주장이며 리스크 심사 계열이 아니고 카드 거리가 있는
# 잡뿐이다. 주인 · 소속은 그때 게이트웨이가 실은 값(자칭)이다 — 포털은 주인이 포털에서 확인하기 전까지 그 주인만 보는 초안으로 둔다.
INSIGHT_CONTRACT = "insight-cards/1"
INSIGHT_LIMIT_MAX = 500
_INSIGHT_DONE = ("done", "error")
_INSIGHT_MTIME_SLACK_S = 5.0     # 끝 쓰기(_persist)는 finished_at 뒤다 — 원장 파일 mtime 이 since 보다 이 만큼 앞서면 볼 것이 없다


def _insight_head_ok(j: dict, since: float) -> bool:
    """목록 색인(또는 메모리 잡)의 칸만으로 가른다 — 끝남 · 시각 · 주인 · 주제 상태 · 의장 틀(started_by 는 원장 전부에서 다시 본다)."""
    import delib_subject  # noqa: PLC0415
    s = j.get("subject")
    return (j.get("status") in _INSIGHT_DONE and float(j.get("finished_at") or 0) >= since and "@" in _norm(j.get("user"))
            and isinstance(s, dict) and s.get("sp_state") in (delib_subject.CONFIRMED, delib_subject.CLAIMED)
            and not delib_subject.risk_family(j.get("chair_template")))


def _insight_item(j: dict) -> dict | None:
    """원장 전부 → 창구의 항목 하나(카드 거리가 없거나 리스크 심사 계열이면 None). 카드의 단(stage)이 리스크 심사 틀이면 그 카드도 뺀다."""
    import delib_subject  # noqa: PLC0415
    if not insight_armed(j):
        return None
    cards = [c for c in (j.get("insights") or {}).values()
             if isinstance(c, dict) and not delib_subject.risk_family(c.get("stage"))]
    if not cards:
        return None
    return {"job_id": j["id"], "job": j.get("job"), "user": str(j.get("user") or ""), "owner_aff": str(j.get("owner_aff") or ""),
            "chair_template": j.get("chair_template"), "started_by": j.get("started_by"), "status": j.get("status"),
            "finished_at": float(j.get("finished_at") or 0), "continues": j.get("continues") or j.get("resumed_from") or None,
            "subject": j["subject"], "cards": cards}


def insight_items(since: float = 0.0, limit: int = 200) -> dict:
    """끝난 잡의 카드 거리 — finished_at 오름차순, since 이상(경계는 다음 부름에 다시 나올 수 있다 — 받는 쪽이 id 로 하나로 만든다). 원장 파일은
    mtime 으로 먼저 거르고 목록 색인으로 가른 뒤 고른 잡만 통째로 읽는다. 답 {contract, items, next_since, complete}."""
    lim = max(1, min(int(limit), INSIGHT_LIMIT_MAX))
    found: dict = {jid: j for jid, j in list(_JOBS.items()) if _insight_head_ok(j, since)}
    try:
        files = list(JOB_DIR.glob("*.json"))
    except OSError:
        files = []
    for f in files:
        if f.stem in found:
            continue
        try:
            if f.stat().st_mtime < since - _INSIGHT_MTIME_SLACK_S:
                continue
        except OSError:
            continue
        head = _list_load(f)
        if head and _insight_head_ok(head, since):
            full = _load(f.stem)
            if full:
                found[f.stem] = full
    items = [it for it in (_insight_item(j) for j in sorted(found.values(), key=lambda j: float(j.get("finished_at") or 0)))
             if it is not None]
    page = items[:lim]
    return {"contract": INSIGHT_CONTRACT, "items": page,
            "next_since": max((it["finished_at"] for it in page), default=float(since)), "complete": len(items) <= lim}


# ── 잡 주인의 포털 대화 — 끝난 MCP 심의의 대화 거리(HWAXPortal docs/request-1125 WD-03) ─────────────────────────────────────────────────
# MCP 로 연 심의가 포털 대화 목록 · 검색에 남지 않았다(save_conversation 은 74잡 동안 0회 · 읽기 전용 PAT 는 거절). 과제 인사이트처럼 포털이 공유 비밀
# 창구(app GET /delib/conversations)로 읽어 간다 — 엔진이 밀지 않는다(PG-9 와 같다: 어느 쪽이 내려가 있어도 다음 읽기에 따라잡는다). 내는 잡은 끝났고
# (done · error · cancelled · interrupted — 결정문이나 발언이 하나는 있다) 주인이 있고(@) 리스크 앱이 띄운 잡(started_by=app — 그 앱의 웹 패널이 이미
# 대화로 남긴다)이 아닌 심의다. 행은 화두 → 좌석 발언 → 결정문, meta 는 job_id · 뿌리 job_id(이어하기 사슬의 맨 앞 — 포털은 이것으로 한 대화에 묶고
# job_id 로 멱등하게 붙인다) · 근거 목록(본문 없이) · 주제 · 보고서. 계약 이름은 포털이 견준다.
CONV_CONTRACT = "delib-conversations/1"
CONV_LIMIT_MAX = 50
CONV_ROOT_HOPS = 20
_CONV_DONE = ("done", "error", "cancelled", "interrupted")


def _conv_head_ok(j: dict, since: float) -> bool:
    return (not is_task(j) and j.get("status") in _CONV_DONE and float(j.get("finished_at") or 0) >= since
            and "@" in _norm(j.get("user")) and j.get("started_by") != "app")


def conv_root(j: dict) -> str:
    """이어하기 사슬의 맨 앞 잡 id — continues(이어하기) · resumed_from(끊긴 잡의 요약 이어하기)을 CONV_ROOT_HOPS 번까지 따라간다(돌면 멈춘다)."""
    cur, seen = j, {j.get("id")}
    for _ in range(CONV_ROOT_HOPS):
        prev = cur.get("continues") or cur.get("resumed_from")
        if not prev or prev in seen:
            break
        seen.add(prev)
        nxt = get(str(prev))
        if not nxt:
            return str(prev)
        cur = nxt
    return str(cur.get("id"))


def _conv_item(j: dict) -> dict | None:
    """원장 전부 → 대화 거리 하나(발언 · 결정문이 하나도 없으면 None)."""
    turns = [t for t in (j.get("turns") or []) if isinstance(t, dict)]
    decision = j.get("decision") or j.get("result_text") or ""
    if not turns and not decision:
        return None
    rows = [{"role": "user", "kind": "question", "content": str(j.get("question") or "")}]
    for t in turns:
        say = str(t.get("say_full") or t.get("say") or "")
        if say:
            rows.append({"role": "assistant", "kind": "seat", "persona": str(t.get("persona") or t.get("key") or ""),
                         "round": t.get("round") or t.get("rnd"), "content": say})
    if decision:
        rows.append({"role": "assistant", "kind": "decision", "content": str(decision)})
    ev = [e for e in ((j.get("opts") or {}).get("evidence") or []) if isinstance(e, dict)]
    evidence = [{k: e.get(k) for k in ("source", "tool", "key") if e.get(k) is not None} | {"chars": len(str(e.get("result") or ""))}
                for e in ev][:100]
    meta = {"job_id": j["id"], "root_job_id": conv_root(j), "job": j.get("job"), "chair_template": j.get("chair_template"),
            "status": j.get("status"), "evidence": evidence, "evidence_refs": list(j.get("evidence_refs") or [])[:100],
            "subject": j.get("subject"), "report_id": j.get("report_id"), "report_url": j.get("report_url") or None,
            "continues": j.get("continues") or j.get("resumed_from") or None}
    return {"job_id": j["id"], "root_job_id": meta["root_job_id"], "kind": "deliberation", "source": "mcp",
            "user": str(j.get("user") or ""), "owner_aff": str(j.get("owner_aff") or ""), "question": str(j.get("question") or ""),
            "started_at": float(j.get("started_at") or 0), "finished_at": float(j.get("finished_at") or 0), "rows": rows, "meta": meta}


def conversation_items(since: float = 0.0, limit: int = 20) -> dict:
    """끝난 MCP 심의의 대화 거리 — finished_at 오름차순, since 이상(경계는 다음 부름에 다시 나올 수 있다 — 받는 쪽이 job_id 로 하나로 만든다).
    고르는 셈은 insight_items 와 같다(mtime → 목록 색인 → 고른 잡만 통째로). 답 {contract, items, next_since, complete}."""
    lim = max(1, min(int(limit), CONV_LIMIT_MAX))
    found: dict = {jid: j for jid, j in list(_JOBS.items()) if _conv_head_ok(j, since)}
    try:
        files = list(JOB_DIR.glob("*.json"))
    except OSError:
        files = []
    for f in files:
        if f.stem in found:
            continue
        try:
            if f.stat().st_mtime < since - _INSIGHT_MTIME_SLACK_S:
                continue
        except OSError:
            continue
        head = _list_load(f)
        if head and _conv_head_ok(head, since):          # 색인에는 started_by 가 없다 — 통째로 읽은 뒤 다시 본다
            full = _load(f.stem)
            if full and _conv_head_ok(full, since):
                found[f.stem] = full
    items = [it for it in (_conv_item(j) for j in sorted(found.values(), key=lambda j: float(j.get("finished_at") or 0)))
             if it is not None]
    page = items[:lim]
    return {"contract": CONV_CONTRACT, "items": page,
            "next_since": max((it["finished_at"] for it in page), default=float(since)), "complete": len(items) <= lim}


# ── 이용 통계 — 잡의 머리(HWAXPortal docs/ops-dashboard M2 · OD-12) ──────────────────────────────────────────────────────────────
# 포털이 공유 비밀 창구(app /usage-rollup)로 날마다 읽어 간다. 셈은 usage_rollup.py 가 하고, 여기서는 원장에서 머리(목록 색인의 칸)만 모은다.
_USAGE_MTIME_SLACK_S = 86400.0   # 잡은 생긴 뒤에만 고쳐진다 — 원장 파일 mtime 이 창의 첫날보다 하루 넘게 앞서면 그 창에 든 잡이 아니다
_USAGE_ID_DAY = re.compile(r"-(\d{4})(\d{2})(\d{2})-\d{6}-[0-9a-f]{6}$")


def usage_heads(since: float) -> list[dict]:
    """since(epoch 초) 뒤에 고쳐진 잡의 머리 — 메모리의 잡이 먼저(도는 잡은 메모리가 가장 새것이다), 나머지는 원장 파일을 mtime 으로 거른 뒤
    목록 색인으로 읽는다(_list_load — 발언 · 결정문이 든 원장 전부를 열지 않는다). 훑는 사이 사라진 파일은 건너뛴다."""
    found: dict = dict(_JOBS)
    try:
        files = list(JOB_DIR.glob("*.json"))
    except OSError:
        files = []
    for f in files:
        if f.stem in found:
            continue
        try:
            if f.stat().st_mtime < since - _USAGE_MTIME_SLACK_S:
                continue
        except OSError:
            continue
        head = _list_load(f)
        if head:
            found[f.stem] = head
    return list(found.values())


def usage_first_day() -> str | None:
    """원장에서 가장 이른 잡의 날(YYYY-MM-DD) — 잡 id 에 박힌 날짜로 읽는다(파일을 열지 않는다 · 서버 시각). 그런 id 가 없으면 None."""
    days = []
    try:
        names = [f.stem for f in JOB_DIR.glob("*.json")]
    except OSError:
        names = []
    for n in [*names, *_JOBS]:
        m = _USAGE_ID_DAY.search(n)
        if m:
            days.append("-".join(m.groups()))
    return min(days) if days else None
