# Demo script (10–14 minutes)

An outline for recording the video, with the exact commands and phrases. Everything typed below was run against the
final build with the rule-based engine. Scenes are in the order that tells the story best; each has a rough duration.

## Before you hit record

- `.env` has `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_CHAT_ID`, `AOH_WEB_TOKEN`, `AOH_WEBHOOK_TOKEN=demo-hook`,
  `AOH_QUIET_HOURS=` (empty for now) and `AOH_SCRIPTED_DELAY_MS=800`. The delay is what makes turns visible on the
  dashboard (claimed → running → done).
- Start clean: `docker compose down`, delete `data/aoh.db` and everything in `workspace/memory/notes/`, then
  `docker compose up -d --build`.
- Windows side by side: the phone (Telegram chat with the bot), the dashboard at
  `http://127.0.0.1:8787/?token=<AOH_WEB_TOKEN>`, and a terminal in the repo folder.

## 1. Hook (30 s)

> "A chatbot dies when you close the tab. This one lives on a server: it wakes itself up, remembers me, asks before it
> does anything risky, and messages me first."

Show the phone and the dashboard side by side. Nothing is happening yet; that is the point.

## 2. The five pieces (1 min)

Show the README diagram and the five-pieces table. One sentence each: **inbox** (everything that wakes it is a row),
**timers** (they only drop rows into the inbox), **memory** (files it edits plus a searchable transcript), **permissions**
(a gate on every tool call), **outbox** (everything it says is a row, with retries and quiet hours).

## 3. Start it (45 s)

```powershell
docker compose up -d
docker compose ps                                  # "healthy"
docker compose exec aoh python -m aoh doctor       # all green
```

Point at the line `engine: scripted (no CLAUDE_CODE_OAUTH_TOKEN; $0)` and say plainly: the brain in this demo is a
rule-based engine; the harness around it is the subject of the project.

## 4. Inbox → outbox (1.5 min)

On the phone: `hello`. On the dashboard, watch the row go **queued → claimed → done**, the ledger row appear, and the
outbox row become **sent**. Then send three messages quickly, for example `run ls`, `what do you remember`,
`list my timers`: one batched answer. Say: "several quick messages are answered together".

## 5. Timers (2 min)

- Phone: `remind me in 2 minutes to stretch`. The **Timers** tab shows a countdown. It fires as a *timer* row in the
  inbox, and the phone buzzes with "⏰ stretch".
- `every 5 minutes drink water`: a cron timer appears.
- `/timers`, then `/cancel <id>` (the id of the water timer). The timer shows as cancelled.

## 6. Memory (2 min)

- `remember that I'm vegetarian` → "Saved to core.md."
- `remember for school: demo is Friday` → "Saved to notes/school.md (listed in index.md)." Open the **Memory** tab.
- In the terminal: `docker compose restart`. Then on the phone `what do you remember`: it survived.
- `search demo`: a full-text hit from the transcript, with its date.
- `/new`, then `/status`: it says *fresh session*.
- Say `remember that I'm vegetarian` once more so there is a duplicate bullet, then `/reflect`: "removed 1 duplicate
  bullet(s)".

## 7. Permissions (2.5 min), the key scene

Keep the dashboard's **Live turn** tab visible: each tool call appears with a decision badge and the rule id.

| Say | Result to point at |
|---|---|
| `run ls` | allowed silently, rule `read-only-shell` |
| `run sudo reboot` | **denied**, rule `no-sudo`, and the reply shows the reason |
| `write ../hack.txt: hi` | **denied** by the hard invariant (`invariant:write-outside-workspace`) |
| `write notes.txt: buy milk` | allowed: inside the workspace |
| `push to github` | an approval card with ✅ / ❌ on the phone. Tap **Deny**: "denied". Send it again and tap **Approve**: "approved, simulated push (nothing left this machine)" |
| `fetch https://example.com` | an approval card again, but approve it from the **dashboard** banner this time |

Then open [`config/policy.yaml`](../config/policy.yaml) and the invariants at the top of
[`aoh/policy.py`](../aoh/policy.py): "the rules live here, in the harness, not in a prompt, and the agent cannot edit
this folder".

Optional, 30 s: send `push to github`, don't answer, and run `docker compose exec aoh python -m aoh ctl approvals` to
show the pending row. Approve it with `docker compose exec aoh python -m aoh ctl approve <id>`: a decision from another
process is picked up. To show a timeout, set `AOH_APPROVAL_TIMEOUT_S=10` first; no answer means denied.

## 8. Always on (2 min)

- `remind me in 3 minutes to check the demo`, then right away `docker compose restart`. It still fires: the timer is a
  row in the database.
- **Quiet hours.** Edit `.env` so `AOH_QUIET_HOURS` is a window that contains *now* and ends about two minutes from now
  (for example `14:03-14:07` at 14:05), then `docker compose up -d`. Send `remind me in 1 minute to stretch`. The
  reminder shows in the **Outbox** tab as **held**, and is delivered when the window ends. Chat replies and approval
  cards are never held.
- A webhook wakes the agent:
  ```powershell
  curl.exe -X POST -H "X-AOH-Token: demo-hook" -d '{\"event\":\"build failed\"}' http://127.0.0.1:8787/hooks/ci
  ```
  The phone receives "🔔 Webhook 'ci': {"event": "build failed"}".
- `/pause`, then send a message: it is queued but nothing runs. `/resume`: it is answered. The dashboard's header
  button does the same.

## 9. The brain is pluggable (1 min)

Open [`engines/base.py`](../aoh/engines/base.py) (the `Engine` protocol) and
[`engines/claude_sdk.py`](../aoh/engines/claude_sdk.py). Say: "the harness tools go in as an MCP server, and every tool
call goes through the same policy gate through a `PreToolUse` hook. Setting `AOH_ENGINE=claude_sdk` with a token swaps
in Claude Code. I run the free rule-based engine so the project costs $0." **Do not run the Claude engine on camera.**

## 10. Code tour (1.5 min)

`store.py` → `inbox.py` → `worker.py` → `scheduler.py` → `policy.py` + `approvals.py` → `tools.py` →
`engines/claude_sdk.py`. Finish by running `pytest -q` in the terminal (about 290 tests, a few seconds, all offline).

## 11. Close (20 s)

Show the repo URL, `https://github.com/pratham-rajesh/Always-on-harness`. Credit Neural Breakdown's video and
`avbiswas/neural-agent` as the inspiration, and say it is an independent implementation with no code copied.

## After recording

- Paste the video URL into the README, replacing `VIDEO_LINK_HERE`.
- Restore `AOH_QUIET_HOURS` to your real value.

## The dashboard screenshot

`docs/img/dashboard.png` (used in the README) was taken headlessly with Edge against a scratch run that played the
permission scene. To retake it: `msedge --headless=new --window-size=1400,900 --timeout=7000
--screenshot=docs/img/dashboard.png "http://127.0.0.1:8787/?token=<AOH_WEB_TOKEN>"`. Check it for local paths first;
tool-call rows show the workspace's absolute path.
