# HWAX Agent Server

The LLM/agent service behind HWAX Portal's MCP chat. The portal is a thin proxy +
auth gate (see `HWAXPortal/docs/MCP-CHAT-INTEGRATION-PLAN.md` §3); the **real model
call and tool fan-out live here**, as a separate service the portal reaches by URL
(`routes.env` / `AGENT_SERVER_URL`).

```
ChatDock (portal frontend)
  → portal /agent/chat   (auth · CSRF · concurrency cap · audit · SSE relay)
    → Agent Server /chat  (THIS) — LangGraph ReAct loop, forwards caller groups
      → vLLM /v1           (OpenAI-compatible; dev = Qwen2.5-7B on a 5070 Ti)
      → MCP Gateway /mcp    (HWAXMcpGateway; group-filters the tool set per request)
```

## API

- `POST /chat` — body `{message, system_id?, groups?}`. `groups` (the caller's JWT
  groups, handed off by the portal) are forwarded to the MCP Gateway, which returns only
  the tools those groups may use. Streams the portal's §5 SSE contract:
  `status` → `token`×N → `result` → `done` (or `error`). A multi-stage deliberation (`/시뮬심의` — two stages, three with
  the build plan) also sends `done` once, at the very end: each stage's engine stream ends with `done`, and
  `run_sim_deliberation` drops those (`_one_done`) — the stage boundary is the `delib {kind: "checkpoint"}` event. Before
  10-31 every stage sent its own `done`, and the web chat, which ends the turn at the first one, lost the stop button and
  unlocked the composer from stage 2 on. An early end (refused start, no stage-1 decision, an exception) is `error` then
  that one `done`.
- `GET /health` — `{status, delib_active, delib_queued, model, vllm, mcp, tool_scoping, …}`.
  `delib_active` / `delib_queued` count running and queued deliberations (web and MCP jobs);
  `start.sh` reads them before it replaces a running instance, and any unattended restart
  (the portal's update-all) should do the same. `delib_as_of: true` says this build takes the deliberation reference
  date (`delib_opts.as_of`, portal `docs/request-1027` HA-11); the portal refuses a dated web deliberation when the
  running instance does not say so (an older build drops the key silently and filters nothing). `offload{delegate,
  draft, transform, result_ask}` are the token-saving v2 switches (see Offload below).
- `POST /llm/ask_over_text` — ask a question over a long text (the gateway's `result_ask`); mounted only with
  `RESULT_ASK_ENABLED=1` (see Offload below).
- `POST /pc-llm/v1/messages` · `POST /pc-llm/v1/messages/count_tokens` — the Anthropic Messages API for Claude Code on a
  person's PC, translated to the internal LLM (see PC agent GLM path below). Called by the portal only, with `X-HWAX-User`.
- `GET /limits` · `POST /limits` — the deliberation job limits without a restart (portal `docs/delib-ops` R4).
  A box file `<DELIB_JOB_DIR>/state/limits.json` overlays `DELIB_JOB_MAX_RUNNING` · `DELIB_JOB_MAX_RUNNING_PER_USER` ·
  `DELIB_JOB_QUEUE_MAX` and is read at every start and queue decision (a person may edit it by hand too).
  `POST {max_running?, max_running_per_user?, queue_max?, max_seats_running?, by, reason?, reset?}` — integers (1–1000 ·
  0–1000 · 0–1000 · 0–1000, per-user `0` = follow the global, seats `0` = off); `null` removes that key's overlay, `reset: true` deletes the file; an unknown field
  is 422 `unknown_fields`, a file that cannot be written 503 `limits_unavailable`. Raising starts queued jobs at once;
  lowering never stops a running job — new starts queue. A per-user limit that env left following the global follows the
  overlaid global. A broken file is ignored (env values apply) and the answer's `error` says why. Loopback only, like
  `/drain`; the portal does not relay it. `/health.limits` carries the same values with `source` per key (`file` · `env`).
  A fourth key, `max_seats_running` (`DELIB_JOB_MAX_SEATS_RUNNING`, default `0` = off), caps the **seats** of running GLM
  jobs: the three above count jobs, so a 3-seat and a 20-seat deliberation weigh the same, while one deliberation sends
  as many LLM calls at a time as it has seats. A job holds its seated count (`personas` event — the current stage of a
  multi-stage job) or, before seating, an estimate (requested seats + 1, or `DELIB_PERSONAS` + `DELIB_COUNTER_SEATS` + 1).
  A job that would pass the cap queues; one alone runs even if larger; the first seat-blocked job holds the line so a
  large deliberation is not starved by small ones behind it; seating re-checks the queue at once. External-responder jobs
  and web deliberations (portal screen · risk panels, bounded by the risk app's `HWAXRISK_CONCURRENCY`) are not in the
  sum. `/health.delib_seats_running` and `deliberate_jobs` (`running_seats` · `running_seats_max`) show it.
- `POST /drain {scope: "delib", on, ttl_s | hold, by, reason?, force?}` — **pause new deliberations** (portal
  `docs/delib-ops` R1). Same rules as the card-review drain flag (6 h TTL cap, owner `by` — 409 `drain_owned` /
  `drain_held`, `hold` lives until a person lifts it, atomic writes, 503 `drain_unavailable`), but its own file
  `<DELIB_JOB_DIR>/state/delib-pause.json`, so the two never touch each other; `until_idle` is refused (422 — a pause is
  for holding the queue across a restart, not "until idle"). Turning it off needs `scope: "delib"` too (an off request
  without a scope is the card-review flag, as before) and starts held queued jobs at once. While on: MCP
  `deliberate_start` · `deliberate_continue` fail with "점검 중 — 약 N분 뒤 다시 (retry_after_s=…)" (`retry_after_s` = time
  left, or 600 for a `hold`); the web triggers `/심의` · `/시뮬심의` · `/시험계획` answer an SSE `error`
  `{code: "delib_paused", message, retry_after_s, infra, retryable}` then `done` — except panels the risk app starts
  (`delib_opts.started_by = "app"`: the app holds its own panels on the card-review flag, and a refused panel would close
  with an error); queued jobs are not started; running jobs run to the end. Works without the card-review module.
  `GET /drain` is unchanged (the card-review flag only — a contract shared with the risk app and the portal);
  `/health.delib_paused` · `delib_pause` show the pause. A pause that ends by its TTL is noticed by the queue tick
  (every 15 s).
- `POST /deliberate/cancel {conversation_id, by, run_id?, user_email?}` — **stop a running web deliberation** (portal
  `docs/leftovers-1017` triage A24 (나)). Web deliberations (`/심의` · `/시뮬심의` · `/시험계획` through `/chat`) are
  detached tasks with no job ledger; each one started with a portal conversation id (`ChatRequest.conversation_id`) is
  recorded under that id in memory (a restart ends web deliberations anyway) and gets a **run id**, sent as `run_id` on the
  first `event: delib` frame of its stream and on the `cancelled` frame. The call cancels the task the same way
  `deliberate_cancel` cancels an MCP job: the engine's `finally` blocks run (in-flight LLM calls are cancelled, nothing
  more is called), and the stream closes with `event: delib {kind: "cancelled", by, message, run_id}` then `done` — no
  `error`, and no decision or report for the stage that was stopped (an earlier stage of a multi-stage deliberation, or an
  earlier continued run, keeps its decision and Report Archive draft). With `user_email` (the portal, for a person) a
  `run_id` is required (422 `run_id_required`) and only that run of that person is touched — a stale screen cannot stop
  a newer deliberation in the same conversation; without it (an operator's loopback call) `run_id` picks one run, or every
  run in the conversation when absent. **The finishing tail is not cancelled**: the engine sends `event: delib {kind:
  "finishing"}` right after the chair call returns, and from there to that stage's `decision` frame (summary, plain
  explanation, checks, Report Archive save) the call answers 409 `finishing` — the decision is kept. MCP
  `deliberate_cancel` follows the same rule (10-31): the job ledger marks the job finishing from that marker to that
  stage's `decision` event, and the cancel is refused with a tool error (`delib_jobs.DelibFinishing`, `finishing — 마무리 중`)
  while the job runs to its decision and report number; a job resumed in place whose cut stage already wrote `e:decision`
  (HA-09 S3) is finishing from the reopen on, queued or running (before, the cancel discarded the decision and the
  journal); a later stage of a multi-stage job can be cancelled again. `deliberate_status` and the `deliberate_list` rows
  carry `finishing: true` exactly while that cancel would be refused (11-01 — before, a caller learned it only from the
  refusal). Answers: 200
  `{status: "cancelling", runs}` · 200 `{status: "cancelling"|"cancelled", already: true}` for a repeat (idempotent) ·
  409 `finishing` · 409 `already_finished` with `status` (`done` · `error` · `interrupted`) when the run ended before
  the call · 404 `delib_not_found` (no such web deliberation of this server in that conversation) · 422 for a bad body
  (`unknown_fields` like `/drain`). Answers about a named run carry its `run_id`. Loopback only and no auth, like
  `/drain` · `/limits`; the portal calls it from its owner-checked `POST /agent/deliberate/cancel` only.
- **The queue survives a restart** (R2). Every MCP job writes all its start arguments — question, evidence bodies,
  seats, human note, knobs, identity (email, groups as received, affiliation), **never a token** — to
  `<DELIB_JOB_DIR>/args/<id>.json` (0600). At startup queued jobs are put back in their original order (`queued_at`) and
  started by the queue tick (held while paused); a job without that file (older build, write failure, a caller token)
  is closed as before ("시작하지 못했다"). The file is removed when the job ends; an interrupted job keeps it for 7 days
  (or until it is resumed). `/health.delib_queue_durable` is true when every queued job has its file (so a restart loses
  none — `start.sh` and the portal's `lib/delib-busy.sh` then stop counting queued jobs as blocking), and
  `/health.delib_requeued` counts the jobs put back at this startup.
- **Resume an interrupted job** (R3 — the summary path; the owner's unchanged continue of a job with resume data resumes
  in place instead, see S1 below) — `deliberate_continue(previous_job_id=<interrupted job>)`, no human note needed.
  The status carries `resume{rounds_done, total_rounds, rounds_left, args, resumed_by}`: rounds done are counted from
  the stage (entering round N means N−1 are done; `decide` · `explain` · `commentary` · `report` mean all). The new job carries each
  seat's last position of the finished rounds as its summary ("결정문은 아직 없다") — fitted **per seat** inside the length the
  engine takes for a summary (8,000 characters up to a 300K window, 29,077 on 1M), so a 20-seat panel loses no seat (long
  positions are cut to an equal share with their full length marked; a chained earlier decision summary gets at most a
  third) — runs only the remaining rounds (at
  least 2 — the engine's floor), keeps the seats and the round numbering, and reuses the original arguments from the
  args file (a given human note is appended to the original one). Same question and kind only; a job resumes once
  (`resumed_by` / `resumed_from`); multi-stage jobs (from their last checkpoint) and jobs cut in round 1 start over with
  the same arguments — test-plan jobs count their finished rounds like single-stage jobs since S4 below. A
  graceful shutdown now leaves running jobs `interrupted` (not `cancelled`), so they can be resumed.
- **Progress survives a restart** (HA-09 S0 — portal `docs/request-1027/design-ha09-ha20.md` A5.1). The ledger is
  written when a job starts and when it ends; a restart used to skip the end: on TERM uvicorn 0.49 re-raises the signal
  after its graceful shutdown, so the process ends before any job task's `finally` runs; an open connection kept the old
  process (no limit) short of the lifespan shutdown while `start.sh`, which watched only the listener uvicorn closes at
  once, started the new instance next to it on the same ledger; and KILL / OOM run nothing. Every interrupted ledger was
  therefore still in its launch shape (`stage: start`, 0 turns) and R3 always started over. Now `_drive` appends every
  event it applies to `<DELIB_JOB_DIR>/journal/<id>.jsonl` (folder 0700, file 0600, no credentials; streamed token
  chunks, pings, `done` and the bodies of evidence given to seats are not written; each line goes to the kernel at once,
  `fsync` at stage · seating · checkpoint · decision · report boundaries). The restart sweep replays it onto the ledger
  with the same `_apply` before it closes the job — the folded ledger equals the memory just before death (stage,
  rounds, seats, turns, checkpoint, result; `finished_at` = the last event's time); a half-written last line is
  dropped, a journal with another head (`v` / id) is not folded. On shutdown the lifespan cancels running jobs and waits
  up to 1 s (`delib_jobs.SHUTDOWN_WAIT_S`) so they write the ledger themselves, and `start.sh` bounds uvicorn's
  graceful wait (`AGENT_GRACEFUL_S`) and waits for the old process itself, not its listener, before it starts the new
  one. The queue closes at the exit signal, not at the lifespan shutdown — a slot freed during the graceful wait no
  longer launches a queued job in the process that is going away (that job used to end `interrupted` and lose its R2
  requeue). A job's end write leaves the ledger alone when another process has already closed it (a restart sweep,
  maybe with `resumed_by` on it), so an overlapping old process cannot reopen a resumed job for a second resume. The
  journal follows the args-file rules: removed when the job ends or is resumed
  by its owner, kept 7 days for an interrupted job. A temp file left by a process killed while it rewrote the args
  file or a journal (`args/` · `journal/.<id>.<pid>.tmp`) is removed at startup unless its writer is still alive.
  Over `DELIB_JOURNAL_MAX_MB` (default 64) it writes one `j:cap` line and stops — the fold is then the state up to that
  line, with a warning. Exact resume is the next bullet (S1).
- **Resume in place at the round boundary** (HA-09 S1 — portal `docs/request-1027/design-ha09-ha20.md` A5.2 – A5.5,
  user decisions 10-31 A-2 · A-3 · A-4 · A-5 · A-6 (가)). An MCP job (single-stage engine `general` under the stage key
  `main`; the multi-stage and test-plan engines under their own stage keys since S4 below) also appends the engine's
  **resume data** to its progress journal, through a
  context variable that only the job task carries (`delib_resume.journal` — web deliberations have no journal and write
  nothing): `e:pre` before the round loop (seats with restored roles · origin · lookup hints, knowledge blocks, evidence
  counts, VOC · prepass · designated-tool blocks, as-of counts, the provenance integers of the phantom-ID gate, free-tool
  names, groups, window, round count, and SHA-256 digests of the topic blocks `base` · `base_blind` — **not** the
  caller's evidence bodies, which stay in the args file), `e:gather` after each round's free lookups (per-seat lookup
  blocks, the pool entries and original lengths it added, as-of counts, notice flags, evidence counts, newly learned
  integers, cross-exam targets), `e:raw` for each seat's raw JSON output **before** its `turn` event, and `e:round_end`
  (lost seats · reasons, `fsync`). The journal head carries `rv` (`delib_resume.RESUME_SCHEMA`, bumped by any commit that
  changes these lines) and `eng` (a digest of `deliberation.py`). Engine lines stop at three quarters of the journal cap
  with one `e:resume_off` line (public events go on to the cap), so such a job resumes through the summary path.
  When a job is interrupted (graceful shutdown, `_settle`, or the restart sweep's fold) the ledger gets
  `seat_resume {ok, sk, round, spoken, todo, why}` from those lines — `round` is the first round to run (all rounds done:
  rounds + 1, i.e. the chair), `spoken` the seats whose raw output of that round was written, `todo` the remaining seats
  that round will call (not yet answered or failed — seat order; S2 below). `deliberate_status` · `deliberate_list` show it
  under `resume.seat_resume`, the error text says so
  (`INTERRUPTED_MSG_EXACT`), and `rounds_done` now takes the last `e:round_end` when the stage lags behind it.
  `deliberate_continue` on such a job by its **owner with no changed values** (no human note · rounds · clauses · evidence
  · advanced) resumes **the same `job_id`**: `delib_jobs.resume_load` parses the journal (head `v` · id · `rv`, no broken
  line, no `e:resume_off`, `e:pre` present, each restored round's spoken ∪ lost seats = the seats) and checks that the
  caller's current groups still contain the groups of `e:pre` (A-5), then `delib_jobs.start(..., resume=…)` — a keyword
  only the MCP entry passes, never a request option — reopens the job synchronously (`interrupted → queued`, one more
  `attempts {cut_at, resumed_at, by, round, stage}`, turns of the cut round dropped so every seat appears once per round,
  the journal rewritten atomically to its head plus the carried resume data — the relaunched task does the same
  temp-file-and-rename rewrite when it opens the journal and appends to it, never truncating it) and sets
  `delib_resume.restore` on that job task's context only. The engine then skips the pre-round calls (VOC, prepass,
  designated tools, discovery, role restore, counter seats, knowledge), rebuilds the topic blocks from the same args and
  compares their digests, re-emits
  `personas`, restores finished rounds (raw outputs, pool, own lookups, as-of counts, flags, evidence counts, learned
  integers, round-1 anchors, lost seats) without calling a seat or re-emitting turns, and runs from the cut round with the
  same prompts the uninterrupted run would have used (same window and engine — a changed window, engine digest, round
  count or vanished free tool is announced on the `끊긴 심의 되살림` card, never blocked). Restored notices are not
  re-emitted (the free-lookup preparation's cards and warnings included — the tools are fetched again), so
  `evidence_omitted` holds each card once plus that card. A checkpoint job (`stop_after_round=1`) never restores round 1
  as a finished round, so the checkpoint still stops it (S2 continues that round seat by seat). The
  answer keeps the job id with `resumed {mode: "in_place", sk, round, spoken, todo, rounds_done, attempt}`; a second
  continue while it runs is refused, and a restart while it waits in the queue
  re-reads the resume data (`_requeue`) or puts the job back to `interrupted` when it cannot. Anyone else (same
  affiliation · admin — HA-06: the journal is never read for them), shrunk permissions, a missing · foreign-format ·
  capped journal, or changed values take the R3 summary path above, with the reason in
  `resumed.why` and the note (`resumed.mode = "summary"`).
  The free-lookup result cache is not restored — a resumed round may call a tool the uninterrupted run would have served
  from the cache. `/health.delib_journal {on, max_mb, errors}` (journal write failures since startup) and
  `/health.delib_folded` (jobs whose journal the restart sweep folded at this startup) show the journal side.
- **Resume inside the cut round, seat by seat** (HA-09 S2 — portal design A5.3 third bullet · A6 S2). The cut round (the
  first round without `e:round_end`) is continued, not re-run: seats whose `e:raw` was written before the cut are not
  called again — the engine re-emits their turns from the raw output (the ledger dropped that round's turns at the reopen,
  so a seat whose raw output was written but whose turn never reached the ledger also appears once; when the transcript
  cap `DELIB_JOB_TURN_MAX` was reached inside that round, its note row and warning go too, so the re-emitted turns fill
  the cap where the uninterrupted run did) and passes only the
  remaining seats to `_round_live` (`deliberation._then` puts the restored outputs first). A round's seats never see each
  other's output of that round, so the remaining seats get the prompts the uninterrupted run would have given them. A
  seat that failed before the cut has no raw output and is called again — had the job not been cut it would have been
  lost; one more try is better, and the `끊긴 심의 되살림` card says so. When the cut round's `e:gather` is there (its
  free lookups had finished), the lookups are not redone: the lookup blocks, pool additions and lengths, as-of counts,
  notice flags, evidence counts, learned integers and the cross-exam targets come from that line (`_gather_back`, shared
  with the S1 restore of finished rounds). Raw outputs without `e:gather` mean that round had no lookup phase, so none now
  either; with neither line the round's lookups run again from the start. The cut round's `e:gather` and `e:raw` lines are
  carried into the rewritten journal (not an `e:round_end` — the resumed run closes that round), so a second cut in the
  same round keeps the seats of both attempts. The round transcript keeps completion order — restored seats first, then
  the rest as they finish — so later rounds match an uninterrupted run in which the remaining seats finished last. The
  round-head card `좌석 직전 라운드 상한 초과` is not emitted again for a cut round that had progress (it is already in the
  ledger). `seat_resume.todo` and `resumed.todo` are the remaining seats, `INTERRUPTED_MSG_EXACT` and the in-place note
  say only those are called, and the `끊긴 심의 되살림` card states the cut-round facts first (the ledger keeps the first 400
  characters of a card). A checkpoint job (`stop_after_round=1`) cut after round 1 ended continues round 1 as the cut
  round — nobody is called again — and still stops at the checkpoint. S2 adds no line kind (S3 below raised `RESUME_SCHEMA`).
- **Decision, report and wiki only once** (HA-09 S3 — portal design A5.3 fourth bullet · A6 S3). After the last round the
  engine writes five more lines, each when its step has finished (every event of that step is written before it):
  `e:decision` after the chair (the chair text — the minutes-preserving text when the chair failed — with `failed` ·
  `knob` · `cause`), `e:plain` after the TL;DR and the plain explanation (the explanation and the decision text with both
  attached), `e:report_intent` right before the Report Archive call (`save`, `append_to`, the title and the decision text
  that is saved — web-citation and number checks attached), `e:report_saved` after the report step (`rid` and the note
  appended to the decision — a failed save too) and `e:wiki_sent` after the wiki step (its note and `off`, whether the
  wiki is known to be off). They are read only when
  every round is restored and are carried into the rewritten journal, so a second cut keeps them. Resuming in place skips
  each step whose line is there — no chair · TL;DR · plain-explanation call, no second save (the number and note are
  reused), no second wiki submission — and does not emit that step's status lines, cards or warnings again (they precede
  the line); stage events are emitted, so the ledger's stage ends where an uninterrupted run ends. A job cut between
  `e:report_intent` and `e:report_saved` may or may not have reached Report Archive, which has no idempotency key (portal
  C Q-R1): the resumed run emits one `report_maybe_saved` warning (`끝났는지 알 수 없어 …`) and saves again with the same
  blocks (an append job appends its page again); `save_report=0` writes the intent with `save: false` and never warns. A
  wiki submission cut in flight is sent again under the same source key (`delib:<job id>:<template>` — the job id does not
  change in place), which MX WhitePaper deduplicates when the body is the same. A failed chair stays failed: the resumed
  run saves the minutes and ends with the same `chair_failed` error, as the uninterrupted run would have. A job whose
  decision event already reached the ledger (cut before the outcome · result events) now resumes in place too instead of
  taking the summary path. The `끊긴 심의 되살림` card (kept steps first), the status line and the in-place note say what
  is kept (`보고서는 끊기기 전에 저장돼(#N) 다시 저장하지 않는다` …). `RESUME_SCHEMA` is 2 — a missing line now means "not
  done yet", which a journal written before these lines (1) cannot tell, so such a journal takes the summary path. A
  cut during the chair call (no `e:decision`) calls the chair again; the `의장 전사 상한 초과` card it emits again before
  that call is kept once by the notice rule below (10-31 — this was the open item here).
- **Inside a stage of a multi-stage or test-plan job** (HA-09 S4 — portal design A5.2 last row · A5.3 last bullet ·
  A6 S4, user decision 10-31 A-4 (가)). `sim-plan` · `build-plan` run their stages under the stage keys `sim-1` ·
  `sim-2` · `sim-3` and `test-plan` under `tp` (`delib_resume.STAGES`; the single-stage engine keeps `main`), each with
  the S1 – S3 lines. Right before stage 2, stage 3 and the test plan the engine also writes `e:stage_in` (fsync) with
  what it fetched outside the stage and what the earlier stage produced: stage 2 — stage 1's decision · clauses · seats
  (the checkpoint values), the seat switch result (`sim_seats` after discovery and role restore) and the in-house asset
  snapshot text appended to stage 2's human note; stage 3 — stage 2's decision and the seats; test plan — the material
  status text appended to its note. Stages 2 and 3 also record `wiki_off` (an earlier stage already reported the wiki
  as off — HA-08 reports it once per job); a stage entered from `e:stage_in`, like a restored wiki step (`e:wiki_sent`
  `off`), restores that state, so a later stage does not append the off note again. The cut stage is the stage of the
  **last stage marker** (`e:stage_in` · `e:pre`): stages run in order, so a later marker means the earlier stages
  finished. Resuming in place enters the cut stage from
  its `e:stage_in` — no stage-1 or stage-2 calls, no seat switch (`recommend_agents` · `get_agent_session`), no asset or
  material snapshot calls, and the carry-cut card `다단 승계 상한 초과` is not emitted again — and inside the stage
  S1 – S3 apply unchanged. Nothing is restored, and the summary path skips the finished stages by the ledger checkpoint
  (4c67229, unchanged), when the cut fell between stages: after `e:stage_in` but before that stage's `e:pre` (its
  pre-round), or after the ledger's checkpoint already names the cut stage (the seat switch and snapshot before the next
  `e:stage_in` — replaying the finished stage would cost nothing more than the checkpoint skip but could emit the next
  stage's carry card twice). `seat_resume.why`, `resume_load` and the restart sweep use the same rules. A cut inside
  stage 1 restores stage 1 and runs the seat switch and later stages as an uninterrupted run would; the clauses a stage
  passes on (`out["non_negotiables"]`) are now also collected from a restored converge round, so stage 1's checkpoint and
  stage 2's prompts match. The ledger records where the current stage's turns start (`turns_from`, set on its `personas`
  event) and the reopen drops only that stage's cut-round turns — every stage numbers its rounds from 1. `attempts[]`
  gains `sk`; `seat_resume.sk` and `resumed.sk` name the cut stage, as do the in-place note, the status line and the
  `끊긴 심의 되살림` card. `resume_info` counts `rounds_done` for single-stage jobs (`main` · `tp`), so a test-plan job that
  takes the summary path (someone else's continue, changed values) continues after its finished rounds instead of from
  scratch; multi-stage jobs keep `rounds_done` 0 there (a new job cannot apply one stage's rounds — the checkpoint is the
  summary path's unit). `RESUME_SCHEMA` stays 2: single-stage lines are unchanged and earlier multi-stage · test-plan
  journals hold no engine line at all (no `e:pre` → summary path).
- **Notices at the cut point only once** (HA-09 leftover, 10-31). A place's notices — warnings and cards not given to
  seats, the two kinds the ledger keeps — reach the ledger before that place's resume line: a round's head card
  (`좌석 직전 라운드 상한 초과`) and lookup notices (`as_of_unconfirmed` · `risk_read_not_visible` · image-read misses ·
  `자기 조회 결과 상한 초과` · `free_gather_failed`) before its `e:gather`, its seat-loss and serialisation-cap notices before its
  `e:round_end`, and the decision stage's chair transcript card, output-cut warning and summary · explanation notices
  before `e:decision` · `e:plain`. A cut in between made the resumed run redo that work and put the same notice in the
  ledger a second time. The engine now writes `e:round_in` (round `r`, or rounds + 1 for the decision stage) when it
  enters a place it runs (before the round-head card); the notices journaled after it are that place's.
  `delib_resume.parse` takes the cut place's notices (plus `e:note` lines carried from earlier attempts — public events
  cannot be carried, the restart sweep would fold them again) and carries them as `e:note`; the relaunched job
  (`delib_resume.Seen`, set by `_drive`) is on from that place's `e:round_in` to its `e:round_end`, its stage's
  `decision` event or the next stage marker, and does not apply or journal a notice equal to one of them — each equal
  notice once, as often as it was there, so a notice that recurs within the place keeps its count and a different one
  (the redone lookup ended otherwise) is applied. `RESUME_SCHEMA` stays 2: both lines are additive (an earlier journal has
  no `e:round_in`, resumes as before and keeps such a duplicate; an earlier build ignores the lines).

- `POST /seat-eval` · `GET /seat-questions` · `POST /seat-questions/label` · `POST /seat-questions/ingest` — the seat-choice
  baseline windows (shared secret; see "Seat-choice baseline" below). `/health.seat_eval` `{secret, busy}`,
  `/health.seat_questions` `{collect, days, written, error, labelers}`, `/health.core_vocab.personas`.

## Run (dev)

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
VLLM_BASE_URL=http://127.0.0.1:8000/v1 VLLM_MODEL=qwen2.5-7b-dev \
  .venv/bin/uvicorn app:app --port 9009
```

vLLM itself: see `HWAXPortal/docs/dev-vllm-setup.md` (apptainer `:latest` +
`PYTHONNOUSERSITE=1`, Qwen2.5-7B-AWQ).

## Env

| var | default | meaning |
|---|---|---|
| `VLLM_BASE_URL` | `http://127.0.0.1:8000/v1` | OpenAI-compatible inference base |
| `VLLM_MODEL` | `qwen2.5-7b-dev` | served model name |
| `LLM_CONTEXT_TOKENS` | _(unset — 128000)_ | The window, normally read from the server's `/v1/models` (`max_model_len`). Set by a person, it is also a **cap** on the server's answer (`min(server, this)`, `source` `env` — portal `docs/delib-ops` R5): a pool of servers with different windows sets the smallest one here. Unset, it is only the value used while the server cannot be read |
| `LLM_CONTEXT_TTL_S` | `600` | Re-ask the window this often, in the background (callers get the current value and never wait). A re-asked answer is taken **only when smaller** — widening needs a restart: a pool's busy small server can be missed by `least_conn`, and a window that moves changes the card-review `limits_rev`, which holds the risk app's runs. A larger answer shows in `/health.context.wider`. A failed re-ask keeps the value and tries again after 60 s. `0` = keep the first answer for the process's life (the old behavior) |
| `LLM_CONTEXT_SAMPLES` | `3` | `/v1/models` asks per lookup; the smallest answer wins (a pool answers from a different server each time). `/health.context` shows `tokens`, `source`, the last `server` answer and its `samples`, `env_cap`, `wider`, `reask_s` and `asked_s_ago` |
| `MCP_CONFIG` | _(unset)_ | path to a gitignored JSON file holding the gateway entry + token (takes precedence) |
| `MCP_SERVERS` | _(empty)_ | fallback `name=url` pairs when `MCP_CONFIG` is unset (no auth headers) |
| `DELIB_JOURNAL_MAX_MB` | `64` | Size cap of one job's progress journal (`<DELIB_JOB_DIR>/journal/<id>.jsonl`). Past it the journal writes one `j:cap` line and stops; a restart then folds the progress up to that line. |
| `PERSONA_HELPER_KNOWLEDGE` | `1` | Web chat only (user decision 2026-11-22): each **helper** expert that is a domain expert (`pinned_agents[1:]`, not an HE-team MCP operator) gets its knowledge cards looked up at turn start with the same query as the main expert, all helpers **at once**, and one block per helper (`[보조 <key> 지식카드 — …]`) in the turn notes; a miss or a degraded lookup is said in that block, on a status line, and (degraded) as a `knowledge_degraded` warning naming the helper. The voice stays the main expert's. `0` = the old prompt, byte for byte (only the "call `agent_search` yourself" line). Thinking, deliberation, risk review and routines are untouched. |
| `PERSONA_HELPER_KNOWLEDGE_BUDGET` | _(unset — from the window)_ | Total characters for **all** helpers' excerpts, split evenly among the helpers that are searched. Unset (or negative): half of `CHAT_KNOWLEDGE_BUDGET` on a narrow window (`_wide()` false — below about 300K tokens; 12,000 → 6,000), equal to it on a wide one — so a box that lowered the main expert's share (dev 16K: 3,500) lowers this too. One helper's share never drops below one card line (732). `0` turns the lookup off like `PERSONA_HELPER_KNOWLEDGE=0`. The main expert's `CHAT_KNOWLEDGE_BUDGET` is not reduced. |

### Time limits

A deliberation with 20+ seats on a shared LLM can run for hours. Every limit on that path is an
env knob; an inner limit must stay smaller than the one that wraps it, and nothing here cuts a
whole deliberation by wall clock. Values are read once at startup (restart to apply); the
`AGENT_*` ones are read by `start.sh`.

Chain (seconds, inner < outer): LLM connect 10 < one attempt 1800 < one logical call 3608 <
chair worst case 7216. On a box with the external responder on (`EXTERNAL_LLM_ENABLED=1`), one
external call is bounded by 2×`EXTERNAL_LLM_WAIT_S` + 2×`EXTERNAL_LLM_ANSWER_S` = 3000 and must stay
below one logical call (otherwise the path stays closed). Tool calls: gateway 600 (outer 660) <
`MCP_CALL_TIMEOUT_S` 900. The
knowledge lookup (180) is a fallback switch, not a layer. Limits that wrap this server — the
risk app's panel wall clock and the portal / nginx / risk-app idle limits — live in those repos
and must stay above one logical call at the request maximum (2×`DELIB_TIMEOUT_MAX_S`+8 = 28808).

The longest stretch with **no stream event** is longer than one logical call. A seat turn chains
1 + parse retries of them and emits nothing in between (`DELIB_PARSE_RETRIES`, default 1; the quote
contract `DELIB_REBUT_QUOTE`, on by default, raises it to at least 2) — 3×3608 = 10824 by default —
and a free-lookup seat chains more (its LLM steps plus tool calls). `deliberate_status` reports the
seat-turn figure as `quiet_ok_s`: inside it the job is waiting; past it the job is **not** proven
hung — with the call limits on, every inner wait is finite and a running job ends by itself.
Nothing is cut on this value. It matters to the outer idle limits only when the heartbeat is off
(`DELIB_HEARTBEAT_S` below).

| var | default | meaning |
|---|---|---|
| `LLM_CONNECT_TIMEOUT_S` | `10` | Connect timeout to the LLM endpoint, for chat and deliberation alike. Kept short on purpose: it detects a dead server, it does not measure a slow one. |
| `DELIB_TIMEOUT_S` | `1800` | Read timeout of **one attempt** of one deliberation LLM call (seat turn, free-lookup step, chair, summary). Not a limit on the whole deliberation — there is none. `0` = unlimited (logged at startup). Does not inherit `LLM_TIMEOUT_S`. A single request may ask for more with `delib_opts.timeout_s`, up to `DELIB_TIMEOUT_MAX_S`. |
| `DELIB_TIMEOUT_MAX_S` | `14400` | Largest per-call timeout a request may ask for (`delib_opts.timeout_s`, MCP `advanced.timeout_s`); the floor is 10. A value outside the range runs at the nearest end and the stream says so (card "요청 값 상한 초과", job ledger `evidence_omitted`). The **default** is the contract number: portal `DelibOpts.timeout_s` (`le`) and the frontend clamp must equal it (portal test `test_delib_timeout_cap_contract`). Values below 10 are read as the default. |
| `DELIB_LLM_MAX_RETRIES` | `1` | openai SDK retries for deliberation calls (a timeout retry restarts generation from scratch). Worst case of one logical call = (1+retries)×`DELIB_TIMEOUT_S` + backoff = 3608 s by default; outer limits (risk app panel wall clock, portal/nginx idle limits) are sized on this. |
| `DELIB_CHAIR_RETRIES` | `1` | How many more times the chair's decision synthesis is called after it fails (timeout or error); `0` = never again. No separate timeout — it uses `DELIB_TIMEOUT_S`, so the worst case is (1+this)×one logical LLM call (7216 s by default). If it still fails the rounds are kept: the seats' last positions go out in the decision slot, the report (minutes) is saved, the stream ends with `error` code `chair_failed`, and the job can be continued. |
| `LLM_TIMEOUT_S` | `900` | Read timeout of one attempt of a chat / Thinking / pre-deliberation helper call. `0` = unlimited (logged at startup). Used to be unset = unlimited. |
| `LLM_MAX_RETRIES` | `2` | openai SDK retries for chat calls (the library default, now named). |
| `LANGCHAIN_OPENAI_STREAM_CHUNK_TIMEOUT_S` | `300` | Chat **streaming** only: longest gap between chunks, including the wait for the first token. Exported by `start.sh` (the library default is 120). Deliberation calls do not stream and ignore it. On a streaming box it fires before `LLM_TIMEOUT_S`; the chat then says `LLM 이 N초 동안 토큰을 보내지 않았습니다(LANGCHAIN_OPENAI_STREAM_CHUNK_TIMEOUT_S)` — at the end of a partial answer, on the auto-retry status line, or as the final error when `CHAT_AUTO_RETRY=0`. |
| `THINK_SEAT_TIMEOUT_S` | `600` | One seat's answer in Thinking mode; past it only that seat drops out (`N초 초과(THINK_SEAT_TIMEOUT_S)`). Shorter than `LLM_TIMEOUT_S` on purpose — a per-seat cap. Was 180, which every seat exceeded while a large deliberation held the shared LLM. |
| `MCP_CALL_TIMEOUT_S` | `900` | How long this server waits for one tool call through the gateway (seat lookups, VOC, role restore, report save). Set as the MCP session request deadline; `0` = none. Must stay **larger** than the gateway's `GATEWAY_CALL_TIMEOUT` (600, outer deadline 660) — the gateway should expire first and name the slow backend; this is the last net for a hung gateway. |
| `KNOWLEDGE_TIMEOUT_S` | `180` | One seat's knowledge-card lookup (`agent_search`) before the round starts; on expiry it asks once more in `KNOWLEDGE_FALLBACK_MODE` and the seat's status line says so. Intentionally **shorter** than the gateway limit — it is the switch to the fallback, not a wrapping layer. Must stay above AIDataHub's `DB_POOL_TIMEOUT` (60) + `AIDH_SEARCH_STATEMENT_TIMEOUT_S` (90). |
| `DELIB_HEARTBEAT_S` | `15` | While a deliberation stream has nothing to send, emit `event: ping` / `data: {"idle_s", "ts"}` at this interval so proxies and idle read timeouts see a live stream. `0` turns it off — then every outer idle limit (portal `AGENT_STREAM_IDLE_TIMEOUT_S`, nginx `NGINX_AGENT_READ_TIMEOUT`, risk app `HWAXRISK_ENGINE_READ_TIMEOUT_S`) must exceed the silence of one seat turn, (1 + parse retries)×((1+`DELIB_LLM_MAX_RETRIES`)×`DELIB_TIMEOUT_S`+8) = 10824 s by default — not one logical call (the startup log prints the figure for the box). Consumers must ignore unknown event names. |
| `AGENT_RESTART_FORCE` | `0` | `start.sh` will not stop a running instance that reports running or queued deliberations — a restart cuts all of them. It prints the counts and exits `3` (skipped), leaving the instance up. When the instance reports `delib_queue_durable: true` (the queue survives a restart), queued jobs no longer block — only running ones do. `1` restarts anyway. If the counts cannot be read (no answer, older build) it says so and restarts. |
| `AGENT_STOP_GRACE_S` | `4` | The longest `start.sh` waits, after TERM, for the old process to exit when it replaces a running instance; then it `kill -9`s the old PIDs, and it starts the new instance only once they are gone (it used to sleep this long and kill only what still listened — uvicorn closes the listener at once, so the old process kept running next to the new one). Not a wait for deliberations to finish. A value below `AGENT_GRACEFUL_S` + 3 s (running jobs folding into the ledger 1 s, analysis routines 2 s) is raised to that sum, with a warning — under it the old instance is killed before it writes its jobs' progress (the progress journal still lets the next start fold it). Was `2`. A value that is not a plain number (trailing comment or space, a unit) is read as the default, with a warning. |
| `AGENT_GRACEFUL_S` | `1` | `start.sh` passes it as uvicorn's `--timeout-graceful-shutdown`: on TERM, open connections (web chat answers · web deliberation SSE) get this long to close, then they are cut and the lifespan shutdown (which folds running jobs) runs. A web chat answer still streaming at a restart is cut at this bound — before HA-09 S0 (uvicorn's default: no limit) it finished in the old process, which stayed up next to the new one. A longer value keeps such answers but delays the new instance by as much (`start.sh` now waits for the old process). Whole seconds only (uvicorn takes an integer); anything else is read as the default, with a warning. |
| `AGENT_HEALTH_PROBE_S` | `3` | How long `start.sh` waits for `/health` when it asks the running instance for those counts. A value that is not a plain number is read as the default, with a warning — it no longer turns the guard off. |
| `EXTERNAL_LLM_WAIT_S` | `300` | External responder only (`EXTERNAL_LLM_ENABLED=1`): how long a task waits while the owner's workflow shows no sign of life, then `external_worker_absent`. Full meaning under External responder. |
| `EXTERNAL_LLM_ANSWER_S` | `1200` | External responder only: how long a claimed task may take to its final submit; requeued once, the second miss is `external_answer_timeout`. 2×this + 2×`EXTERNAL_LLM_WAIT_S` must stay below one logical deliberation call (3608 by default) or the path stays closed. |

### MCP result pages

Claude Code takes an MCP tool result only up to `MAX_MCP_OUTPUT_TOKENS` (default 25,000 tokens); past it
the client saves the result to a file instead of showing it. A wide-window transcript batch, decision or
job list is far larger, so `deliberate_transcript`, `deliberate_result`, `deliberate_status` and
`deliberate_list` split a large response into pages (`page.part` / `page.next` / `page.pieces`,
`mcp_pages.py`) and never cut it. `deliberate_start` / `deliberate_continue` echo only the head of a long
question (`question_chars`, full text via `deliberate_status`). Pages are re-cut on every call, so a page
that does not join the previous one (`from` off) means the job changed in between — fetch again from part 1.

| var | default | meaning |
|---|---|---|
| `DELIB_MCP_PAGE_CHARS` | `25000` | Page size in characters (1 char ≈ 1 token against the client limit). Lower it together with a lower `MAX_MCP_OUTPUT_TOKENS` on the client. Floor 4000. |

`deliberate_list` and the restart sweep read a small per-job list index (`<DELIB_JOB_DIR>/list/<id>.json`,
written next to every ledger write) instead of the full ledger, which grows to MBs in a wide window. The
index carries the ledger's mtime and size; a stale or missing index is rebuilt from the ledger on the next
read, so the `list/` folder is derived data and may be deleted.

### Waiting status and short views

`deliberate_status(job_id, part, wait_s=0, brief=False)` and `deliberate_result(job_id, part, view="full")` take optional
token-saving arguments (portal `docs/token-saving` P3 · P4a, user decision 11-02). Without them the answers are byte-for-byte
the old ones — the routine executor (`routine._job_status` · `_delib_step`, which reads every page of the full result), the
portal and the gateway call with the defaults.

- `wait_s` — the server waits instead of the caller polling in a loop. It re-reads the in-memory job ledger every 0.5 s (no LLM
  call) and answers once `status`, `stage` or `round` differs from the call start, or the job is over. The answer carries
  `wait{wait_s, waited_s, woke, changed?, clamped?}`; `woke` is `ended` · `changed` · `timeout` · `closing` (this server got its
  stop signal — answered inside uvicorn's graceful window) · `paused` (the new-deliberation pause came on during the wait; a
  pause already on at call start does not wake it, or the caller would spin through the whole pause) · `untracked` (only a
  ledger file says running — nothing in this process changes it). Out-of-range or non-numeric values are clamped and
  `clamped` says so. `page.next` keeps `brief` and drops `wait_s` (later pages come at once).
- Time layers (dev, 11-02): gateway per-call limit 600 s (backend read 660) · nginx 3600 · SSE ping every 15 s keeps the
  connection alive · mcp-remote has no per-request limit · Claude Code's `MCP_TOOL_TIMEOUT` default is very large. The cap stays
  below the smallest of them. A gateway restart waits only `GATEWAY_DRAIN_TIMEOUT` (30 s) for calls in flight, so a waiting
  call may be cut then — the client simply calls again.
- `brief` — the large fields repeated on every call become heads and counts: `question` → `question_head` (80 chars) and
  `question_chars`, `seats` → `seat_count`, `warnings` → `warnings_total` (already there), `evidence_omitted` →
  `evidence_omitted_total`. Every other field stays as it was.
- `view="summary"` — only what a decision needs, copied from the ledger (never written): `decision`, `votes{tally, unanimous,
  seats[{seat, stance, responded}]}`, `minority` (each non-agreeing seat's last-round turn as shown on screen, with
  `say_clipped` · `say_full_chars` when shortened), `numcheck{unsourced, unsourced_count, checked}` (the engine's
  `evidence.unsourced_numbers` on the decision), `report_id`, `report_url`, and `full_parts` (pages of the full view). A field
  the ledger lacks is `null` with the reason in `missing`. The engine puts `numcheck` on the `decision` event and `votes` on
  `outcome`; the ledger keeps them with `tally`, `unanimous` and the RA `url` (`report_url`). Jobs from before this build lack
  them, and the summary says so.

| var | default | meaning |
|---|---|---|
| `DELIB_STATUS_WAIT_MAX_S` | `240` | Longest `deliberate_status` wait. Above 540 is read as 540 (warning) — it must stay below the gateway's per-call limit (600) or a waiting call ends in a gateway error. Negative is 0 (waiting off — every wait answers at once, with `clamped`). Not a number is the default, with a warning. Read once at startup. |

### Deliberation subject (portal docs/project-insight-graph M1)

A deliberation can carry one **subject** — the project and stage it is about (`delib_subject.py`). The caller gives
`{sp_task, round, text, artifacts}` (MCP `deliberate_start(subject)` · `deliberate_continue(subject)`, web
`delib_opts.subject`); any other field — `sp_state`, `sp_resolved_by`, `round_by` — is refused, because the server writes
those. No subject means nothing is linked: the ledger has no `subject` field and the answers are the old ones.

- `sp_task` is an SP hub `plm_task` key (the live hub keys tasks by name; the code sits in `task_code`). The server calls
  StepForge `find_plm_task` itself through the gateway's call-only alias `heaxstep_forge_find_plm_task`, with the same
  credentials the deliberation's tools use (web: the person's PAT; MCP job: the gateway secret plus the identity and group
  headers). It is `confirmed` only when exactly one result row has that key, character for character, and the hub still
  lists it as active. The echoed `query`, partial matches, rows matched by task code or alias, two equal keys, an inactive
  row (deleted or merged in the hub), a tool error, an unreachable gateway or the 20 s limit all leave it `claimed`, with the
  reason in `sp_why` (which never repeats other rows' keys); the deliberation still starts. No `sp_task` is `none` (no call).
- `round` is one of `pre · dv1 · dv2 · dv3 · dvr · pv1 · pv2 · pv3 · pvr · pra · mp` after NFKC, removing Unicode
  White_Space characters and lower case — nothing else (a BOM or a zero-width space stays and does not match; the portal
  picker uses the same character class). `2차`, `C2` or `양산` is no stage: `round` is `null` (stage unknown) and the text
  stays in `text`.
- `artifacts` are design data: `mcad` StepForge `project_id` (23 hex), `ecad` ODB hub `job_id` (16 hex), `cae` DynaForge
  report id (ULID), each with an optional `app` and `rev`.
- Risk-review deliberations (`chair_template` risk-review, `started_by=app`) take no subject — a risk review's subject is the
  risk app's project. MCP refuses the call; the web path says so in a status line and runs without it.
- The subject goes to the job ledger and its list index, never to the engine — the decision, the Report Archive report and the
  wiki source cannot carry it. On the web path the server emits `delib{kind: "subject", subject}` just before the engine
  starts — only when a deliberation runs, not when `/심의` asks back for a topic; the portal relay keeps that record in the
  reply's meta (the browser's copy is never stored).
- `deliberate_continue` inherits the previous job's subject without resolving again. A new one is attached when the previous
  job had none or only a `claimed` one (that is how a wrong key is corrected); once confirmed, the same subject passed
  again is inherited and a different one is refused. Continuing as a risk review drops it.
- `deliberate_list(subject={sp_task, round?})` needs an identity and lists, among the jobs the caller may read (owner · same
  affiliation · admin), only `confirmed` subjects with that exact key — `round` omitted is every stage, `unknown` is the
  stage-unknown bucket only. It scans the newest `LIST_SCAN_MAX` (300) ledger files; `window.complete` is false when older
  ledgers were left unread (the scanned count is not returned — it would show the box's volume).

### Insight cards (portal docs/project-insight-graph M2)

A deliberation with a `confirmed` or `claimed` subject that is not a risk review is **armed** (`deliberation.INSIGHT_ARM` —
MCP jobs in `delib_jobs._make_spawn`, the web path in `_with_delib_images` once the subject event is out). An armed
deliberation emits one `delib{kind: "insight"}` per stage, right after `outcome`, built by code from what the engine already
has — no new LLM call. The engine still does not see the subject; the card carries none.

- Fields: `stage` (that stage's chair template), `claim` (the "■ 핵심 요약" bullets, else the "### 한마디로" line of the plain
  explanation, else empty; 500 characters, cut at a line), `claim_from`, `tally`, `report_id`, `report_url`, `model`,
  `calls` (evidence markers for seat lookups, caller evidence with a tool and designated tools — tool, arguments up to 1,200
  characters, result sha256, ok; `ref = call:<16 hex>`; 60 at most), `tools` (every evidence tool, including VOC recall,
  the evidence prepass and persona knowledge — restored from `e:pre.ins_tools` on an in-place resume), `apps` /
  `apps_unknown` (gateway `/tools-map`), `untracked` (inputs with no evidence marker, so their scope is unknown — `evidence`
  for caller evidence without a tool, `note` for the caller's human note, `summary` for a caller's continue summary, `images`),
  `refs`. Designated-tool markers are restored from `e:pre.ins_calls` on an in-place resume. Within one deliberation the
  later stage's card carries the earlier stages' evidence tools and `untracked` flags, plus the tools the stage prep called
  (test-plan material snapshot, sim stage-2 asset snapshot) — `deliberation.INSIGHT_CARRY`, saved in `e:stage_in` and the
  stage checkpoint. No card when the chair produced no decision.
- MCP jobs keep the last card per stage in `job.insights`. A normal `deliberate_continue` now records `continues` (the
  previous job id) on the new job.
- `GET /insights/cards?since=&limit=` (gateway secret, like `/seat-questions`) lists finished jobs (`done` · `error`) with an
  owner, a `confirmed` / `claimed` subject, no risk-review chair or `started_by=app`, and at least one card, oldest first —
  `{contract: "insight-cards/1", items, next_since, complete}`. The portal pulls it; the engine never pushes.
- `POST /deliberate/subject/confirm {subject, groups, user_email, user_pat, chair_template?, started_by?}` resolves a subject
  with the M1 rule for the portal (workflow conversations, the owner's waiting queue). A person's PAT is required.

### Chair commentary (portal docs/delib-breadth W3)

After the plain explanation and the two audits (web citations · numbers), before the report, the chair explains the logic
from evidence to conclusion with general domain knowledge — four parts: the chain from evidence to each decision item and
where it leaps; an explanation through general knowledge, every item tagged `[배경지식]`, numbers only as hedged typical
ranges and never as decision evidence; what the deliberation did not cover; how reliable each part is. It never changes
the decision: it is appended as `■ 의장 해설 — <model> · 배경지식 포함(결정의 근거가 아니다)` (so the conversation copy,
RA report, job ledger and `deliberate_result` carry it), sent as `delib {kind: commentary, text, model, by}` (stage
`commentary`, after `explain`), and kept in the job ledger as `commentary` (`deliberate_result` full view). Module
`delib_commentary.py`. Input: question, decision (without the plain explanation just added), each round's seat positions
(one-liner, reads, concerns, `general` when present, last-round stance), dissent, evidence titles (caller evidence `[e:N]`
and seat lookups — no bodies), fitted to the chosen model's window with the engine's post-turn arithmetic
(`_text_turn_room`); a cut is reported as the card "의장 해설 입력 상한 초과".

| var | default | meaning |
|---|---|---|
| `DELIB_COMMENTARY` | `auto` | `auto` = Claude when the web deliberation's requester gets web chat Claude (the chat's rule: Claude on, entitlements + user email, `CLAUDE_CHAT_FOR` all or `feat:chat-claude`; box default model, effort `high` when `CLAUDE_CHAT_EFFORTS` allows it, else the box default), else this deliberation's LLM. Entry points that do not know the requester's entitlements (MCP jobs, the risk app runner) always use the deliberation's LLM. `llm` = always the deliberation's LLM (nothing leaves the box). `off` = no step. Unknown values read as `llm`. Read per request. |

A Claude failure falls back to the deliberation's LLM, refitted to its window (warning `commentary_claude_failed`); if
that fails too the decision stays as it was (warning `commentary_skipped`). Not run when the chair failed or for the
risk-review family (`risk-review` chair, panels the risk app starts — D-18). A resumed job whose report step was
restored (`e:report_intent`) does not call it again. The test suite turns it off (root `conftest.py`).

### Usage roll-up (portal admin usage statistics)

- `GET /usage-rollup?since=YYYY-MM-DD&until=YYYY-MM-DD` · `POST /usage-rollup {since, until, exclude?: [email]}` (gateway
  secret only — a call carrying `x-hwax-user` gets 403) counts the MCP deliberation job ledger per KST day for the portal's
  daily fold (HWAXPortal docs/ops-dashboard M2). `{contract: 1, jobs: [{day, kind, status, llm, n, with_report, seats, seated,
  rounds, dur_s, dur_n}], actors: [{day, user, aff, n}], anon: [{day, n}], ledger: {first_day, scanned}, note}`. A job
  belongs to the day it was queued or started. Read-only; it reads the list index only (`delib_jobs.usage_heads`), never the
  question or the decision. Web-chat deliberations, routines and card review leave no durable ledger here, so they are not
  in it — the `note` says so. An empty range defaults to the last three days; more than 400 days is refused (422).
- The same answer carries per-person LLM tokens (`llm: [{day, user, kind, model, calls, unknown, tokens_in, tokens_out, cache_read}]`,
  `llm_since`) — `usage_tokens.py` (user decision 2026-11-22, admin-only on the portal, 400 days). Every LLM built by the app's
  factory (`_mk_llm`) and the external responder carries a non-streaming callback that reads only the usage and model name of a
  finished call; the person and kind come from a context scope (`usage_tokens.tag(user=…, kind=…)` — the chat turn, MCP
  deliberation jobs, deliberation prep and catalog endpoints set the person from the portal's `user_email`; thinking,
  deliberation, routines and card review set the kind). Calls without usage (streamed calls unless `LLM_STREAM_USAGE=1`, the
  external responder) count as `unknown` — never guessed. Counts are buffered in memory and added to
  `USAGE_TOKENS_DIR` (default: the job ledger's sibling `usage/`, 0700/0600) every 30 s, on a roll-up request and at exit.
- When a tool load goes out with service credentials (no `X-HWAX-User`) inside a person's scope, `_tools_by_name` adds the
  audit-only header `X-HWAX-Audit-For: <email>` (`_with_groups(audit_for=…)`). The gateway writes it only into the audit line's
  `audit_for` field; it is an unverified claim and changes no permission, identity, cache key or masking. The cached chat agent
  (`_agent_for`) never gets it.

### Card review

`card_review.py` — one expert checks their own knowledge cards against one review unit (risk-review
redesign M2, `HWAXPortal/docs/risk-review-redesign/M2.md` §4 is the contract; M3 adds two kinds, the long-document
search, `mech` and drain — `M3.md` §4.3–4.7). The risk app calls it through
the portal relay `/agent/card-review/*`, which overwrites the four identity fields (`groups`, `user_email`,
`user_pat`, `entitlements`). Not a meeting: no tools, no seats, one LLM call per request (plus repairs).

| route | what |
|---|---|
| `GET /card-review/limits` | Budgets derived from the context window (`ctx_source` = `server` · `env` · `fallback`, `ctx_retrying`), `kinds` (five) and `cell_kinds` (four — `ctx_too_small` looks at these only; a box that cannot run `summary` says `runnable.summary=false` and keeps doing cell work), per kind budgets (`noinput.items_max`, `summary.{line_max, narrative_max, cover_max, cover_hard_max}`, `verdict.mech_max`, `offcard.longdoc_max`), `llm_max_tokens` + `max_tokens_source` (`card_review` · `delib` · `none`), `search.timeout_s`, versions (`prompt_rev` per kind, `norm_rev`, `limits_rev_by_kind{sweep, verdict, offcard, noinput, summary}` — each kind's rev hashes only the inputs that move that kind's budget; verdict·offcard·noinput share the unit cap so they share those inputs; `summary` also hashes `CARD_REVIEW_PARSE_RETRIES` (it sets `cover_hard_max`) — and `limits_rev`, the global rev an M2 app compares, now a hash of the four cell kinds' revs so summary-only knobs do not move it) and `gate{limit, limit_reason, active}`. A cell kind that cannot emit one row with the output cap (`k_out` 0, no sweep/offcard/noinput row) is `runnable=false` and `ctx_too_small{reason: output_cap, need_max_tokens}`; a window that is too small is `reason: window` with `need_ctx_tokens`. `ctx_too_small.reason_by_kind{<cell kind>: output_cap · window · output_too_large}` gives each kind its own reason (a `run` 422 carries its kind's), and `need_ctx_tokens` is measured at the raised output cap, so a box short on both gets both numbers in one answer. |
| `POST /card-review/pack` | `{agent_key}` → all of the expert's cards, normalised (`pack_hash`). User PAT only — a rejected PAT stops with `credential_*` (the remaining card fetches are cancelled at once), it never falls back to the service account. At most 2 packs are built at a time; a request that cannot get a slot within 30 s gets 429 `review_busy{retry_after_s, limit}` instead of queueing past the portal's unary timeout, and a build whose caller has gone away is cancelled. |
| `POST /card-review/plan` | `{cards[{alias, record_id, checkable, chars}], units[{unit_id, manifest_chars, body_chars}]}` → verdict decks, sweep decks, manifest pages, `oversize`, `soft_over`, `pair_over[{deck_id, unit_id, need, have}]`, planned against the current `limits_rev` (the answer also carries `limits_rev_by_kind`, read only — `expect` still takes `limits_rev` only). Every (verdict deck, unit) and (sweep deck, manifest page) pair it hands out fits the window; a pair that only fits card by card is listed in `pair_over` (run those cards for that unit as `solo`), and a unit that does not fit even with its largest card is in `oversize.units`. |
| `POST /card-review/run` | One call (`kind` = `sweep` · `verdict` (`fwd`·`rev`·`solo`) · `offcard` · `noinput` · `summary`). SSE: `status{step:"search"}` (offcard with `extra.search` only) · `status{step:"attempt", n}` · `ping{idle_s, ts}` · `result` · `error{code, message, infra, retryable, knob?}` · `done`. No `hello` frame. |
| `POST /drain` · `GET /drain` | The update-all drain flag (not relayed by the portal, loopback only): `{on, scope: all\|panels, ttl_s \| until_idle{grace_s, max_s}, hold?, by, reason, force?}`. Life only grows; a `hold` flag is changed only by a `hold` request (a `hold` with no `ttl_s`/`until_idle` lives until a human turns it off — it does not inherit an earlier TTL); turning off needs the same `by` (or `force`) — otherwise 409 `drain_held`. A non-`hold` request from a `by` that is not the live flag's owner is refused with 409 `drain_owned` (the body's `drain` names the owner, `scope` and `until`; nothing is merged — update-all reads any 409 as "someone else owns it, don't touch"); a `hold` request is accepted from anyone and takes ownership. TTL flags are capped at 6 h: one request's `ttl_s` ≤ 21,600 (above is 422 — the portal clamps), a renewal by the owner while the TTL is alive extends the life and restarts the 6 h window (a renewer is not a forgotten flag; one that stops renewing dies at its last renewal + `ttl_s`), a TTL request after the TTL part died (e.g. the flag lived on through `until_idle`) starts a fresh TTL, and a remaining life longer than the cap — a clock that went back — is not trusted; `hold` flags are exempt. `ttl_s`/`max_s` must be finite; `by` is cut at 120 characters and `reason` at 300. A flag file with any bad field (or one that fails to evaluate) reads as off and is deleted; an unreadable file reads as off and is logged once per 5 min; failing to record `until_idle.idle_since` on a read keeps the flag alive (logged once per 5 min) and the grace clock is
kept in memory, so the flag still ends after `grace_s`; a released flag whose file cannot be removed logs its release once per
5 min. A flag that cannot be written — or, on `on:false`, removed — is 503 `drain_unavailable`. `scope=all` makes the gate 0 (`review_busy{reason:"draining", retry_after_s: 60}` for run and pack), `panels` only tells the risk app not to pick new panels. The flag is a file (`DRAIN_STATE_PATH`, default `<ARTIFACT_DIR>/review-drain.json`) and survives a restart. |

Request models are `extra="forbid"` at every level, nested items included: an undeclared field is a 422
`unknown_fields` naming its path (`extra.known.0.reason`), not silently dropped (rejections echo caller values cut at 80 characters each — `fields` lists at most 20 with `fields_n` the full count). The `run` body (`?` = optional,
text fields accept `null` as empty):

| field | shape |
|---|---|
| `kind` · `variant` · `target_key` | `sweep` · `verdict` (`fwd`·`rev`·`solo`) · `offcard` · `noinput` · `summary`; `variant` is `null` except for verdict |
| `expert` | `{key, name?, domain?, role?}` — `key` is 1–120 chars without whitespace, `«»`, braces or brackets. `null` for (and only for) `summary` |
| `summary` | `{scope{kind: domain\|target, key, label?}, rows[{ref, text}], must_cover[ref], blocks[{name, title?, text?}]}` — `summary` only; rows get `R001…` aliases, `must_cover` above `cover_hard_max` is 422 `cover_too_large`, an assembled prompt above `p_hard` is 422 `over_budget` (never re-split) |
| `cards[]` | pack cards exactly as `/pack` returned them (`alias`, `sections[{sid, title, text}]`, …), sent back unchanged |
| `digest[]` | `{alias, type?, title?, record_id?, card_id?}` — background cards shown by title only (verdict · offcard) |
| `unit` | `{unit_id, kind?, title?, summary?, notes?, lines[], context[], evidence[], missing[], unit_hash?, summary_sha?, evidence_sha?, evidence_status?, input_gaps?}` for verdict · offcard, `null` for sweep |
| `unit.lines[]` · `context[]` · `evidence[]` | `{ref, text, owner_unit?}` |
| `unit.missing[]` | `{kind, note?}` (e.g. `{"kind": "ecad", "note": "회로 변경 정보가 없다"}`) |
| `manifest[]` | `{unit_id, kind?, title?, text?}` (sweep only) |
| `extra` | `{domains[{key, label?}], mechanisms[{code, label?}], known[{alias, judgement?, why?}], missing[{kind, note?}], search{queries[1..3]}}` — the risk taxonomy's `domain.code` goes in `key`; `missing` (expert-level gaps) is for `sweep` only, `search` (long-document excerpts `D01…`) for `offcard` only |
| `expect` | `{prompt_rev?, limits_rev?, limits_rev_kind?}` — only the given ones are compared: `limits_rev_kind` (M3 app) against `limits_rev_by_kind[kind]` of the requested kind, `limits_rev` (M2 app) against the global rev. `plan` takes `{prompt_rev?, limits_rev?}` only. |
| identity | `groups` · `user_email` · `user_pat` · `entitlements` (overwritten by the portal relay) |

Everything that comes from cards or the risk app is rendered either inside the prompt's `«…»` data frame
(titles, section titles and bodies, review status, standard refs, unit text, notes, missing notes, known whys) or,
for short labels that stand outside it (card type/confidence/causal status, section ids, line refs, missing kinds,
manifest kinds, known alias/judgement, mechanism and domain codes and labels), flattened to one line with `«»`,
`[]` and `{}` removed — a planted `[지시]` block can never stand outside the frame.

Rows per kind (JSON Lines): verdict `v` (+ `mech`/`mech_free` — required on WARNING·FAIL rows when a mechanism
list was sent, `checks.mech` = `ok`·`free`·`missing`·`no_list` — a flag only: it is never a repair reason and never
decides which of two rows for the same card survives), `noinput` `q1{impact, title, mech, mech_free, path, l,
k, cq, sev, why}` · `q2{item, needs, k, l, why}` · `more` (`quality.maybe_more` when `q1` reaches `items_max` or
`more=yes`; a `q1` with `impact=no` or a `q2` with an empty `item` needs a reason — `checks.why="short"` is re-asked;
`quality.ok`/`flagged` count `q1` and `q2` rows; `q1` rows fold only when identical; a repair replaces an earlier `q1`
with the same title and card only when that row had something to fix — a wrong quote, an `impact` the engine coerced,
or a short reason (same impact) — preferring the same place (`path` · `l`), then the same impact; and a repaired `q2` replaces the earlier empty-item `q2` whose reason was
short; above `items_max` the hits the model wrote (`yes` · `unknown`) are kept first, then engine-coerced ones, and `quality.dropped_over_cap` counts each dropped
row once), `summary` `head` · `risk` · `conflict` ·
`gain` · `watch` · `ask` · `para` with `r` (row aliases) and `refs` (the row refs) — `head`/`para`/`risk`/`conflict`
need text (`checks.text="empty"` counts as a missing line), a `risk` cites at most 3 rows (`checks.refs="too_many"`),
and a `must_cover` row counts as covered only by a `risk`/`conflict` with text and `checks.refs` `ok` or `unknown_alias`
(the valid aliases left count), one line covering at most 3 `must_cover` rows (the prompt and the repair hint say
so — `cr-summary-2`; a `risk` line over 3 covers none, and the hint says that); what is not
covered is re-asked, what is still missing after the repairs is in `result.missing` (`head`/`para` and R aliases —
resolve them with `meta.aliases.rows`). Several `head` lines keep the first with text (`checks.extra_heads`). When two
rows for the same card/unit/impact disagree, a hit (WARNING·FAIL, `rel` yes·maybe, `impact` yes·unknown) is never
displaced by a non-hit — unless the engine coerced that verdict from an out-of-vocabulary value (`rel` → `maybe`,
`impact` → `unknown`, `judgement` → `undetermined`), which an explicit answer replaces. Before coercing, a value is
matched case- and space-insensitively and through the alias table below (an aliased word is the model's explicit meaning,
not a coercion; the raw word stays in `checks.alias` as `"<field>:<word>"`). A coerced row (a `v` row whose `judgement` or
`applies` was coerced, a `u` row's `rel`, a `q1` row's `impact`) never disappears unflagged: replaced by an explicit
answer it leaves a `flipped_from`, and when it clashes with a row of another verdict it is a conflict like any other
(`checks.dup_conflict`). The word the model wrote is kept as `raw` in `flipped_from` or `contested_by` — each is a single
object and the first `raw` is never overwritten, so a later word is not always kept (the guarantee is the flag, not
every word). A repair row that ties an earlier row hands its own `dup_conflict`/`contested_by` to the row that stays.
The survivor carries
`checks.dup_conflict=true` and the losing row as `contested_by{verdict, cq, quote, why, attempt}`; once a contesting answer's quote is verified, the survivor's
own failed quote is not re-asked (its `checks.quote` stays) — for `q1` only when the contesting row is in the same place
(`contested_by` then also carries its `path` and `l`). Between rows of the same standing, repair reasons
(out-of-vocabulary values, failed quotes, short reasons, empty text) weigh before flag-only checks (unsourced numbers,
refs). A repair that replaces a row with a different verdict carries `flipped_from{verdict, attempt}` (plus `raw`, the
value the model wrote, when the replaced verdict was coerced; a repair that re-sends an existing explicit `q1`
replaces a coerced `q1` only at the same place — card, `path`, `l` — and never when either row already has
`flipped_from`; known limit: two coerced `q1` rows at the same place answered by one explicit line leave the second one
coerced — it stays `unknown`, a hit, until the retries run out), and a replacement keeps the `dup_conflict`, `contested_by` and `flipped_from` of the row it replaces. `quality.dup_conflict` and `quality.flipped` count those rows. `meta.basis` is `cards` · `background` · `role_only` · `search_only` ·
`noinput` · `rows`; offcard with search carries `meta.search{state: ok·empty_scope·no_hits·failed, queries, hits_n,
scope_n, used[{alias, record_id, section_id, title, chars, orig_chars, clipped}], note, req_cut}` (`failed` = could
not ask — the only one the app re-issues; an error envelope — no `hits` list, `ok:false`, `status:"error"`, `error` or
`errors` — is `failed`, while `refused:true` is not an error). Search runs with the user's PAT only. A clipped excerpt
carries its length mark on the line after the closing `»`, outside the quoted text, so a quote cannot borrow the mark. Every
result carries `meta.clipped{<input>: {orig_chars, kept_chars, …}}` for the inputs cut to their share (`role`,
`digest`, `missing`, `known` with `orig_items`/`kept_items`, `mechanisms`/`domains` with `labels_dropped`, summary
`blocks`; `{}` when nothing was cut). Summary number checks use the text the model actually saw (not the clip mark, nor a number the clip cut in half).

Enum aliases (`card_review.ENUM_ALIASES`, matched after removing case and all spaces; anything else is coerced):

| field | means | words |
|---|---|---|
| `rel` (sweep `u`) | `no` | none · irrelevant · not relevant · n/a · 없음 · 무관 · 해당 없음 |
| `rel` | `yes` | relevant · likely · 해당 |
| `impact` (noinput `q1`) | `no` | none · irrelevant · not relevant · n/a · 없음 · 무관 · 해당 없음 |
| `impact` | `yes` | likely · relevant · 해당 · 있음 |
| `judgement` (verdict `v`) | `OK` | pass · passed · 통과 · 문제없음 |
| `judgement` | `WARNING` | warn · 경고 |
| `judgement` | `FAIL` | failed · 실패 |
| `judgement` | `na` | n/a · 해당 없음 |

Other refusals before the stream opens: 422 `bad_request` · `unsupported_kind` ·
`unsupported_unit_kind` · `empty_unit` · `deck_too_large` · `over_budget{need, have, part}` · `ctx_too_small`,
409 `rev_mismatch{prompt_rev, limits_rev, limits_rev_kind, expect}` (the request's `expect` differs), 403 `denied` (no
`feat:deliberation`), and 503 `ctx_unknown{retry_after_s, infra: true, retryable: true}` from `run` and `plan`
while the window lookup is failing (`ctx_retrying`): budgets on an assumed window are neither computed nor compared
(that used to surface as a contract-class 409), so the caller retries after `retry_after_s` without counting
anything. A settled `fallback` (the server answered without a window, `ctx_retrying` false) is budgeted normally.
Engine error codes in the stream: `review_busy`, `llm_unreachable`, `llm_timeout`,
`llm_error`, `llm_misconfigured`, `llm_rejected`, `context_overflow`, `truncated_empty`, `no_rows` — and
`internal_error` for a defect in this module (outside the contract table, so the risk app counts it against the
cell instead of retrying forever).

There is **no queue**: when the gate is full the stream answers `error{review_busy, retry_after_s}` → `done`
at once and the caller retries later without counting it. Card-review calls are **not** counted in
`delib_active` / `delib_queued` and do not hold a restart back (a cut call is re-issued by the risk app);
`/health` reports them separately as `review_active`, `draining`, `drain{on, scope, until, until_idle, hold, by,
reason, set_at}`, `capabilities: ["card_review", "drain"]`,
`card_review{kinds, limit, limit_reason, delib_human, active, timeout_s, tries, attempts_max, search_timeout_s,
request_worst_s, prompt_rev, totals, last_error}` and `load.chat{active, window, ttft_ms{idle, review}, ratio_p50, slow,
slow_since}` (first chunk latency of chat turns while card review is idle vs running; `slow` when both rings have
10 turns and review p50 > 2 × idle p50 — logged once, never acted on: lower `CARD_REVIEW_CONCURRENCY`). The gate
halves only for deliberations a person started (`delib_opts.started_by != "app"`); the risk app's panels count in
`delib_active` (restart hold) but not in `delib_human`. Closing the stream cancels the running LLM call (and a
running search) and frees the slot. `scripts/llm_ttft_probe.py` samples the LLM's first-chunk latency every
minute with the same `.env` (`--dry-run` touches nothing).

It uses the deliberation LLM (`DELIB_*`) as is (with `CARD_REVIEW_MAX_TOKENS` bound per call when set). Worst case
of one request = (1 + `CARD_REVIEW_PARSE_RETRIES`) × ((1 + `DELIB_LLM_MAX_RETRIES`) × `DELIB_TIMEOUT_S` + 8) +
`CARD_REVIEW_SEARCH_TIMEOUT_S` = 10884 s by default (`request_worst_s`); the risk app's per-call wall clock must stay
above it. These knobs are deliberately not in the Time limits table yet (the portal's env kit test reads that table;
merging the chains is M3 `WP5a P3`).

| var | default | meaning |
|---|---|---|
| `CARD_REVIEW_K` | `8` | Most cards in one verdict call (also capped by the output budget, `verdict.k_out`). |
| `CARD_REVIEW_SHARE_VERDICT` · `_SWEEP` · `_OFFCARD` · `_NOINPUT` · `_SUMMARY` | `0.25` · `0.50` · `0.30` · `0.30` · `0.50` | Share of the window each kind aims for. Going over is flagged (`soft_over`), not refused; the hard refusal is the window itself (`p_hard`). |
| `CARD_REVIEW_MAX_TOKENS` | `0` | Output cap for card-review calls only (`llm.bind(max_tokens)`); `0` follows `DELIB_MAX_TOKENS`. Opens `k_out`, `cover_max`, `items_max`; part of `limits_rev`. |
| `CARD_REVIEW_CONCURRENCY` | `8` | Card-review calls running at once in this process. |
| `CARD_REVIEW_CONCURRENCY_WITH_DELIB` | half of the above (`4`) | The same while a deliberation a person started is running (clamped to the value above). |
| `CARD_REVIEW_SEARCH_TIMEOUT_S` | `60` | Deadline of one long-document search query (the up to three queries run at once). |
| `DRAIN_STATE_PATH` | `<ARTIFACT_DIR>/review-drain.json` | The drain flag file. |
| `CARD_REVIEW_RETRY_AFTER_S` | `30` | `retry_after_s` in a `review_busy` answer. |
| `CARD_REVIEW_PARSE_RETRIES` | `2` | Repair calls for missing rows, unreadable lines, out-of-vocabulary values and failed quotes. A failure during a repair ends with `result` and `quality.repair_error` (rows already received are kept). |

Contract examples the risk app and the portal test against live in `tests/fixtures/card_review/contract/`
(`index.json` maps each scene to its request, script, window, frames and final frame). They are produced by
the real routes with the scripted fake LLM (`tests/fakes/llm.py`), times masked, and rewritten only with
`CARD_REVIEW_CONTRACT_UPDATE=1 .venv/bin/python -m pytest tests/test_card_review_contract.py -q`.

For a wiring rehearsal with a 1,048,576-token window (the dev LLM has 16K), `tests/fakes/llm_server.py` is an
OpenAI-compatible fake (`/v1/models` reports `--ctx`, `/v1/chat/completions` replays the same scripts). Start it
and a throwaway agent server on free ports — never 9009, and never with the real `DELIB_JOB_DIR` (startup marks
that ledger's running jobs as interrupted). `tests/test_card_review_e2e.py` does exactly this and its header has
the command lines. It is test-only: no production knob points at it.

### External responder (Claude path — off by default)

`external_llm.py` — the risk review's judgement calls can be answered by an **external responder** instead of this
server's LLM: the job owner's Claude Code workflow (`HWAXPortal/docs/risk-claude-engine/`, decisions X-D1..X-D3). The
engine's prompts, parsers, repairs and contracts stay as they are — only *who writes the answer* changes. A call that
selects it is queued as a **task**; the owner's workflow claims it through three MCP tools, reads the prompt in pages,
and submits the answer text, which the engine then parses, checks and repairs exactly like a GLM answer. Off by
default; it is never exercised with a real Claude here (tests drive a fake worker through the real MCP tool functions —
`tests/fakes/worker.py`). **Consent flag:** every request that would send content to the responder must carry
`consent_external: true` — card review `run` with `llm: "external"`, deliberation `delib_opts` (MCP `advanced`) with
`llm: "external"`; otherwise it is refused before any task exists (`external_consent_required`). `limits` and `plan` send
no content and need no flag. The flag is all the engine checks — asking a person for consent is the caller's job (the
risk app, X-2).

| var | default | meaning |
|---|---|---|
| `EXTERNAL_LLM_ENABLED` | `0` | `1` (also `true`·`yes`·`on`) opens the path: the task queue, the three MCP tools and `llm: "external"` on card review and deliberation. Anything else — including an unreadable value, warned once — keeps it closed. |
| `EXTERNAL_LLM_CTX_TOKENS` | `200000` | The external model's window (integer ≥ 1024). Card review `limits`/`plan` budget with it, and an external deliberation derives every window-based budget from it (evidence, transcript, role and summary shares). Set it to the smallest window the owners' Claude may have. |
| `EXTERNAL_LLM_MAX_TOKENS` | `32000` | The external model's output cap (integer ≥ 1) — the `max_tokens` of every external call (card review binds it per call; `CARD_REVIEW_MAX_TOKENS` is a GLM-box knob and does not apply). An answer longer than the call's `max_tokens` (by the engine's own token estimate — `_est_tokens_all`) is cut there and comes back with `finish_reason=length`, as a capped model's would; truncation errors and warnings on this path (`truncated_empty`, `chair_output_cut`) name this knob. |
| `EXTERNAL_LLM_WAIT_S` | `300` | How long a task may wait **while the owner's workflow shows no sign of life** (no claim, read or submit, and no task of theirs claimed). Past it the call fails with `external_worker_absent`, and for the next `EXTERNAL_LLM_WAIT_S` every waiting or new task of that owner fails the same way at once — until the workflow calls any of the three tools again or that time has passed (then a new task queues and waits again). While the owner has a task claimed, waiting tasks do not age — a busy worker is not an absent one. |
| `EXTERNAL_LLM_ANSWER_S` | `1200` | How long a claimed task may take to its final submit. Past it the task goes back to the queue **once** (it is claimed again as `claim: 2` with a new `lease`; reads and submits under the first claim's lease get `not_claimed` and never touch the new claim's answer), and the second miss fails the call with `external_answer_timeout`. |
| `EXTERNAL_LLM_MAX_INFLIGHT` | `8` | External card-review calls one owner may have in flight (integer ≥ 1). External calls take no slot of the GLM review gate; this is their limit instead (see Card review). |

Values are read once at startup and the path **fails closed**: with the switch on, a value that cannot be read (an
integer knob given a fraction or a word), is not finite (`nan`, `inf`), is too large to compute with (an integer far
past the float range) or is below its floor, or a broken time chain (below — including one that cannot be computed, e.g.
such a `DELIB_LLM_MAX_RETRIES`), keeps the path closed — nothing falls back to a default and nothing raises (startup and
the deliberation MCP tools come up as on a disabled box). Startup prints one `⛔` line naming the setting; the
box then answers as a disabled one (no capability, no MCP tools, 409 `external_llm_disabled` whose message carries that
line and whose `knob` names the setting). The two time knobs are also rows of the Time limits table, and the portal's
env kit (`infra/env-kits/agent-server.env`) lists all six.

Time limits (inner first): the worst bounded case of one external call is wait + answer + (requeued) wait + answer
= 2 × `EXTERNAL_LLM_WAIT_S` + 2 × `EXTERNAL_LLM_ANSWER_S` = 3000 s by default (`/health.external_llm.call_worst_s`),
below one logical deliberation LLM call ((1 + `DELIB_LLM_MAX_RETRIES`) × `DELIB_TIMEOUT_S` + 8 = 3608 s) that the outer
limits are sized on — so card review's `request_worst_s` and the risk app's wall clocks stay valid. If the external worst
case is not below it the path stays closed (the deliberation limits are read the way startup builds the deliberation
LLM; `DELIB_TIMEOUT_S` ≤ 0 has no outer limit to compare). The startup line prints the chain. The exception is a busy
worker: while the owner's workflow has a task claimed, a waiting task's wait is bounded only by the workflow's
throughput (the queue is FIFO per owner, oldest first), and the outer wall clocks are the last net — size the
workflow's concurrency to the engine's (`EXTERNAL_LLM_MAX_INFLIGHT`, seats).

Rules: tasks are **owner-only** — the owner is the call's identity and the workflow's identity is the gateway's
`x-hwax-user` header (its PAT), so the workflow must run with the job owner's PAT. Raw identities — card review
`user_email` (the portal relay overwrites it with the verified principal) and the portal `/chat` deliberation's
caller — are compared trimmed and lower-cased only. The gateway header identity (the three task tools, and the owner of a
deliberation started through MCP `deliberate_start`/`deliberate_continue`) is percent-decoded once first, because the
gateway sends it as `quote(user, safe="@.")`; nothing else is decoded (`ev%41l@…` stays `ev%41l@…`, not `evAl@…`).
An MCP job's record keeps the raw header as its `user`, as before. Another owner's task id gets exactly the answer of a
missing one. Every claim carries a **lease**: `review_task_read`/`review_task_submit` must send the lease of the
claim they belong to. A caller that goes away (card review stream closed, deliberation job cancelled) removes its task;
the workflow then gets `task_not_found`. The queue lives in memory — a restart loses it (the running streams break too,
so the app re-issues as infra). Owner entries with no task that have been idle for a day are dropped. Logs carry task
ids, kinds and sizes only — never prompt or answer text. All lengths and positions (`chars`, `start`, `offset`,
`next_offset`, `received_chars`, `cut_chars`, `max_chars`) count **Unicode code points** — JavaScript's `String.length`
counts UTF-16 units and differs on characters outside the BMP (𝜎, 𝜀, some CJK, emoji).

The agent server's own chat and deliberation agents never bind the three task tools: they are dropped where gateway
tools are loaded (`app._get_tools_retry` — chat, deliberation and catalogue paths all pass there), also under the
gateway's `<app>_<tool>` alias, and a call through the always-bound `invoke_tool` is refused before it reaches the
gateway — so a prompt-injected GLM turn cannot claim or answer the user's pending task. Nor can they create external
work: a `deliberate_start`/`deliberate_continue` call of theirs (bound directly or named through `invoke_tool`, aliases
included) whose `advanced.llm` reads as `external` (the engine's own reading) or that carries any `consent_external` key
(top level or in `advanced`, whatever its value; JSON-string arguments are read the way FastMCP pre-parses them) is
refused with a tool error and never sent — the gateway relays such a call under the user's identity, so a forged flag
would start an external deliberation and record a consent nobody gave. The same refusal covers the risk app's job start
(X-D7 ④): a `risk_start_job` call of theirs (bound directly or through `invoke_tool`, aliases included) whose `llm`
reads as `claude` or `external` (trimmed, case-insensitive) or that carries any `consent_external` key, and the gateway
REST bridge: a `rest_call` whose `body` carries any `consent_external` key (any site or path), or whose `path` is one of
the risk app's job routes (`…/targets/<key>/jobs`, `…/jobs/<id>/<action>`) with a `body.llm` of `claude`/`external`.
Consent comes only from the person's own client. Calls without those fields are unchanged.

**Card review.** `GET /card-review/limits?llm=external` and `llm: "external"` in the `plan`/`run` bodies select it
(absent or `glm` = this server's LLM, unchanged; any other value is 422 `bad_request`). The external limits are
computed from `EXTERNAL_LLM_CTX_TOKENS`/`EXTERNAL_LLM_MAX_TOKENS` with `ctx_source`, `max_tokens_source` and `model`
= `external` and an `llm: "external"` field, and every `limits_rev`/`limits_rev_by_kind` hashes the path name too, so it
differs from GLM's even at equal numbers — switching a job's engine reruns its cells. `plan` answers carry
`llm: "external"`, `run` results `meta.llm: "external"` (`meta.model` `external`, `meta.usage` null — unknown, not 0).
External calls take **no slot of the GLM review gate** (a human-paced worker must not starve other users' GLM card
reviews); instead an owner may have `EXTERNAL_LLM_MAX_INFLIGHT` external calls in flight and the next gets
`review_busy{reason: "external_per_owner", limit, active, retry_after_s, knob: "EXTERNAL_LLM_MAX_INFLIGHT"}` before a
task exists. They are still refused while draining (scope `all` → `review_busy{reason: "draining"}`, as GLM calls), and
in-flight external calls are counted in `/health.review_active` (and `/drain`'s), which update-all's drain waits on —
a restart loses the in-memory queue. `/health.card_review` (`active`, `totals`) is the GLM gate only. For
`llm=external`, `limits.gate` describes this lane: `{limit: EXTERNAL_LLM_MAX_INFLIGHT (0 while draining), limit_reason:
"external_per_owner" | "draining", active: external card-review calls in flight, all owners}`. Refusals before the
stream, in this order after 403 `denied` and the shape checks: 409 `external_llm_disabled{knob}` (the server did not open
the path — the app holds the job, nothing is counted), then for `run` 422 `external_consent_required` (no
`consent_external: true` — a string or `1` is not `true`) and 422 `external_owner_missing` (no `user_email` — nobody's
workflow could claim the task). In the stream, a failed call is `error{code: external_worker_absent |
external_answer_timeout, infra: true, retryable: true, knob, attempt}`; during a repair it ends with `result` and
`quality.repair_error` like any other failure (`card_review.EXTERNAL_ERRORS` — separate from `ERRORS`, whose examples
the risk app copies byte for byte).

**Deliberation.** `delib_opts.llm: "external"` with `consent_external: true` (portal `/chat` deliberation, `/시뮬심의`,
`/시험계획`, and MCP `deliberate_start`'s `advanced`) runs every judgement call of that deliberation — seats, chair,
summaries, tool-argument planning — as tasks of the caller. **Seat free lookups run as a text round trip**
(`_TextReactAgent`, HWAXPortal `docs/claude-delib-parity`): tools cannot be bound to the responder
(`ExternalChatModel.bind_tools` raises), so the seat's lookup task carries the seat's own tool list (name, description, args
JSON schema — the same per-seat pick a GLM seat is bound with) and a rule block; the responder writes one
`CALL {"tool": "<name>", "args": {…}}` per line (a line wrapped in single backticks is accepted), **the engine** runs those
tools and sends their results back in the next task. At most `tool_budget` calls in total and `tool_budget + 1` tasks per
seat and round; a tool not on the list, a line that is not a JSON object, non-object `args` or a line past the budget is not
run and the next task says why; `CALL` lines in the last task are not run. The tools are the same objects a GLM seat gets
(read-only allow list, per-deliberation cache, result cap, phantom-id gate), and the calls flow into the same places —
status lines with the `call` pairing key, evidence cards, the shared lookup pool, the number-source corpus, the risk app's
`used_tool`. `free_tools=0` (or no lookup tool available — `warning{code: free_tools_unavailable}`) is **evidence_only**:
seats speak from `[근거]` and knowledge cards only. A notice card names the path (`delib` evidence `source: "외부 응답자 실행 —
좌석 도구 글 왕복"` or `"외부 응답자 실행 — evidence_only"`, `notice: true`). Engine-run steps (pinned tools, knowledge
cards, VOC recall, evidence prepass) are unchanged; their LLM parts go to the responder as text tasks. The whole deliberation budgets with `EXTERNAL_LLM_CTX_TOKENS` (a context
variable set at its entry — other deliberations, card review and chat keep this server's window);
`/health.external_llm.evid_budget` is the evidence share under that window, for the risk app's brief. Marks: the
decision text starts with `■ 외부 응답자 실행 — …` (stamped by code, like the sealed mark — it names the lookup path), the
`result` frame gains `llm: "external", tool_mode: "tools" | "evidence_only"` (the path that actually ran: `tools` when the
seats had a lookup agent — the risk ledger's word), and the MCP job's summary and transcript carry the same two fields (the
job records the requested path at start and takes the engine's on `result`; a job record without the field predates the
text round trip and reads `evidence_only`). The job's `applied_opts` show `llm`, `consent_external` and the caller's own
`free_tools` if sent (read as on the GLM path — nothing is forced); a continuation runs on this server's LLM unless
`advanced.llm` is sent again (with the flag). Limit failures go through
the existing paths with `cause`: `warning{code: seat_lost, cause}`, skip warnings (`summary_skipped`, …) and
`error{code: chair_failed, cause}`; a cut chair decision's `warning{code: chair_output_cut}` names
`EXTERNAL_LLM_MAX_TOKENS`; with an absent worker the first round waits once and the rest fail at once. Refusals:
`error{code: bad_request | external_llm_disabled | external_consent_required | external_owner_missing}` → `done` before
anything runs (in that order; MCP: `ValueError` `"<code>: …"`, no job is created). `bad_request` is an `llm` value other
than absent, `glm` or `external` (trimmed, case-insensitive) — refused whether the switch is on or off, as card review
does; it never runs on this server's LLM instead. `delib_opts.timeout_s` does not apply to the external responder.
**Target key** (X-D8 ⑦): an external deliberation may carry `delib_opts.target_key` (MCP `advanced.target_key`) — the risk
app's target key, `diff:<id>` or `snap:<id>` (`<id>` letters, digits, `_`, `-`; at most 64). It is put on every task of
that deliberation (`review_task_next`'s `target_key` and the task record) so the workflow can tell which job a task
belongs to; the risk app's issue-panel questions start with `[쟁점 …]`, so the question head
(`[리스크심사 <code> <target_key>]`) cannot supply it. When absent or empty the head is read as before; when both are
present the field wins. Another shape is refused before anything runs with `bad_request` (switch on or off). It is used
for nothing else (not the prior-report filter), and a GLM deliberation does not read it at all — sent or not, valid or
not, the GLM path is unchanged.
**Job id**: every task of an external MCP job (`deliberate_start`/`deliberate_continue`) also carries `job_id` — that job's
id (`review_task_next`'s `job_id` and the task record) — so a general deliberation, which has no risk target key, can be
answered by a workflow told to take that job (HWAXPortal `hwax-risk-claude.js` `jobId`). A portal `/chat` deliberation
(the risk app's panels) has none.
External MCP jobs (`deliberate_start`/`deliberate_continue`) take **no slot of `DELIB_JOB_MAX_RUNNING`** (nor of
`DELIB_JOB_MAX_RUNNING_PER_USER` — both count GLM jobs only): a human-paced worker must not hold the GLM deliberation
slots for hours. Instead one external deliberation runs per owner (the task owner); the owner's next ones wait in the
same queue (`DELIB_JOB_QUEUE_MAX`, `queue.why` says so) and start when it ends, even while the GLM slots are full. They
still count in `/health.delib_active` (a restart cuts them).

**MCP tools** (registered only when the path is open; a call without the gateway identity header is a tool error):

| tool | args | returns |
|---|---|---|
| `review_task_next` | `wait_s` (s, long-poll, capped at 25) | the caller's oldest waiting task, now claimed: `{task_id, lease, kind (sweep·verdict·offcard·noinput·summary·deliberation), max_tokens, max_chars, chars, parts[{role, start, chars}], answer_deadline (unix s), answer_s, claim (1·2), created_at, run_id?, target_key?, label?}` — or `{empty: true, claimed, waited_s}`. `max_chars` is `max_tokens` in the engine's own character estimate (1.05 per token, the Korean worst case): an answer of at most that many code points is never cut. |
| `review_task_read` | `task_id`, `lease`, `offset` | `{task_id, offset, next_offset, chars, text}` — one page; each result is ≤ 20,000 characters as FastMCP sends it (or `DELIB_MCP_PAGE_CHARS` if lower). Concatenate pages until `next_offset` is null and split by `parts`. |
| `review_task_submit` | `task_id`, `lease`, `text`, `offset?`, `final` | chunked: no `offset` appends, `0` restarts, otherwise it must equal the received length → `{ok: true, done: false, received_chars}`; `final: true` hands the answer to the engine → `{ok: true, done: true, chars, finish_reason (stop·length), cut_chars?}` |

Expected failures are results, not tool errors: `{ok: false, code}` with `task_not_found` (missing, finished,
cancelled or another owner's), `not_claimed` (not claimed under this `lease` — requeued after `EXTERNAL_LLM_ANSWER_S`,
claimed again, or a missing/wrong lease; the buffer is not touched), `offset_mismatch{received_chars}`, `bad_offset`,
`answer_too_large` (over 2,000,000 characters). The tool descriptions tell the workflow what the answer must look like
(exactly the format the prompt asks for — JSON Lines with no prose or fences for the five card-review kinds; for
deliberation the prompt's own JSON or prose-then-JSON, and the chair's Markdown decision with its fenced ```` ```json ````
`risk_spec` block for a risk review), the `max_tokens`/`max_chars` cap, the code-point units, and that only requests
carrying `consent_external: true` become tasks (the flag is all the server checks).

**Workflow (X-3).** Answer only tasks whose `run_id`/`target_key` belong to the job the workflow is serving — not every
task `review_task_next` hands out. The queue is FIFO per owner, so any other external call under the owner's identity
(another run of theirs, or a request that carried the flag without them) lands in the same line; this is defence in
depth on top of the consent flag and the agent refusal above. A claimed task that is never answered goes back to the
queue after `EXTERNAL_LLM_ANSWER_S` once and then fails its call with `external_answer_timeout`.

**/health.** Enabled boxes add `"external_llm"` to `capabilities` and a block `external_llm{ctx_tokens, max_tokens,
wait_s, answer_s, call_worst_s, max_inflight, inflight, queued, claimed, evid_budget}` — counts and settings only
(`inflight` is external card-review calls in flight, also added to `review_active`). Disabled boxes — including ones
closed by a configuration error — answer exactly as before.

Contract examples for this path live in `tests/fixtures/external_llm/contract/` (`index.json` maps the run scenes; the
other files are the limits, plan, refusals, `/health`, the MCP tool list, every MCP tool result shape — including a
stale-lease submit — and the deliberation frames). They are produced by the real routes and tool functions with the fake
worker, ids, leases and clocks fixed, and rewritten only with
`EXTERNAL_LLM_CONTRACT_UPDATE=1 .venv/bin/python -m pytest tests/test_external_llm_contract.py -q`. The regression tests
for the first adversarial review (stale lease, owner decoding, gate, consent, tool deny list, evidence-budget cache,
absent lapse, units and `max_chars`, cut knobs, continuation `free_tools`, fail-closed settings, owner pruning, and
GLM byte-identity with the switch on/off and `llm: "glm"`) are `tests/test_external_llm_review_fixes.py`; those for the
second (the agent's forged consent, values too large to compute with, the shell's exported switch — the suite's
`conftest.py` drops every `EXTERNAL_LLM_*` but `EXTERNAL_LLM_CONTRACT_UPDATE` — unknown `llm` values, and the external
job slots) are `tests/test_external_llm_review2_fixes.py`.

### Offload to the server's Qwen · GLM (token saving v2 — every switch off by default)

`offload.py` — the agent-server share of portal `docs/token-saving/offload-v2.md` (contract §3-1 delegation, §3-3 draft ·
transform, the §3-2 ask endpoint; decision TS-6). A personal Claude hands reading/searching/writing work to this server so
tool results stop piling up in its own context. Four switches, each read once at startup (`offload.ON`); only the exact
value `1` turns one on. **Off means absent:** the MCP tools are not registered and the HTTP route is not mounted, so
`tools/list`, the server instructions, the routes and every other response are byte-identical to a box without this code
(checked against `origin/main` when it was added; `tests/test_offload.py` asserts nothing is added while off).

| var | default | opens |
|---|---|---|
| `DELEGATE_ENABLED` | off | `delegate_start` · `delegate_status` · `delegate_result` · `delegate_cancel` (A) |
| `DRAFT_ENABLED` | off | `draft_section` (C) |
| `TRANSFORM_ENABLED` | off | `llm_transform` (D) |
| `RESULT_ASK_ENABLED` | off | `POST /llm/ask_over_text` (the gateway's `result_ask` calls it) — off is a plain 404 (route not mounted) |
| `DELEGATE_MAX_RUNNING` | `2` | delegation jobs running at once on the box (below 1 reads as 2); one per person is fixed. Queued beyond that. |

`/health.offload` is `{delegate, draft, transform, result_ask}` — the four switches (the portal's setup kit shows a
disabled option as "off on this box").

**Identity and fence.** Every call needs the gateway identity header (`x-hwax-user`); a call without one is refused (a
service-account view is not "that person's view"). Tools are loaded on the same path as an MCP deliberation job — gateway
shared secret plus the person's identity headers (`deliberation._tools_by_name`, no PAT) — and then fenced exactly like a
routine step: only names the gateway confirmed as reads (`/tools-map` `routine_read` — annotations, read list, box
overlay; unknown means closed), minus this server's own backend (`hwax-deliberation` — deliberation and delegation
themselves) and gateway-local tools (`invoke_tool` …). A gateway that does not send `routine_read` gives an empty fence.
Writes, job submissions, deletions and deliberations are never bound. This server's own agent (web chat, deliberation
seats including risk review, routines, thinking) neither binds nor `invoke_tool`s the six tools (`app._OFFLOAD_TOOLS` —
exact names and the `hwaxdeliberation_` collision prefix only), so no risk-review path can open a delegation (D-18).

**Numbers.** Every answer's numbers are checked by code against the source text (`evidence.unsourced_numbers` — the chat
and decision check: decimals or ≥ 100, substring) → `numbers{checked, mismatched[≤30], mismatched_total?}`. Mismatches are
reported, never rewritten.

| tool | args | returns |
|---|---|---|
| `delegate_start` | `task` (≤ 8,000 chars), `apps?` (backend keys, ≤ 10), `max_steps` (12, 1–30), `max_minutes` (10, 1–30) | `{job_id, status (running · queued), max_steps, max_minutes, queue?, clamped?, note}` — a job on the deliberation ledger, kind `delegate` |
| `delegate_status` | `job_id`, `wait_s` (as `deliberate_status`, ≤ `DELIB_STATUS_WAIT_MAX_S`) | `{job_id, status, stage (tools · gather · answer), step, task_head, elapsed_s, steps_recent, steps_total, idle_s?, last_step?, queue?, warnings?, error?, wait?}` |
| `delegate_result` | `job_id`, `view` (`full` default · `summary`) | done: `{answer (≤ 10,000 chars, cites [eN]), evidence[{id, tool, args (≤ 300 chars), chars, ok}] (summary: evidence_n · evidence_tools), numbers, model, steps, tokens{input, output} or null, notes?}`; otherwise status · error · note |
| `delegate_cancel` | `job_id` | `delib_jobs.cancel` — the owner's own only |
| `draft_section` | `outline` (≤ 8,000), `refs?` (≤ 10 — result-handle `ref` strings and/or `{tool, args}`), `style` (report · memo · minutes · plain), `target_chars` (3,000, 200–20,000) | `{draft (≤ 20,000), numbers, sources[{n, kind (ref · tool), ref · tool+args, chars, ok, error?}], model, notes?}` — GLM (`delib_llm`); sources not returned |
| `llm_transform` | `instruction` (≤ 4,000), `text` or `ref` (exactly one) | `{text (≤ 20,000), numbers, model, cut?}` — chat LLM |

*Delegation (A).* The executor is a routine step's small ReAct used once (`create_react_agent` streamed by values, calls
× 2 + 5 round trips, results shown to the LLM up to `routine._result_cap`, the full text kept for the number check),
on the chat LLM with GLM fallback (`routine._routine_llm(app, "chat")` — the chat window override is set inside the job
task), the phantom-id gate seeded from the task's integers. Over the call budget a tool answers "stop and summarise"
without calling; at the time box the ReAct is cancelled; either way a tool-less wrap-up turn answers from the results
received. The job uses the deliberation ledger (`delib_jobs.start_task` — kind in `delib_jobs.TASK_KINDS`, registered by
`offload.arm()` only when the switch is on): same queue (`DELIB_JOB_QUEUE_MAX`), pause (`POST /drain {scope: delib}`
holds it), cancel, start-args file and restart hand-off for **queued** jobs (re-queued in order; closed if the switch is
now off). A delegation running at a restart ends `interrupted` and is not resumed — it only read, so starting it again
changes nothing; its args file is swept at once. It does not take a deliberation (GLM) slot — `_glm_running_count`,
per-user, seat-sum and the card-review human count leave it out — but it counts in `delib_active` (a restart cuts it).
Only the owner reads it (`can_read` — not the same affiliation, not admins, not identity-less calls); deliberation tools
refuse a delegation id (so `deliberate_continue` cannot run it as a deliberation) and `deliberate_list` leaves it out.
LLM tokens are tagged `other` in the per-person usage (no new kind yet).

*Result handles (C · D).* A `ref` is read from the gateway's internal endpoint `GET <gateway connection url without
/mcp>/internal/result/{ref}` (dev `http://127.0.0.1:9110`; `GATEWAY_HTTP_BASE` only when no connection is configured) with
the gateway connection's `Authorization` once (`Bearer <GW_TOKEN>` — `seat_box.secret`) and the person header
`X-HWAX-User` (%-encoded), no `X-Forwarded-*`. The answer is `{ref, tool, chars, sha256, pages, created, expires, text,
structured}` and `text` is the whole original (`pages` counts `result_get` pages — not fetched here); 404 is missing,
expired or someone else's (one answer), 401 a secret mismatch, 400 no person header.
Both tools are synchronous: sources over the model window, or the wall clock `offload.SYNC_LIMIT_S` (540 s, under the
gateway's 600 s call limit), are refused with "split it" — never turned into a job.

*`POST /llm/ask_over_text`* `{text, question (≤ 2,000), max_answer_chars? (4,000, 200–20,000)}` → `{answer, quotes[{page,
start, end, text}], numbers, model}`. Auth as the deliberation HTTP endpoints: shared secret (`Authorization: Bearer
<GW_TOKEN>` — 401/503 otherwise), then `x-hwax-user` (400 `identity_required` without it — the gateway reads 401 · 403 ·
503 as a secret mismatch and 404 as off or an old build); `x-hwax-corr` is accepted and unused; unknown fields 422. Chat LLM.
Text that fits the window is asked once; otherwise each window-sized page is read (≤ `offload.ASK_PAGES_MAX` = 6 pages,
2 at a time — more is 413 `too_large`) and the page notes are merged in one more call. Quotes are placed by code:
an exact substring of the text (surrounding quote marks stripped, ≥ 8 chars) or dropped; `start`/`end` are code-point
offsets in the whole text (end exclusive) and `page` counts 20,000-char pages (the gateway `result_get` default). LLM
failure 502 `llm_failed`, wall clock 504 `timeout`.

### Call trace (Phoenix — off by default)

`call_trace.py` — one span per LLM call and per MCP tool call, sent to a Phoenix collector (portal
`docs/improvement-1015/call-trace.md`, decision IM-D6 ③). **No text:** prompts, answers, stream chunks, tool arguments,
tool results and exception messages are never read. The recorder takes timings, the token usage the server reports,
the model name, the HTTP status, the LLM router's `x-hwax-llm-upstream` response header, and the ids the engine
attaches with `call_trace.tag` (only short ASCII tokens without spaces or `@` are accepted — a rejected value drops that
id rather than keeping the previous one). No setting turns text on.

| var | default | meaning |
|---|---|---|
| `CALL_TRACE_URL` | _(unset)_ | Phoenix base URL, e.g. `http://127.0.0.1:8750` (`/v1/traces` is appended). Unset or empty = off: no callback on any LLM, tools unwrapped, no thread, no network. A value that is not an `http(s)://host:port` URL keeps it off with one `[call-trace] ⚠` line. Read once at startup (restart to apply). |

A span carries — LLM: `hwax.llm.server` (host:port of `VLLM_BASE_URL` — or of `CHAT_LLM_BASE_URL` for the chat LLM — or `external` for the external responder),
`hwax.llm.upstream` (the server the LLM router actually used), `llm.model_name`, `llm.token_count.*` (when the server
reports usage — streaming chat calls usually do not, and the request is not changed to ask for it),
`hwax.llm.ttft_ms` / `hwax.llm.gen_ms` (streaming calls only: wait for the first chunk — queue plus prefill — and the
rest), `hwax.llm.http_status`, `hwax.llm.attempts` (SDK retries show as more than 1), `error.type`. Tool: `tool.name`,
start/end, `error.type` and `hwax.http_status` on failure (measured below `_cap_tool`, so gate refusals that never reach
the gateway are not spans). Both: `hwax.kind` (`chat`, `delib`, `sim-delib`, `test-plan`, `thinking`,
`card-review:<kind>`), `hwax.turn_id` or `hwax.job_id` (also `session.id`, so Phoenix groups them), `hwax.round`,
`hwax.seat`, `hwax.unit`, `hwax.target`. Calls after the last round (chair, summary) keep that round number and carry no
seat. A call that is cancelled before it ends (thinking seat timeout, job cancel, card-review stream closed, chat
disconnect — LangChain then calls neither end nor error callback) is closed as `error.type=CancelledError` when its task
ends or the next call starts in the same task; its end time is that moment.

Export is OTLP/HTTP protobuf — Phoenix 20.19's `/v1/traces` accepts only `application/x-protobuf`, so the few message
types needed are encoded by hand (no new runtime dependency). One daemon thread drains a 2,000-span queue with a 2 s
send timeout: a dead or slow collector drops spans and never makes a call wait. It logs one `⚠` line when sending
fails and one `✓` line when sending resumes; a full queue logs one `⚠` line and stays quiet until the queue drains
below half or sending resumes. The exporter is tested against a fixed golden byte string as well. `tests/test_call_trace.py` checks that the off state
attaches nothing, that the LLM request bytes are the same with the recorder on, that a canary planted in every text
position never reaches the exported bytes, and — when `requirements-dev.txt` is installed — decodes the bytes with the
official `opentelemetry-proto`.

### Chat LLM (separate server — off by default)

Chat can use its own OpenAI-compatible server while thinking, deliberation prep (expert-axis pick, VOC preview,
clarify, topic derivation), deliberation and card review stay on `VLLM_*` (portal `docs/chat-llm-stcx` — on cae00 the
stcx GPU LLM `127.0.0.1:18700/v1`, Qwen3.8-Flash-Next). Changing `VLLM_BASE_URL` instead would move deliberation too —
both clients read it. Only the chat ReAct agent and the chat-turn tool planners use the chat LLM.

| var | default | meaning |
|---|---|---|
| `CHAT_LLM_BASE_URL` · `CHAT_LLM_MODEL` | _(unset)_ | both set = on. Unset = chat uses the `VLLM_*` client (nothing changes). A URL without a model stays off and says so in `/health` |
| `CHAT_LLM_API_KEY` | `EMPTY` | bearer for the chat server |
| `CHAT_LLM_ENABLE_THINKING` | `1` | thinking on (user decision 2026-10-18 — it was `0` on 10-17). `0` sends `chat_template_kwargs.enable_thinking=false` and turns the effort and output reserve off too |
| `CHAT_LLM_REASONING_EFFORT` | `xhigh` | sent as `reasoning_effort` while thinking is on; empty = not sent. `LLM_REASONING_EFFORT` is a `VLLM_*` setting and is not sent to the chat server |
| `CHAT_LLM_MAX_TOKENS` | `0` while thinking (not sent) | the stcx server caps output with `--override-generation-config` (131,072). Thinking off → `LLM_MAX_TOKENS` |
| `CHAT_LLM_OUTPUT_RESERVE` | `65536` while thinking | tokens kept free for the answer: the chat turn budgets with min(chat window, GLM window) minus this (at most half the window) — a prompt that fills the window leaves no room to think |
| `CHAT_LLM_VISION` | `auto` | does the chat server take images — `auto` probes once (a red PNG, `VISION_PROBE_TIMEOUT_S` 120 — a freshly started or busy vLLM took longer than 15 s) when an image is about to be sent; `1` / `0` skip the probe. `LLM_VISION` is the same for `VLLM_*`. Only a 400/422 that talks about images or multimodal input counts as "no"; anything else (timeout, other 400, 5xx) is "unknown" and is asked again 60 s later |
| `CHAT_LLM_DISABLE_STREAMING` | _(follows `LLM_DISABLE_STREAMING`)_ | a box that turned GLM streaming off (tool_calls lost) starts the chat server non-streaming too; set `0` once the chat server's streaming tool calls are verified |
| `CHAT_LLM_MAX_RETRIES` | `1` | SDK retries on the chat server before falling back |
| `CHAT_LLM_FALLBACK` | `1` | `0` = no fallback (the failure shows in chat) |
| `CHAT_LLM_CONTEXT_TOKENS` | `LLM_CONTEXT_TOKENS` or 128000 | window to assume while the chat server's `/v1/models` cannot be read |

**Fallback is per LLM call** (`with_fallbacks`): a connection error, timeout, 5xx, 401/403, a stream silent before its
first chunk, or a 400 that says the prompt does not fit the chat server's window (`ChatCtxOverflow`) sends that call to a
dedicated `VLLM_*` client — never the whole turn, which would run tools a second time. Other 400s are not retried
elsewhere (the same request fails there too) and 404 (wrong model name) is a configuration error that should show. A
stream that already sent tokens cannot move. If the call carries images and `VLLM_*` does not take images, the images
are replaced by one line saying how many were dropped (`_VisionGuardLLM`). The fallback client keeps its own streaming setting; the chat turn emits text per model call
(a call that ended without stream chunks has its text taken from the end event), so a streaming chat server with a
non-streaming GLM fallback loses nothing. **Context:** a chat turn budgets with the smaller of the two windows
(`_external_llm.ctx_override` for that task, reset when the turn ends), so a 262K chat server never receives a request
sized for GLM's 1M — and the fallback still fits. **`/health` `chat_llm`:** server (host:port), model, thinking,
effort, max_tokens, output_reserve, streaming, fallback `{enabled, to, count, last_at}`, the chat server's last error,
`ctx_tokens` / `ctx_source` / `model_served` once read (no key). Top level: `tool_cut` (the last chat turn's schema cut —
count and apps; null = nothing cut) and `vision` (per server `{ok, why}` — `ok` null = unknown, `why` = the probe's
answer, e.g. `HTTP 200` or the refusal text; empty map = not asked yet). The chat server's
thinking text streams as `reasoning` events and each turn ends with a `meta` event (models called, thinking, effort,
fallback). Tests: `tests/test_chat_llm.py` (real lifespan, fake servers — closed port, 5xx,
400, a streaming chat server falling back to a non-streaming GLM through a real chat turn, the window override).

#### Claude chat (per person — off by default)

User instruction 2026-11-22: on dev Claude is the chat model; on cae00 only the people an operator names get Claude and
everyone else keeps the path above (Qwen → GLM). Claude is an **extra** chat model chosen per request, not a replacement
for `CHAT_LLM_*`. It goes through the official Anthropic SDK (`langchain-anthropic` → `anthropic`), module `chat_claude.py`.

| var | default | meaning |
|---|---|---|
| `CLAUDE_CHAT_MODEL` | _(unset)_ | unset = off, nothing changes and the package is not imported. The box `.env` writes `claude-opus-5-5`. The model used when the person did not pick one |
| `CLAUDE_CHAT_MODELS` | _(unset)_ | models a person may pick in the web chat composer (comma-separated, shown in this order). Unset = only `CLAUDE_CHAT_MODEL`. The default model is put first when it is missing. A value that is not shaped `claude-…` = off |
| `CLAUDE_CHAT_API_KEY_FILE` | _(unset)_ | path of a `0600` file that holds the API key, read once at start. Missing, unreadable or empty = off, with the reason in `/health` and the log. The key value and the path are never logged or shown |
| `CLAUDE_CHAT_FOR` | `feat:chat-claude` | who gets Claude: `all`, or only people whose portal entitlements carry `feat:chat-claude` (granted one by one — not part of `"*"`). Any other value = off |
| `CLAUDE_CHAT_EFFORT` | `medium` | `output_config.effort` (`low` · `medium` · `high` · `xhigh` · `max`). Thinking cannot be turned off on Opus 5.5; effort is the only control. The effort used when the person did not pick one |
| `CLAUDE_CHAT_EFFORTS` | _(all five)_ | efforts a person may pick (comma-separated). Must contain `CLAUDE_CHAT_EFFORT`; an unknown value = off |
| `CLAUDE_CHAT_MAX_TOKENS` | `64000` | output cap (thinking + answer); the same amount is kept free in the turn's window |
| `CLAUDE_CHAT_CONTEXT_TOKENS` | `1000000` | the Claude turn's window (no `/v1/models` probe) |
| `CLAUDE_CHAT_SERVER_FALLBACK` | `1` | on a refusal Anthropic retries on another Claude model (`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`). `0` = off. Never sent to Haiku models (Haiku 5.5 has no server-side fallback and answers a `fallbacks` field with 400) |

**Who.** A chat turn uses Claude only when Claude is on, the request carries the portal's entitlements and a user
email, and `CLAUDE_CHAT_FOR` is `all` or the entitlements contain `feat:chat-claude`. Calls without entitlements (the
portal's report builder, older callers) stay on the box's default path. Only the web chat turn moves — the ReAct agent,
the in-turn tool planners and that turn's self-check. Thinking mode, deliberation, card review and the routine executor
keep `_chat_llm_of` — except the web deliberation's chair commentary (`DELIB_COMMENTARY`), which goes to Claude for the same people. The agent cache key carries the choice, so a Qwen-built agent is never reused for a Claude turn.
**Picking a model and effort.** The portal reads `GET /claude-models` (the box lists — model ids with labels, efforts,
defaults; no key or error fields) and shows a picker in the composer to people who get Claude. The chat request carries
`claude_model` · `claude_effort`; a value outside the box lists is not guessed — the turn runs on the box default and the
turn `meta` carries `claude_note`. Each (model, effort) pair is built on first use and kept (at most models × 5); the
agent cache key slot is `claude:<model>:<effort>`. The turn `meta` reports the picked model and effort (it used to carry
the chat LLM's effort even on a Claude turn). All Claude 5.x models that can be picked today have a 1M window and 128K
output, so one `CLAUDE_CHAT_CONTEXT_TOKENS` serves them all. `claude-fable-5-2` requires 30-day retention — an org with
zero data retention gets a 400 there.
**Request.** No `temperature` / `top_p` / `top_k` (400 on these models); `thinking: {type: adaptive, display: summarized}`
so the summary streams into the "thinking" pane; top-level `cache_control: {type: ephemeral}` (automatic prompt caching
— within a turn the tool loop only appends, so each call reads the previous prefix) plus a marker on the system block
(tools + system are the same every turn, so the next turn reads them too); `thinking.block_binding.
prefix_mismatch_behavior: drop_block` (beta `thinking-binding-controls-2026-08-01`) so an edit of earlier turns by the
loop fitter or the tool-image re-plan drops the stale thinking blocks instead of failing with 400; no
`X-Session-Affinity`. OpenAI-only call arguments (`extra_body`, `chat_template_kwargs`, `reasoning_effort`,
`max_completion_tokens`) are not sent to Anthropic; the self-check's "thinking off" becomes `effort: low`; a forced
`tool_choice` (`any` / `tool`) becomes `auto`. **Thinking blocks** come back unchanged: the adapter keeps the received
block pieces (index, signature) in `additional_kwargs["hwax_claude_blocks"]` and puts them back as the assistant content
of the next request, while the rest of the app sees text in `content` and the summary in `reasoning_content`. Tool calls
are released at the end of each response — a `refusal` drops them, and blocks before a server-side `fallback` boundary
are not replayed (the boundary block stays where it was). A refusal becomes a visible line at the end of the answer
(category and explanation). Images ride as base64 image blocks without a probe. **Fallback** per call to the box's
default chat path (the chat LLM chain if `CHAT_LLM_*` is on, otherwise a `VLLM_*` client with the image guard): a
connection error, timeout, 429, 401/403 or 5xx (incl. 529). 400 is not retried elsewhere. The Claude turn budgets with
`CLAUDE_CHAT_CONTEXT_TOKENS − CLAUDE_CHAT_MAX_TOKENS` (not the smaller of both windows — the fallback is for outages, and
on dev it would shrink Claude to the 128K base); a fallback request larger than the default path's window fails there
with its own 400. **`/health` `claude_chat`:** model, `for`, effort, max_tokens, ctx_tokens, cache, server_fallback,
`key_file {present, read, mode}`, last error, fallback `{enabled, to, count, last_at}`, `models`, `efforts`,
`no_server_fallback` (picked models that get no `fallbacks` field).

**Install (only on a box that turns it on)** — kept out of `requirements.txt` so `update-all` never tries to fetch it
elsewhere; the pinned versions keep `langchain-core` 1.4.7:

```bash
.venv/bin/pip install -r requirements-anthropic.txt
install -m 600 /dev/null ~/.config/hwax/anthropic.key   # then put the key in it (one line)
```

dev `.env`:

```bash
CLAUDE_CHAT_MODEL=claude-opus-5-5
CLAUDE_CHAT_API_KEY_FILE=/home/<user>/.config/hwax/anthropic.key
CLAUDE_CHAT_FOR=all
CLAUDE_CHAT_MODELS=claude-opus-5-5,claude-fable-5-2,claude-sonnet-5-5,claude-haiku-5-5
# CLAUDE_CHAT_EFFORTS=low,medium,high,xhigh,max
# CLAUDE_CHAT_EFFORT=medium   CLAUDE_CHAT_MAX_TOKENS=64000   CLAUDE_CHAT_CONTEXT_TOKENS=1000000   CLAUDE_CHAT_SERVER_FALLBACK=1
```

**Cost.** Claude Opus 5.5 is $4 per 1M input tokens and $20 per 1M output tokens (thinking counts as output); cache reads
are $0.20 per 1M (cache writes cost more than plain input). Per 1M input / output: Fable 5.2 $8 / $40, Sonnet 5.5 $2 / $10,
Haiku 5.5 $0.10 / $0.50 (prompts of 100K tokens or less). Higher effort means more thinking tokens. A chat turn re-sends the whole prompt — tools, system,
history, documents, tool results — on every tool round trip, and a 1M window lets the history budget grow with it, so a
long tool-heavy turn can cost dollars. Caching makes the repeats cheap within a turn; across turns only the stable front
(tools · system) is shared. Watch the Anthropic console usage after turning it on for many people. Tests:
`tests/test_chat_claude.py` (real SSE event shapes through `httpx.MockTransport`; no API call).

### PC agent GLM path (portal docs/local-workspace B)

Claude Code on a person's PC points `ANTHROPIC_BASE_URL` at the portal (`/agent/pc-llm`); the portal checks the person's PAT and
`feat:pc-llm`, then relays the Anthropic Messages body here with `X-HWAX-User: <email>` (missing → 403 `permission_error`).
`anthropic_compat.py` always translates Anthropic ⇄ OpenAI chat completions and calls the internal LLM with httpx: model
`hwax-qwen` → the chat LLM (`CHAT_LLM_*`, when on), anything else → GLM (`VLLM_*`, with the same timeouts,
`chat_template_kwargs` and streaming switch as `_mk_llm`); the answer echoes the requested model name. Thinking text is not
sent back (v1). A non-streaming upstream (`LLM_DISABLE_STREAMING=1`) is turned into the same SSE events from the full
answer; `event: ping` every 15 s while waiting. Errors use the Anthropic envelope: a context-length 400 →
`invalid_request_error` starting with `prompt is too long`, other 4xx → `invalid_request_error`, 5xx or no connection →
`api_error` (500). The response waits up to 10 s for the upstream status, so a fast 400 is a real HTTP 400; a failure after
the stream opened is an SSE `error` event. GLM calls stand in the shared gate (`LLM_GATE`) as role `pc`; per-person LLM tokens
are kind `pc`. `count_tokens` is a local estimate (no upstream call). `/health.pc_llm` = `{inflight, calls, errors,
rate_limited, by_model}`. No request-body size cap. Tests: `tests/test_anthropic_compat.py` (fake upstream through
`httpx.MockTransport`).

| var | default | meaning |
|---|---|---|
| `PC_LLM_MAX_INFLIGHT` | `4` | concurrent PC calls on this box. A call that cannot get a slot within 30 s gets 429 `rate_limit_error` with `retry-after` |
| `PC_LLM_PER_USER` | `2` | concurrent PC calls per person (same 30 s wait, then 429) |
| `PC_LLM_MAX_TOKENS` | `32768` | output-token cap — the request's `max_tokens` is lowered to this. Keep it well below the upstream window, or every long prompt overflows |

### Core vocabulary (portal docs/request-1029)

The chat's core-data rules (`[코어 데이터 규칙]` in the system prompt) are built from the portal's canonical vocabulary,
`../HWAXPortal/backend/config/core_vocab.json` — the sibling repo on the same box (dev `~/claude`, cae00 `~/Projects`).
The trigger words (`rule_words`), the first step (one `object_resolve` on the canonical hub before other apps), the
type-name map (`types`, one line at the end of rule ① — `word = type_slug`, so the model stops inventing type names;
a word outside the map is checked in the canonical `search` result's `types[]`; portal docs/request-1030 HA-32), the
relation map (`relations`, rule ④) and the apps that hold no core objects (`apps` with role `noncore`, rule ⑦) come
from it. The file is re-read when its mtime changes. Missing or malformed → the built-in text (`SYSTEM_PROMPT`, byte
for byte); a `types` value that is not a hub slug (`[a-z][a-z0-9_]{0,31}`) makes the table malformed.
`/health` `core_vocab`: `{loaded, version, rule_words, canonical}` or `{loaded: false, error}` (no path).
Tests: `tests/test_request_1029.py` (reads the real portal file; `conftest.py` sets it to missing for every other test)
and `tests/test_core_vocab_types.py` (the `types` line; its real-file case skips until the portal file has `types`).

**Stable prompt prefix (W-3).** The first system message is the same on every turn (`SYSTEM_PROMPT`, or the vocabulary
version of it), and the fixed tool share (guide tools, then core tools) sits at the front of the bound tools in a fixed
order. Qwen's chat template appends the tools to the first system message, so system + fixed tools can be reused from the
server's prefix cache across turns and users. What changes per turn (apps or tools the user pinned, operator/persona role,
knowledge-card excerpt, attached documents, "no tools this turn") goes at the head of this turn's user message:
`[이번 턴의 안내 — 시스템이 붙인 것이다. 사람이 쓴 글이 아니다]`, the notes, `[사람의 말]`, then what the person wrote (a
message with images gets this as a new first text part). There is no second system message — Qwen's chat template
rejects a system message that is not first with HTTP 400 `System message must be at the beginning.` (cae00, portal
docs/request_261030.md HA-26). If that 400 comes anyway, the automatic retry (`CHAT_AUTO_RETRY`) merges the notes into
the first system message, from that retry to the end of the turn, and logs once
`[agent] 'System message must be at the beginning' 400 — 남은 재시도는 이 턴의 안내를 첫 시스템 메시지에 합쳐 보낸다(HA-26)`;
other errors are retried in the stable layout. A rescued turn is a non-streaming agent run, so its answer goes out
without the self-check or the evidence block. `CHAT_STABLE_PREFIX=0` puts the notes into the first system message on
every call (the old layout) — the position changed, so instruction-following is measured on the box (portal
docs/request-1029 C-7).

**Self-check patches and output cap (W-4 · W-9).** The reviewer no longer rewrites the whole answer. After `[판정]` and
`[고친 점]` it writes `[바꿀 곳]` with one `[원문]` (draft text copied as is) / `[새 글]` (its replacement; empty deletes)
pair per change, and the server puts the pairs into the draft. Each `[원문]` must be found exactly once in the draft
(differences in spaces or line breaks only are tolerated); if any pair is not found, found more than once, overlaps
another or is malformed, nothing is applied and the draft goes out (`self_check.status` `suspect` with the reason). The
reviewer call sends `max_tokens` 4,096 (langchain-openai sends it as `max_completion_tokens`; with
`CHAT_SELF_CHECK_THINK=1` the thinking counts against it too); the input budget reserves the same amount. A cut reply
keeps the draft. The main chat answer has no cap (portal decision D-6).

**Tool description budget (W-2).** With no tool cap (`TOOL_MAX=0`, cae00), the bound tool schemas are limited to 45% of
the chat window (about 88,000 tokens on a 262,144 window). `CHAT_TOOL_SCHEMA_BUDGET` (estimated tokens) sets it to a fixed
value instead; empty or 0 keeps the 45%. The default is unchanged on purpose (portal decision D-3) — compare 30,000 and
40,000 on the box with the same 16 questions first. A smaller bundle means more `search_tools` → `invoke_tool` round trips.

**Purpose budget (portal docs/mcp-modernize M3).** The gateway's `/tools-map` carries `purposes` — its purpose table
(`tool_purposes.json` + box overlay) resolved to this box's exposed names (`purposes.py` reads it; steps missing on this box
have no name). The chat picks 1 – 3 purposes per turn with the gateway's `search_tools` purpose-layer rule (every
space-separated piece of a trigger inside the space-stripped query; score = longest matched trigger; cover ≥ 0.2) — this
message first, then the last two user messages one by one — and binds their entries and steps right after the explicit
picks (`first`). Without a tool cap the budget is absolute instead of 45% of the window: `CHAT_PURPOSE_BUDGET` >
`CHAT_TOOL_SCHEMA_BUDGET` > 40,000, never above 45% of the window. The capped path keeps `TOOL_MAX` / `TOOL_SCHEMA_BUDGET`;
only entries are protected from the core reservation. `CHAT_TOOL_PURPOSE` — `off` (old path, no purpose work) · `shadow`
(binds the old way, computes the purpose bundle in the same turn without new embedding calls or `tool_cut` changes, logs
`[agent] purpose shadow: …`, fills `/health purpose.chat`) · `on` (default since 2026-12-01 — binds the purpose bundle and
fills the same `/health purpose.chat` counts; the old-path fields `entry_missing_now` · `avg_tokens_now` are null). The
default moved to `on` by user decision on the dev measurement (missed entries 2/10 → 0, tokens −55% Qwen · −88% Claude);
this retires request-1029 D-3 (45 % of the window, full binding on a 1M window) as the default — portal
docs/mcp-modernize MM-16. Set `CHAT_TOOL_PURPOSE=shadow` to go back. Seats (`DELIB_SEAT_PURPOSE`), delegation
(`OFFLOAD_PURPOSE`) and routine steps (`ROUTINE_PURPOSE`) have shadow-only knobs (`off` · `shadow`, default `shadow`): they
never change bound tools, the seat fence (`_FREE_ALLOW`) or results, and risk review is not counted (D-18). Shadow costs
about 40 ms per chat turn at 2,400 tools.

### Seat-choice baseline (portal docs/request-1029 design-e5 — E5-0 · E5-1 · E5-2 · E5-4)

Measures who gets picked — deliberation first seats, thinking candidates and screening, the pinned expert's preferred
tools — **with the engine's own functions**, before anything about seat choice changes (gate G0; user decision 10-31).
Nothing here changes a seat, a tool or the "nobody owns this" outcome.

- **Box place** — `SEAT_EVAL_DIR`, default the job ledger's sibling `seat-eval/` (`<realpath(ARTIFACT_DIR)>/../seat-eval`,
  outside the repo). Sub-folders `sets/` (eval sets), `runs/` (window records), `questions/` (real-use questions and
  labels), `shadow/` (shadow log). Folders 0700, files 0600. `conftest.py` points it at a temp dir for every test.
- **Shared secret** for the windows below (`seat_box`): the `Authorization` value of the gateway connection in `MCP_CONFIG`
  (`Bearer <GW_TOKEN>` — the portal's `GATEWAY_SHARED_TOKEN`, the same form as the gateway's `/search-eval`). No secret →
  503, wrong → 401. Not loopback-only like `/drain` · `/limits`: they hand out question text or call AIDataHub hundreds of times.
- `POST /seat-eval {items: [{qid, q, expert?}] (1–50), layers?, run?, concurrency? (1–4), summon_k?, onto?}` — per query, the
  layers `rec` (`recommend_agents(q, top_k=40)` as returned: operators included and marked `op`, `score` · `desc_match` ·
  `matched_*` · `low_confidence`), `discover` (`deliberation._discover(tools, q, N_PERSONAS)` — default top_k, so the
  first seats can come short after operators are dropped), `summon` (`thinking._summon(tools, q, THINK_CANDIDATES)`, or
  `summon_k` — 3 for the referral hop), `screen` (`thinking._screen_one` per candidate; `asked` = the first
  `THINK_MAX_ANSWERS` that passed), `tools` (the chat's `_persona_meta` → `_seat_tool_prefer(…, CHAT_PERSONA_PREFER_N)`
  for `expert`, plus what the persona links would pick, when present). LLM layers — `judge` (thinking self-judgement on
  the asked seats), `counter` (`_counter_seats`), `axes` (`_seat_axes` on the one question) — are refused (409) while a
  deliberation runs. Layers run in the order summon → screen → rec → discover → tools → LLM layers, so the thinking
  summon is the query's first `recommend_agents` call, as in real thinking (`summon.first` says whether this window
  process sent the query before — AIDataHub/DB warm-up is not visible). Every tool is wrapped for the request: read tools
  (`recommend_agents` · `get_agent_session` · `agent_search` · `list_agents` · `list_agent_domains`) run and are counted
  in `calls`; any other tool is not run and is counted in `blocked`; `read_only` is "zero blocked". While the request
  runs, the engine's own `_tools_by_name` (e.g. `_persona_meta`) returns the same wrapped dict (`deliberation._TOOLS_OVERRIDE`
  — a context variable, so concurrent chats and deliberations keep their own tools). A tool failure (exception, failure
  text, AIDataHub's empty `fallback`) is attached to that layer as `tool_error`. One run at a time (409). Each answer
  carries a version fingerprint — agent and AIDataHub commits, a sha of the sibling AIDataHub checkout's
  `recommend_svc.py`, AIDataHub version · build · embedder slot (version and build are fixed per deploy), field-terms
  sha, pool fingerprint (keys · updated_at), core-vocab fingerprint, tool-map sha, the selection knobs. With `run`,
  every item is appended to `runs/<run>.jsonl` without the question text.
  **`onto`** (portal docs/expert-ontology O0b · gate G-EO2) picks AIDataHub's ontology signal for this request only,
  whatever `SEAT_ONTO` says: absent or `off` = the request and answer above, unchanged. `rank` is passed where the engine
  passes `SEAT_ONTO=rank` — `rec`, `discover`, the first `summon`, `axes` (not `counter`, not a referral hop: `summon_k`
  with `onto` is a 422). `shadow` is for the `rec` layer only (422 otherwise) — its order is the off order, and engine
  functions given `shadow` would write the eval queries into the box's real-use shadow log. With `onto`, each `rec` row
  carries the signal it got (`onto: {objects, strong, weak, bonus}`), `rec.onto` the answer's stats
  (`mode · entities · agents · applied · verdict`), the answer `onto`, and the box record lines `onto`. A
  `recommend_agents` without the `onto` argument (old AIDataHub/gateway) is a 503 before any tool is called.
- **Eval sets** — `python -m tools.seat_evalset build [--experts ../ExpertAgents] [--c-queries <AIDataHub ko-search
  queries.jsonl>] [--pool-file <keys>] [--seed 20261031]` writes `A.jsonl` (600 authored confusions from
  `routing.anti_examples` `# → target` comments, filters L1 · L2 (the answer's key or a name piece — the Korean and English
  names without their role tail and parentheses, and each parenthetical alias; spaces, hyphens and case ignored,
  three-letter acronyms only within word bounds) · generic/unknown/self targets, quotas HW 12×30 · xd 60 ·
  std/oss/misc all · sw 120 with the rest to HW, then xd, then sw; ≤ 2 per answer expert, ≤ 1 per (answer, author);
  dev/test split by answer expert), `A-name.jsonl` (the name bundle), `P.jsonl` (300 referral phrases from
  `expertise.out_of_scope`), `C.jsonl` (card-derived queries, title copies removed), `rels.jsonl` (key pairs and relation
  names only), `manifest.json` and `SEAL.txt` (`A-test sha256=…` over the sorted test qids). Same seed → same qids. No
  sibling ExpertAgents → skipped (exit 0). It refuses to write inside this repo — the sets travel by Drive (decision
  D-E5-8), never into a public repo or AIDataHub. `seal <dir>` re-checks the seal.
- **Runner** — `python -m tools.seat_eval run --sets <dir> [--only A,P,C,H,N,T] [--layers …] [--run <id>] [--split test|dev|all]`
  sends the sets in batches (the secret is read from `MCP_CONFIG`), keeps `<set>.results.jsonl` / `<set>.version.json`
  (no question text) under `runs/<id>/` and prints numbers only: acc@1 · acc@3 · MRR@10 (strict · lenient), discover
  hit@5 · short seats · domain cover, summon recall · screening · asked-seat hit, confusion (confuser above the answer),
  "nobody" precision · recall · F0.5 per signal, N3 (answer domain and relation experts removed), labeler agreement
  (primary overlap over pairs where both gave primaries, "none" agreement apart, domain κ) and picked-vs-label (pinned-expert
  chat only — a "none" label counts as a miss), guards (operators · unknown keys · errors) and thinking latency p50 · p95
  (first `recommend_agents` call of the query vs repeated) — per branch (hw · sw · xd · other), lexical band (answer
  `desc_match` ≥ 0.40) and H source. **A-dev and A-test never mix** (L7): `--split` (default `test` — the gate) sends,
  reports and compares one half; tuning runs use `--split dev` and never send or print A-test; `all` reports the two halves
  apart (`A:dev` · `A:test`). A layer with `tool_error` (or `rec.error` · `fallback`) is a failure, not a wrong answer: its
  metrics and the layers that depend on it are left out of the denominators and counted in `guard.errors` · `dropped`.
  The lexical band is decided once: `bands <B0 off-side run>` writes `<sets>/bands.json` (qid → hi|lo, never overwritten
  without `--force`); report and compare use it (compare falls back to the off side's band, report to its own run). When H
  is in the same run, report adds the A headline weighted by H's band shares (`weighted`). `compare <off> <on> [--split test|dev]`
  pairs two runs per qid (McNemar — exact below 25 discordant pairs, else χ² with continuity correction clipped at 0),
  overall and per group (branch · band · source — gate 3), with the number of queries dropped for tool failures, and
  names any fingerprint field that differs across **every batch** of both runs (`off:`/`on:` for drift inside a run; same
  day, same pool — L8). Report keeps every batch fingerprint and warns on drift inside a run. dev is a smoke; the verdict
  is measured on cae00 (C-31).
  **Ontology arms** — `run … --onto rank,shadow` (absent = everything above, byte for byte). Each batch is sent as before
  (off — same body, same `<set>.results.jsonl`), then right after it once per arm, so the arms see the same pool at the
  same time (L8): `rank` with the off layers into `<run>/onto-rank/`, `shadow` with `rec` only into `<run>/onto-shadow/`.
  Arms go to A · H · N only — not C (card-derived queries name the card's own linked objects, so its owner, the answer,
  gets the bonus: a leak), not P (a referral hop the engine does not give the signal), not T. `onto.json` (also `python -m tools.seat_eval onto <run> [--split]`) pairs each arm with off per qid —
  the same metrics, McNemar, branch · band groups — for `rank` and for `re40` (the shadow top 40 re-sorted by score +
  bonus, the shadow log's formula; outside 40 is unknown — that part is `rank`), plus how far the signal reached:
  `with_entities` (queries where an object was found), `signal_rows`, `answer_signal`, `applied`, `verdict`. An arm
  folder has `arm` in its `run.json`: `report` · `compare` read it as is, `bands` refuses it (bands come from B0 off).
  Arm latency lands in the "repeat" cell (off sent the query first) — latency is not compared by arm.
- **Real-use questions (E5-2, off by default)** — `SEAT_QUESTIONS_COLLECT=1` on the box (the user's permission comes first,
  like the tool-search query collection) records the first utterance of a pinned-expert chat, thinking questions, the
  topic of a deliberation opened with given seats (web `delib_opts.personas` · MCP `deliberate_start(personas)`; not a
  continuation; the seats are not kept — the web picker pre-selects the top recommendations, so they may not be a
  person's pick) and `/전문가` queries into `questions/q-YYYY-MM-DD.jsonl`: date, source, the text with e-mails · JWTs ·
  `Bearer` tokens · uuids · job ids · long hex ids (conversation ids — also when a Korean particle follows) · phone numbers ·
  the caller's e-mail name parts removed, and, for a pinned-expert chat, the experts the person pinned. No time, user or
  conversation. Other people's names are only removed by the portal when it shows the text (the ledger is there).
  Day files older than `SEAT_QUESTIONS_DAYS` (60) are deleted — also with collection off, on the read paths (view ·
  `/health` · label · ingest, once a day). `GET /seat-questions?src=&by=&limit=&offset=`
  (the labeling screen's feed — never ranks, scores, current seats or the picked experts; short, non-standalone and
  near-duplicate (3-gram Jaccard ≥ 0.8) questions are only counted; sources interleaved; `mine` is the given labeler's
  label, others only as a count), `POST /seat-questions/label {qid, by, primary (1–3) | none (core_data · out_of_pool) |
  unsure, also (0–5), via {key: tree|search}, memo, remove?}` (kept with the question text in `questions/labels.jsonl` —
  the H set outlives the 60 days; when the last label of a question is removed, its text is taken out of `labels.jsonl`
  and it is no longer offered), `POST /seat-questions/ingest {items: [{src, text, ts?, picked?}]}` (the portal's
  backfill of the last 60 days; fields that point at a person or a conversation are refused). Who labels is a human
  decision — `SEAT_QUESTIONS_LABELERS` (comma list; empty = anyone) names the accepted `by` values.
- **Persona links (E5-4)** — the core vocabulary's `personas` field (`domains` · `experts` · `data_types` · `no_tools`) is
  validated line by line: domains against the org chart labels (`../HWAXPortal/frontend/src/components/chat/orgTaxonomy.json`),
  types against the vocabulary's `types`, areas and apps against the gateway tool map already fetched; operators (`he`)
  are refused. A bad line is dropped alone; `/health` `core_vocab.personas` shows the counts, the dropped lines with
  reasons, the tables it could not check, org-chart domains with no line, and the shadow log. Shadow log
  (`shadow/s-YYYY-MM-DD.jsonl`, 30 days) is real-use data, so it follows the collection rule — **off by default**,
  `PERSONA_SHADOW_LOG=1` on a box that has the user's permission: for a pinned expert's chat turn, the current preferred
  tools next to what the links would pick; for deliberation first seats and thinking candidates, the detected core types,
  the domains that own them, the domains the seats miss, short seats, and whether all types are data types. No question
  text, time or question hash (the date is the file name). Old files are also removed when `/health` is read. Every
  failure is swallowed — selection is untouched.

Tests: `tests/test_seat_evalset.py`, `tests/test_seat_eval_window.py`, `tests/test_seat_eval_onto.py`, `tests/test_seat_questions.py`,
`tests/test_persona_links.py`
(`HWAX_PORTAL_ROOT` · `HWAX_GATEWAY_ROOT` point the sibling-file check at unmerged work trees).

### Images (portal docs/chat-depth-context T5)

Images reach the models as `image_url` parts (`vision.py`). **Chat:** images uploaded with a message
(`ChatRequest.images` — `[{name, mime, data}]`, checked by content, at most `VISION_MAX_IMAGES` 12 of `VISION_MAX_BYTES`
8 MiB) are stored as artifacts and returned in a `user_images` event; the portal puts those URLs on the history item
(`images`). The last `VISION_HISTORY_IMAGES` (6) images of the conversation — uploads, tool images named in a turn's
evidence or answer — are attached again, and a tool's image is attached right after that tool call's results. A chat
model that does not take images gets transcripts from a model that does (or a line saying the images could not be
read). **Thinking:** seats get the images if the seat model takes them, otherwise transcripts as `[g:N]` in the session
context. **Deliberation** (`/심의`, `/시뮬심의`, `/시험계획`): transcripts are always added to `delib_opts.evidence`
(citable as `[e:N]`); if `VLLM_*` takes images they are also attached to every seat and chair call (`DELIB_IMAGES`).
Transcripts are cached by image hash in `ARTIFACT_DIR/.transcripts`, four at a time, at most `VISION_TRANSCRIBE_MAX` (8).
Nothing is probed at startup. Tests: `tests/test_chat_vision.py`, `tests/test_vision_think_delib.py`; checked once against a real
vision model on vLLM 0.23 (Qwen2.5-VL-3B — upload, an earlier turn's image, a tool's image, deliberation transcripts; portal
`docs/chat-depth-context` CD-D13).

### Report Archive publish token (user decision 10-31 '내보내는 곳만 가린다')

RA's `preview_publish` returns a `confirm_token` (`<expiry>.<43-char signature>`, valid 600 s) and the next chat turn's
`publish_report` reads it from the stored conversation, so the conversation store and the chat's history evidence keep
it. `publish_token.py` masks it where it outlives the turn and the real value is never needed — the portal procedures
rule (`runner._mask_publish_token` · `from_chat.TOKEN_ECHO_MIN`): the JSON field `"confirm_token": "<value>"` (also
inside an escaped JSON string) becomes `[가림:confirm_token]`, and a value found that way of 20+ characters is replaced
verbatim elsewhere in the text (or in the related texts the caller passes). Applied to the HA-29 confirm card (card text
in the reply and the `confirm` event's `args`; the held call keeps the real value and approval sends it), to what a
deliberation takes in from the chat (`delib_opts.evidence` args and bodies, the chat context of `history` — so seats,
the decision, the Report Archive report and the wiki evidence excerpts see the masked form) and to `/보고서` (minutes,
results and the `/보고서 정리` LLM input). Not here: the portal's `wiki_send` (it builds its excerpts from the stored
turn — a portal change). Tests: `tests/test_publish_token_mask.py`.

## Status

- **Now**: LangGraph ReAct agent over vLLM, tools from the MCP Gateway. Per request the
  caller's `groups` are forwarded to the gateway via the `X-HWAX-Groups` header; the
  gateway returns only the tools those groups may use (it owns `allowed_groups` filtering —
  it knows each tool's backend, which is flattened away by the time tools reach here). The
  compiled agent is cached per group-set. MCP/gateway down → degrades to a no-tool answer.
- **Next**: `system_id`-based per-page tool scoping (portal Phase 2; accepted, not yet used).

## prod

Same code; point `VLLM_BASE_URL` at the B300 host running Qwen 72B. dev/prod differ
by that URL only.
