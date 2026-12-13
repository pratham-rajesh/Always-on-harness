# Architecture

This is the longer companion to the [README](../README.md): how the parts fit, what happens to one message, the
database schema, and where each assignment requirement lives.

## The shape

```mermaid
flowchart LR
  subgraph Channels
    TG[Telegram bot]
    WEB[Web dashboard + REST]
    CON[Console / aohctl]
    HOOK[Webhooks]
  end
  subgraph Harness["aoh (one process, asyncio)"]
    IN[(inbox)]
    SCH[Scheduler] -->|due timer → row| IN
    W[Worker<br/>chat lane + background lane]
    IN -->|claim batch| W
    W -->|clock + memory + recent chat| ENG
    ENG[Engine adapter<br/>scripted rules · Claude Agent SDK]
    ENG -->|every tool call| GATE{Policy gate}
    GATE -->|ask| AP[(approvals)]
    ENG -->|harness tools| TOOLS[send_message · set_timer · schedule<br/>list/cancel timers · remember · recall]
    TOOLS --> OUT[(outbox)]
    TOOLS --> TM[(timers)]
    TOOLS --> MEM[(memory files + transcript FTS)]
    W -->|final reply| OUT
    DISP[Outbox dispatcher<br/>retries · quiet hours] --> OUT
  end
  TG & WEB & CON & HOOK -->|submit| IN
  TM --> SCH
  DISP --> TG & WEB & CON
  AP -. Approve/Deny .-> TG & WEB & CON
```

**Process model.** `python -m aoh run` is one OS process that starts these asyncio tasks: the worker loop, the
scheduler loop, the outbox dispatcher, the Telegram poller (and its typing and approval-card helpers, if a bot token
is set), the web server (uvicorn, inside the same event loop), and optionally the console reader. Each task opens its own
SQLite connection and they communicate **only through the database** plus a few small public functions. That keeps the
"bus" visible, and any of them could be split into a separate process later (`aohctl` already is one: it reads and
writes the same file from outside).

**The agent does not run continuously.** Each wake-up is one turn: the worker builds a prompt, the engine runs, the
result is recorded, and nothing of the agent exists until the next wake-up. Continuity comes from three places the
harness controls: the memory files, the transcript table, and the engine's resumable session.

## Life of a message

"remind me at 6pm to call mom", sent from Telegram:

1. `channels/telegram.py` receives the update. It saves the update offset first (so a restart never replays it), checks
   the chat id is the allowed one, reacts with 👀, and calls `inbox.submit(source="telegram", reply_to="telegram", ...)`.
   The message is also written to the `messages` transcript.
2. `worker.py` claims the row and any other queued chat rows of the same conversation as one batch, stopping before a
   slash command. It picks a session: resume if the last chat turn was within `AOH_SESSION_IDLE_MINUTES` and under
   `AOH_SESSION_MAX_TURNS`, otherwise fresh with the last few exchanges injected.
3. `memory.build_turn_prompt` assembles the user message: the wake reason, local time, `core.md`, `index.md`, any
   "unseen notices" (what background jobs said since the last chat turn), and the new message(s). The static persona goes
   in `system_append`, so the prompt-cache prefix stays stable.
4. A `turns` ledger row is inserted (`running`) and `engine.run(TurnRequest)` is awaited under a hard timeout.
5. The engine decides to call `set_timer`. It first awaits `req.gate("mcp__aoh__set_timer", args)`. `gate.py` asks
   `policy.evaluate`, which allows harness tools by invariant, writes a `tool_calls` audit row naming the rule, and
   returns the decision. The tool handler then inserts a `timers` row.
6. The engine returns its final text, "Done, I'll remind you at 18:00". The worker posts it to the outbox (`reply`, to
   `telegram`), records it in the transcript, saves the session, and marks the inbox row `done`.
7. `outbox.dispatch_loop` sends the row through the Telegram channel and marks it `sent`. A failure backs off
   (5s, 30s, 2m, 10m, 1h) and becomes `dead` after six attempts.
8. At 18:00 `scheduler.loop` finds the timer due and inserts an inbox row (`source=timer`, lane `background`) with a
   dedup key of `timer:<id>:<fire time>`, so a crash between "insert" and "mark fired" cannot fire it twice.
9. The worker claims it in the background lane and runs a **fresh** session. The engine calls `send_message("⏰ call
   mom")`; the outbox row is `seen_by_chat=0`, and during quiet hours it would be *held* until the window ends.
10. The next chat turn's prompt carries a one-line "unseen notice" about that message, then marks it seen.

## Why approvals skip the inbox

An *ask* decision blocks inside `approvals.wait()`, which is inside the turn that is running, which holds the chat lane.
If "/approve 3" were an ordinary inbox row, the worker could not claim it until the turn finished, and the turn would be
waiting for it: a deadlock that ends in a timeout. So every channel calls `approvals.handle_text` or `approvals.resolve`
**before** it would submit anything to the inbox, and `resolve` is one atomic `UPDATE ... WHERE status='pending'`, so
the first decision wins. A decision written by another process (`aohctl approve`) is noticed because the waiter also
re-reads the row every two seconds.

## The database

One file, `data/aoh.db`, WAL mode. Migrations are an ordered list in `store.py`; the applied number lives in
`kv.schema_version`. Timestamps are UTC ISO-8601 text and are converted to `AOH_TZ` only for display and cron math.

| Table | Purpose | Column groups |
|---|---|---|
| `inbox` | Everything that can wake the agent. | *what/who*: `source`, `lane`, `conversation`, `reply_to`, `body`, `meta` (JSON). *idempotency*: `dedup_key` (unique). *state*: `status` (queued → claimed → done / failed / skipped), `turn_id`, `error`, and the `created_at` / `claimed_at` / `finished_at` stamps. |
| `turns` | The usage ledger, one row per engine turn. | *identity*: `lane`, `conversation`, `engine`, `model`, `session_id`, `resumed`. *content*: `prompt`, `reply`. *outcome*: `status` (running / ok / error / timeout), `error`. *usage*: `input_tokens`, `output_tokens`, `cost_estimate_usd`, `tool_calls`, `started_at`, `ended_at`. |
| `tool_calls` | The permission audit log and the live view. | `turn_id`, `tool`, `input_json`; `decision` (allow / deny / ask / approved / denied / expired) and `rule` (the id of the rule that decided it); `approval_id`; `created_at`. |
| `outbox` | Everything the agent says. | *where/what*: `channel`, `conversation`, `body`, `kind` (reply / message / notice / approval / alert), `urgent`. *delivery*: `status` (pending / held / sent / dead), `attempts`, `next_attempt_at`, `last_error`, `external_id`, `sent_at`. *links*: `turn_id`, `approval_id`, `seen_by_chat` (0 = a background turn sent it and chat has not been told). |
| `timers` | One-off, cron and interval timers. | `kind`, `spec`, `prompt` (self-contained, because a fresh session runs it); `owner` (agent / system / user; system timers cannot be cancelled by the agent); `next_fire_at`, `last_fired_at`, `fire_count`; `status`. |
| `approvals` | Pending and decided permission requests. | `tool`, `input_json`, `summary` (the human wording on the card), `rule`, `channel`; `status` (pending / approved / denied / expired); `decided_via` (telegram / web / cli / chat / timeout / startup / cancelled); `created_at`, `expires_at`, `decided_at`. |
| `sessions` | The resumable engine session per conversation. | `engine`, `session_id`, `turns`, `last_used_at`. |
| `messages` + `messages_fts` | The transcript (what was said, never tool noise), full-text indexed by triggers. | `role` (user / agent / background), `channel`, `body`, `inbox_id`, `turn_id`. Without FTS5, recall falls back to `LIKE`. |
| `kv` | Small flags. | `schema_version`, `telegram_offset`, `paused`, `last_reflect_at`, `last_chat_channel`, `started_at`, `worker_last_tick`. |

## Safety properties worth knowing

- **Fail closed.** A broken `policy.yaml`, a gate that raises, an approval that times out, and a turn cancelled while
  waiting all end in *deny*. `default: allow` is rejected when the policy loads.
- **Invariants beat configuration.** Writes outside `workspace/` and reads of `.env*`, `data/` and `config/` are denied in
  code, so a permissive YAML cannot open them.
- **Crash recovery.** On startup `inbox.recover()` puts `claimed` rows back in the queue, closes `running` turns as
  interrupted, and expires pending approvals (their waiting coroutine died with the old process).
- **Catch-up, not flood.** A cron timer that was due several times during downtime fires once, and its next run is
  computed from *now*.
- **Isolation.** The scripted engine's shell gets a minimal environment, so nothing secret reaches a command. The Claude
  adapter blanks `ANTHROPIC_API_KEY` and ignores user settings and MCP servers.
- **Kill switch.** `/pause` (or the dashboard button) stops the worker from starting turns while the inbox keeps
  accepting rows; slash commands still run, so `/resume` gets through.

## Design decisions

| Decision | Why |
|---|---|
| SQLite as the bus, not in-memory queues | Nothing is lost on a crash, every stage is inspectable with a `SELECT`, and the dashboard needs no extra plumbing. |
| Timers are inbox rows | The worker has one kind of input to handle, and catch-up and dedup are properties of a table, not of a scheduler thread. |
| Background turns are always fresh | A timer firing next week must not depend on a chat session that has long expired, so timer prompts are written to stand alone. |
| Policy in code, enforced at the gate | A prompt is a request; a gate is a guarantee, and it works the same for any engine. |
| Persona and policy outside `workspace/` | The agent can edit its own memory but never its own rules. |
| Rule-based default engine | The whole pipeline can be demonstrated, tested and run in CI for $0 with no account. |
| The dashboard polls the database | The SSE stream re-reads the tables twice a second and sends only parts whose JSON changed. No pub/sub, and it also catches rows updated in place. |
| Two credentials for the web channel | The dashboard needs `AOH_WEB_TOKEN` (cookie or Bearer); webhooks need their own `AOH_WEBHOOK_TOKEN`, because senders such as GitHub cannot carry a browser cookie. |

## Requirements traceability

| Assignment requirement | Where it lives |
|---|---|
| Inbox | [`inbox.py`](../aoh/inbox.py), the `inbox` table; producers are the channels, `POST /hooks/{name}` and the scheduler |
| Timers | [`scheduler.py`](../aoh/scheduler.py), the `timers` table, the `set_timer` / `schedule` tools, the nightly reflect timer |
| Memory | [`memory.py`](../aoh/memory.py), [`sessions.py`](../aoh/sessions.py), `workspace/memory/`, `messages` + FTS5, the `remember` / `recall` tools |
| Permissions | [`policy.py`](../aoh/policy.py), [`config/policy.yaml`](../config/policy.yaml), [`gate.py`](../aoh/gate.py), [`approvals.py`](../aoh/approvals.py), the `tool_calls` audit table |
| Outbox | [`outbox.py`](../aoh/outbox.py), the `outbox` table, the channel adapters, retries, quiet hours |
| Around any coding SDK | [`engines/base.py`](../aoh/engines/base.py), [`claude_sdk.py`](../aoh/engines/claude_sdk.py), [`scripted.py`](../aoh/engines/scripted.py) |
| Always on | `restart: unless-stopped` in [`compose.yaml`](../compose.yaml), crash recovery, catch-up timers, the `/healthz` check |
| Artifacts and demo | [README](../README.md), this folder, the tests, [CI](../.github/workflows/ci.yml), [DEMO_SCRIPT.md](DEMO_SCRIPT.md), the video link |
