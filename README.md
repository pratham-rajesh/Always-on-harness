# Always-On Harness

[![CI](https://github.com/pratham-rajesh/Always-on-harness/actions/workflows/ci.yml/badge.svg)](https://github.com/pratham-rajesh/Always-on-harness/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A chatbot stops existing when you close the tab. This project is the machinery that keeps an agent *around*: it lives
on a server, wakes itself for a message, a timer or a webhook, remembers you between conversations, asks before it
does anything risky, and can message you first. It is a small, readable Python harness (about 4,300 lines) that you can
wrap around any coding-agent SDK, and it runs for **$0**.

> **Honest note on the brain.** The default engine is a *rule-based* one with no model. It understands a fixed set of
> phrasings ("remind me in 2 minutes to stretch", "run ls", "push to github") and drives the *real* inbox, timers,
> memory, permission gate and outbox, exactly as a model would. The harness is the subject of this project, so it is
> the part that is real. A Claude Agent SDK adapter ships as an optional engine; this submission never runs it
> (see [Limits](#limits)).

## What's built

- **The five pieces**, working end to end through one SQLite file: inbox, timers, memory, permissions and outbox.
- **Two lanes.** A chat lane (one turn at a time, quick messages batched, a resumable session) and a background lane for
  timers and webhooks (fresh session per turn, a few in parallel, silent unless the agent calls `send_message`).
- **Three ways in, plus the scheduler.** A Telegram bot (long polling, so no open ports), a live web dashboard with a REST
  API and an SSE stream, a console REPL with an `aohctl` CLI, and token-protected webhooks with idempotent delivery.
- **Timers that survive downtime.** One-off, interval and cron timers; after an outage a cron timer fires once, not once
  per missed slot; system timers (the nightly reflect) cannot be cancelled by the agent.
- **Memory the agent maintains.** `core.md`, an index and topic notes with size caps, FTS5 transcript search, "unseen
  notices" so chat knows what background jobs said, and a nightly consolidation job that is size-checked afterwards.
- **A real permission gate.** Hard invariants in code, YAML deny/allow/ask rules, per-call audit rows with the rule id,
  approval cards with Telegram buttons and dashboard buttons, `/approve` and `/deny` handled out of band, and a
  fail-closed default (timeout, restart and cancelled turn all mean deny).
- **Delivery you can trust.** An outbox with retries, exponential backoff, a dead-letter state, quiet hours that hold
  non-urgent messages, and chunking for Telegram.
- **Operations.** A kill switch (`/pause`, `/resume`), a usage ledger with a daily turn cap, crash recovery on startup,
  `aoh doctor`, a `/healthz` endpoint, and a Docker image with `restart: unless-stopped`.
- **Pluggable engines.** A normalized event stream, a rule-based default engine, and an optional Claude Agent SDK adapter
  whose tool calls pass through the same gate.
- **A $0 guard** that refuses to start if an API key is present.
- **Verification.** About 290 offline tests, a GitHub Actions workflow (tests plus a Docker build that waits for the
  healthcheck), deployment, architecture and demo guides in [`docs/`](docs).

## The five pieces

| Piece | What it means here | Code |
|---|---|---|
| **Inbox** | Everything that can wake the agent (a chat message, a timer, a webhook) becomes a row in a SQLite table. Chat messages that arrive together are answered together. | [`inbox.py`](aoh/inbox.py), [`worker.py`](aoh/worker.py) |
| **Timers** | One-off, interval and cron timers. The scheduler never calls an engine; it only drops rows into the inbox. After downtime a cron timer fires *once*, not once per missed slot. | [`scheduler.py`](aoh/scheduler.py) |
| **Memory** | Markdown files the agent edits itself, a searchable transcript (SQLite FTS5), a resume-or-fresh session policy, and a nightly "reflect" job that tidies the files. | [`memory.py`](aoh/memory.py), [`sessions.py`](aoh/sessions.py) |
| **Permissions** | Every tool call passes through a harness-owned policy: allow, deny, or ask. *Ask* sends Approve / Deny buttons to your phone and blocks the call until you answer. | [`policy.py`](aoh/policy.py), [`gate.py`](aoh/gate.py), [`approvals.py`](aoh/approvals.py), [`config/policy.yaml`](config/policy.yaml) |
| **Outbox** | Everything the agent says becomes a row. Channel adapters deliver it with retries and backoff; non-urgent background messages are held during quiet hours. | [`outbox.py`](aoh/outbox.py), [`channels/`](aoh/channels) |

These five wrap any engine through one small interface ([`engines/base.py`](aoh/engines/base.py)).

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

![The live dashboard: chat on the left, the inbox → worker → outbox pipeline and each tool call's policy decision on the right](docs/img/dashboard.png)

The agent is not running all the time. For each event the harness wakes it, it handles the event in one turn, and then
it stops. Each part talks to the others **only through SQLite** (in WAL mode), so a crash or restart loses nothing.

## Quickstart (offline, two minutes)

Python 3.11 or newer. No account, no API key, no network needed.

PowerShell:

```powershell
py -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
python -m aoh doctor                 # a green/red checklist
python -m aoh run --console          # type messages here; the dashboard opens on the printed URL
```

bash:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
python -m aoh doctor
python -m aoh run --console
```

`aoh run` prints a dashboard URL. Open it, then try: `remind me in 1 minute to stretch`, `run ls`, `push to github`.
In a second terminal, `aohctl watch` shows the same pipeline in text.

## Run it always-on (free)

1. Create a Telegram bot with [@BotFather](https://t.me/BotFather) (`/newbot`, free) and copy the token.
2. `cp .env.example .env` and set `TELEGRAM_BOT_TOKEN`, `AOH_WEB_TOKEN` and, if you want webhooks, `AOH_WEBHOOK_TOKEN`.
3. `docker compose up -d --build`. Message your bot, copy the chat id the log prints into `TELEGRAM_ALLOWED_CHAT_ID`,
   and `docker compose restart`.

`restart: unless-stopped` brings it back after crashes and reboots. Telegram is reached by **outbound long polling
only**, so the host needs no open port and no domain; a free VM works with zero networking setup.
[`docs/DEPLOY.md`](docs/DEPLOY.md) has the step-by-step for Docker Desktop, an Oracle Always Free VM, a Google Cloud
`e2-micro`, any spare machine, and a plain systemd unit.

## What it costs

| Component | Cost |
|---|---|
| Engine (default: rule-based, no model) | $0 |
| SQLite (inbox, outbox, timers, memory, ledger) | $0 |
| Telegram Bot API | $0 |
| Web dashboard and webhooks | $0 |
| CI (GitHub Actions, public repo) | $0 |
| Hosting | $0 on your own machine; a free-tier VM also costs $0 but its sign-up asks for a card for identity checks |
| Model calls | none, ever, unless *you* turn on the optional engine |

There is a guard for accidents: if `ANTHROPIC_API_KEY` is set, the harness **refuses to start** and explains that the
key would bill the paid API ([`config.py`](aoh/config.py)). `AOH_ALLOW_API_KEY=1` is an escape hatch this project does
not use.

## Talk to it

The rule-based engine understands these phrasings (the table is at the top of
[`engines/scripted.py`](aoh/engines/scripted.py)):

| Say | What happens |
|---|---|
| `remind me in 2 minutes to stretch` / `remind me at 18:30 to call mom` | `set_timer`; the reminder arrives as a *timer* wake-up |
| `every 5 minutes drink water` / `every day at 9:00 check my calendar` / `cron 0 9 * * 1-5 \| standup` | `schedule` (cron) |
| `list my timers` / `cancel timer 3` | `list_timers` / `cancel_timer` |
| `remember that I'm vegetarian` / `remember for school: demo is Friday` | `remember` (core.md, or a note plus an index line) |
| `what do you remember` / `search vegetarian` | reads memory / full-text search of the transcript |
| `run ls` · `run sudo whoami` | `Bash` through the gate: the first is allowed, the second denied |
| `write notes.txt: buy milk` · `write ../escape.txt: hi` | `Write` through the gate: inside the workspace is allowed, outside is denied |
| `fetch https://example.com` | `WebFetch`: asks for approval, then does an HTTP GET |
| `push to github` | asks for approval; even when approved it is only *simulated* |
| `tell me later <text>` | `send_message` |
| anything else | an echo of what it understood, the wake reason and this table |

Slash commands are answered by the harness itself, with no engine turn: `/help`, `/status`, `/new`, `/memory`,
`/reflect`, `/timers`, `/cancel N`, `/approve N`, `/deny N`, `/pause`, `/resume`.

`aohctl` (also `python -m aoh ctl`) works from a terminal: `say`, `inbox`, `outbox`, `turns`, `tools`, `approvals`,
`approve N`, `deny N`, `timers`, `memory`, `pause`, `resume`, `watch`, `doctor`.

Anything can also wake it over HTTP:

```bash
curl -X POST -H "X-AOH-Token: $AOH_WEBHOOK_TOKEN" -d '{"event":"build failed"}' http://127.0.0.1:8787/hooks/ci
```

## Permission model

The system prompt tells a model the rules, but the rules are **enforced in the harness**, on every tool call, by
[`policy.py`](aoh/policy.py). A model cannot talk its way past them.

Evaluation order:

1. **Hard invariants in code**, which the YAML cannot override: nothing is written outside `workspace/`; `.env*`,
   `data/`, `config/` and the Claude login are never read; shell redirections and path-like words are checked too;
   harness tools (`mcp__aoh__*`) are always allowed.
2. **`deny` rules** in [`config/policy.yaml`](config/policy.yaml): the first match denies.
3. **`allow` / `ask` rules** in file order: the first match wins.
4. **`default`**, which ships as `ask`. An unknown tool is never silently allowed, and `default: allow` is rejected.

A broken policy file fails closed (the turn stops with an error). The persona and the policy live in `config/`, outside
the agent's workspace, so the agent cannot edit its own rules.

When a rule says *ask*, the gate writes an `approvals` row and posts a card to your channel (Telegram buttons ✅ / ❌,
inline buttons in the dashboard, or `/approve N`). The tool call **waits**. The first decision wins; a timeout, a turn
cancelled while waiting, and a restart all count as **deny**. A denial tells the model not to find another route.

Approval decisions deliberately **bypass the inbox**: the worker is blocked inside the very turn that is waiting for the
answer, so a "/approve 3" queued behind it could never be read. Channels resolve it directly with
`approvals.resolve()`, and a decision made from another process (`aohctl approve 3`) is picked up by polling the
database. Every call, with the rule that decided it, is recorded in the `tool_calls` table.

## How a message flows

1. A channel (Telegram, dashboard, console) calls `inbox.submit(...)`.
2. The worker claims the row, and any other queued chat messages, as one batch.
3. It picks a session (resume or fresh) and builds the turn context: clock, memory, recent chat.
4. It calls `engine.run(...)`. Each tool call goes through the gate; harness tools write timers, memory and outbox rows.
5. The final text goes to the outbox; the dispatcher delivers it and marks the row `sent`.
6. When a timer comes due, the scheduler inserts an inbox row and the worker runs it in a fresh background session.

[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) has the full walkthrough and the table schema.

## Swapping the engine

An engine is anything with a `name` and an async `run(TurnRequest) -> TurnResult`
([`engines/base.py`](aoh/engines/base.py)). The one rule: **call `req.gate` before every tool call.**

```python
from aoh.engines.base import EngineEvent, TurnRequest, TurnResult

class MyEngine:
    name = "my_engine"

    async def run(self, req: TurnRequest) -> TurnResult:
        tool = {t.name: t for t in req.tools}["set_timer"]       # harness tools come in req.tools
        args = {"prompt": "stretch", "in_minutes": 2}
        await req.on_event(EngineEvent("tool_call", {"tool": tool.name, "input": args}))
        verdict = await req.gate("mcp__aoh__" + tool.name, args)   # the policy decides
        if not verdict.allow:
            return TurnResult(text=f"Not allowed: {verdict.reason}", session_id=None)
        result = await tool.handler(args, req.tool_ctx)            # run the same handler a real SDK would
        return TurnResult(text=result, session_id=None)
```

Register it in [`engines/__init__.py`](aoh/engines/__init__.py). Only files under `aoh/engines/` may import an SDK.

## Optional: plug in Claude Code

[`engines/claude_sdk.py`](aoh/engines/claude_sdk.py) adapts the [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/python):
the harness tools go in as an in-process MCP server (`mcp__aoh__*`), the built-in tools are an explicit allowlist (Claude
Code's own cron and wakeup tools are left out, because they live inside one session and never fire once it ends), and a
`PreToolUse` hook with no matcher sends *every* tool call to the same gate. A `can_use_tool` fallback denies anything the
gate did not allow.

A reader with their own Claude subscription could enable it with `pip install -e ".[claude]"`, `CLAUDE_CODE_OAUTH_TOKEN`
and `AOH_ENGINE=claude_sdk`. **This submission does not use it, and the adapter has not been run against a live
model**; its tests use fakes only.

## Tests

```bash
pytest -q
```

About 290 tests run offline in under ten seconds against a temporary database, workspace and config, using the
rule-based engine. They cover the schema and migrations, inbox batching and crash recovery, worker lanes (errors,
timeouts, the daily cap, pause), timer catch-up and dedup, the harness tools, every branch of the policy and its
invariants, approvals (including races and timeouts), memory and sessions, outbox retries and quiet hours, the Telegram
and web channels (auth, webhooks, SSE), the `$0` guard, and the Claude adapter's option building and message mapping.
No test contacts a model.

## Layout

```
aoh/
  __main__.py     run / doctor / once / ctl            config.py   settings, the $0 guard
  store.py        SQLite schema and migrations         inbox.py    submit, claim, recover
  worker.py       lanes, turns, ledger, errors         scheduler.py   timers -> inbox rows
  memory.py       files, FTS recall, prompt builder    sessions.py    resume vs fresh, notices
  policy.py       rules + invariants                   gate.py        every tool call
  approvals.py    ask / wait / resolve                 tools.py       the harness tools
  commands.py     slash commands                       outbox.py      dispatch, retry, quiet hours
  ctl.py          aohctl                               doctor.py      green/red checklist
  engines/        base.py, scripted.py, claude_sdk.py
  channels/       telegram.py, web.py, console.py
  web/static/     the dashboard (vanilla JS, no build step)
config/           persona.md, policy.yaml (harness-owned, read-only to the agent)
workspace/        the agent's files and memory (seed files only are committed)
tests/ · docs/ · Dockerfile · compose.yaml · .github/workflows/ci.yml
```

## Design decisions

- **SQLite is the bus.** The inbox, outbox, timers, approvals, transcript and audit log are tables, not in-memory
  queues, so a crash loses nothing, and the pieces could be split into separate processes without changing how they talk.
- **Timers are just inbox rows.** The scheduler never touches an engine. A timer and a chat message are the same kind of
  thing to the worker, which makes catch-up after downtime and "fire once, not once per missed slot" easy to get right.
- **Stateless background turns, a session policy for chat.** Background turns always start fresh, so a timer prompt must
  stand alone. Chat resumes the engine session while it is recent (warm prompt cache) and otherwise starts fresh and
  re-injects the last few exchanges.
- **Policy lives in the harness.** The prompt describes the rules; code enforces them, whichever engine is plugged in.
- **Harness-owned persona and policy.** They sit outside the workspace, and an invariant forbids writes outside it, so
  the agent cannot loosen its own permissions.
- **Quiet hours in the outbox.** Non-urgent background messages that arrive at 2am are *held* and delivered at 07:00;
  chat replies and approval requests never are.
- **A $0 guard.** The default path cannot spend money, and an accidental API key stops the process instead of billing.

## Limits

- Built for a single user and a single chat conversation (`main`).
- The default engine is rule-based, so it only understands the phrasings above. It demonstrates the harness; it is not
  an assistant.
- The `claude_sdk` adapter has **never been run live**. It was written from the documented SDK API and tested with fakes.
  If it is used, the Claude plan's own rate limits apply, and the policy gate only covers what the SDK lets the adapter
  intercept.
- "Publish" actions (such as `git push`) are always simulated by the rule-based engine, even when approved.

## Credits

Inspired by the Neural Breakdown video *"Build your own Self-Improving Always-On Agent Harness in Python"* and its
companion project [`avbiswas/neural-agent`](https://github.com/avbiswas/neural-agent). This is an independent
implementation: it shares the ideas (an inbox as the wake-up queue, timers as rows, a session policy, approvals that
block the tool call) but **no code**.

## License

[MIT](LICENSE) © 2026 Pratham Rajesh
