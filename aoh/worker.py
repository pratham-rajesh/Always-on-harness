"""The worker: claims inbox rows and runs one engine turn per batch.

Two lanes. Chat: one turn at a time, several queued messages answered together. Background
(timers, webhooks): a few in parallel, each in a fresh session, silent unless the agent calls
send_message. Every model turn gets a ledger row; slash commands are answered with no turn.
Chat turns resume the engine session when it is recent (sessions.py); /reflect and the nightly
reflect timer run a memory-consolidation turn. The worker hands every engine a gate (make_gate)
that all tool calls must pass; phase 8 swaps its placeholder rules for the real policy. Nothing in here may crash the loop: handle() catches
everything and records the failure on the inbox row.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from . import commands, inbox, memory, outbox, sessions
from .config import Settings
from .engines.base import Engine, EngineEvent, GateResult, TurnRequest, TurnResult
from .store import kv_get, kv_set, now
from .tools import ToolContext, all_tools

log = logging.getLogger("aoh.worker")

TICK_S = 0.5
HARNESS_TOOL_PREFIX = "mcp__aoh__"
FILE_TOOLS = {"Read", "Write", "Edit", "Glob", "Grep"}


@dataclass
class Outcome:
    """What running one engine turn produced."""

    status: str  # ok | error | timeout
    error: str | None
    result: TurnResult | None
    turn_id: int
    resumed: bool


class Worker:
    def __init__(self, settings: Settings, db: sqlite3.Connection, engine: Engine):
        self.settings = settings
        self.db = db
        self.engine = engine
        self.chat_task: asyncio.Task | None = None
        self.background_tasks: set[asyncio.Task] = set()
        self.cap_alerted_on: str | None = None  # local date of the last "daily cap reached" alert

    # --- the loop ---------------------------------------------------------

    async def loop(self) -> None:
        """Recover from any crash, then claim and run work forever."""
        counts = inbox.recover(self.db)
        if any(counts.values()):
            log.warning("recovered after a restart: %s", counts)
        while True:
            try:
                await self.step()
            except Exception:
                log.exception("worker step failed; continuing")
            await asyncio.sleep(TICK_S)

    async def step(self) -> None:
        """One pass: start whatever work is ready. Never waits for a turn to finish."""
        kv_set(self.db, "worker_last_tick", now())
        self.background_tasks = {t for t in self.background_tasks if not t.done()}
        paused = kv_get(self.db, "paused") == "1"
        if paused:
            # The kill switch: no turns start, but slash commands still run so /resume can get through.
            if self._chat_idle() and (batch := inbox.claim_command(self.db)):
                self.chat_task = asyncio.create_task(self.handle(batch))
            return
        while len(self.background_tasks) < self.settings.background_concurrency and (
            rows := inbox.claim_background(self.db, 1)
        ):
            self.background_tasks.add(asyncio.create_task(self.handle(rows)))
        if self._chat_idle() and (batch := inbox.claim_chat_batch(self.db)):
            self.chat_task = asyncio.create_task(self.handle(batch))

    def _chat_idle(self) -> bool:
        return self.chat_task is None or self.chat_task.done()

    async def wait_idle(self) -> None:
        """Wait for all running turns to finish (used by tests and shutdown)."""
        tasks = [t for t in [self.chat_task, *self.background_tasks] if t is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # --- handling one batch ----------------------------------------------

    async def handle(self, batch: list[sqlite3.Row]) -> None:
        ids = [r["id"] for r in batch]
        try:
            head = batch[0]
            if commands.is_reflect(head["body"]):
                await self._run_reflect(head)
            elif head["lane"] == "chat" and inbox.is_command(head["body"]):
                await self._run_command(head)
            else:
                await self._run_turn(batch)
        except Exception as exc:  # last line of defence: never leave a row claimed, never kill the loop
            log.exception("handling inbox rows %s failed", ids)
            inbox.finish(self.db, ids, "failed", error=f"worker error: {exc}")

    async def _run_command(self, row: sqlite3.Row) -> None:
        ctx = commands.CommandContext(self.db, self.settings, self.engine.name, row["conversation"])
        reply = await commands.run(ctx, row["body"])
        self._reply(row, reply)
        inbox.finish(self.db, [row["id"]], "done")

    async def _run_turn(self, batch: list[sqlite3.Row]) -> None:
        head = batch[0]
        lane, ids = head["lane"], [r["id"] for r in batch]

        if commands.turns_today(self.db, self.settings) >= self.settings.max_turns_per_day:
            cap = self.settings.max_turns_per_day
            if lane == "chat":
                self._reply(
                    head,
                    f"Daily turn limit reached ({cap}). I'll pick up again at midnight, "
                    "or raise AOH_MAX_TURNS_PER_DAY.",
                )
            else:
                self._alert_cap_once(cap)
            inbox.finish(self.db, ids, "skipped", error="daily turn cap reached")
            return

        conversation = head["conversation"]
        session_id, notices, exchanges = None, [], ""
        if lane == "chat":
            session_id = sessions.pick_session(self.db, self.settings, conversation, self.engine.name)
            notices = sessions.unseen_notices(self.db, self.settings)
            if session_id is None:  # a fresh session has no chat memory, so give it the last few exchanges
                exchanges = sessions.recent_exchanges(self.db, conversation, ids)
        prompt = memory.build_turn_prompt(self.db, self.settings, batch, lane, notices=notices, exchanges=exchanges)
        out = await self._execute(head, lane, prompt, session_id)

        if out.status == "ok":
            if lane == "chat":
                self._reply(head, out.result.text, turn_id=out.turn_id, record=True)
                sessions.save_session(self.db, conversation, self.engine.name, out.result.session_id, out.resumed)
                sessions.mark_seen(self.db, [n["id"] for n in notices])
            inbox.finish(self.db, ids, "done", turn_id=out.turn_id)
            return
        self._fail(head, ids, lane, out)

    async def _execute(self, head: sqlite3.Row, lane: str, prompt: str, session_id: str | None) -> Outcome:
        """Run one engine turn: ledger row, request, timeout and error handling. Never raises."""
        turn_id = self.db.execute(
            "INSERT INTO turns(lane, conversation, engine, model, session_id, resumed, prompt, status, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?)",
            (lane, head["conversation"], self.engine.name, self.settings.model, session_id,
             int(session_id is not None), prompt, now()),
        ).lastrowid
        persona_path = self.settings.persona_path
        req = TurnRequest(
            prompt=prompt,
            system_append=persona_path.read_text(encoding="utf-8") if persona_path.is_file() else "",
            session_id=session_id,
            model=self.settings.model,
            cwd=self.settings.workspace,
            tools=all_tools(),
            tool_ctx=ToolContext(
                settings=self.settings,
                db=self.db,
                turn_id=turn_id,
                lane=lane,
                conversation=head["conversation"],
                reply_to=head["reply_to"] if lane == "chat" else None,
                source=head["source"],
            ),
            gate=self.make_gate(turn_id, lane),
            on_event=self._on_event,
        )
        status, error, result = "ok", None, None
        try:
            result = await asyncio.wait_for(self.engine.run(req), self.settings.turn_timeout_s)
            if result.is_error:
                status, error = "error", result.error or "the engine reported an error"
        except asyncio.TimeoutError:
            status, error = "timeout", f"turn exceeded {self.settings.turn_timeout_s}s"
        except Exception as exc:  # the engine is allowed to fail; the harness is not
            log.exception("engine failed")
            status, error = "error", f"{type(exc).__name__}: {exc}"
        resumed = session_id is not None and not (result is not None and result.resumed is False)
        self.db.execute(
            "UPDATE turns SET status=?, error=?, reply=?, session_id=?, resumed=?, input_tokens=?, output_tokens=?, "
            "cost_estimate_usd=?, tool_calls=?, ended_at=? WHERE id=?",
            (
                status, error,
                result.text if result else None,
                result.session_id if result else session_id,
                int(resumed),
                result.input_tokens if result else None,
                result.output_tokens if result else None,
                result.cost_estimate_usd if result else None,
                result.tool_calls if result else 0,
                now(), turn_id,
            ),
        )
        return Outcome(status, error, result, turn_id, resumed)

    def _fail(self, head: sqlite3.Row, ids: list[int], lane: str, out: Outcome) -> None:
        """Say so, so a failure is never silent, and mark the inbox rows failed."""
        if out.status == "timeout":
            person_msg = "That took too long and I stopped it."
        else:
            person_msg = f"Sorry, something went wrong on my side: {out.error}"
        if lane == "chat" and not commands.is_reflect(head["body"]):
            self._reply(head, person_msg, turn_id=out.turn_id)
        else:
            outbox.post(
                self.db, self.settings.primary_channel,
                f"Background job failed: {out.error}\n({head['body'][:200]})", "alert", turn_id=out.turn_id,
            )
        inbox.finish(self.db, ids, "failed", turn_id=out.turn_id, error=out.error)

    async def _run_reflect(self, head: sqlite3.Row) -> None:
        """Memory consolidation: a fresh background-style turn, then a size check, then a summary."""
        ids = [head["id"]]
        asked = head["lane"] == "chat"  # the person typed /reflect, so answer them directly
        if kv_get(self.db, "paused") == "1":
            self._reply(head, "I'm paused, so I did not reflect. /resume first, then /reflect.")
            inbox.finish(self.db, ids, "skipped", error="paused")
            return
        if commands.turns_today(self.db, self.settings) >= self.settings.max_turns_per_day:
            if asked:
                self._reply(head, "Daily turn limit reached, so I did not reflect.")
            inbox.finish(self.db, ids, "skipped", error="daily turn cap reached")
            return
        memory.ensure_memory(self.settings)
        out = await self._execute(head, "background", memory.build_reflect_prompt(
            self.db, self.settings, kv_get(self.db, "last_reflect_at")), None)
        if out.status == "ok" and (problems := memory.oversize(self.settings)):
            # Once: resume the same session and ask for the cleanup the caps require.
            check = f"{memory.CHECK_MARKER} {'; '.join(problems)}. Move details into notes, don't lose information."
            follow = await self._execute(head, "background", check, out.result.session_id)
            if follow.status == "ok":
                out.result.text += "\n" + follow.result.text
            problems = memory.oversize(self.settings)
            if problems:
                out.result.text += f"\nStill over the cap after cleanup: {'; '.join(problems)}."
        if out.status != "ok":
            self._fail(head, ids, "background", out)
            return
        kv_set(self.db, "last_reflect_at", now())  # only after a successful run
        summary = out.result.text
        if asked:
            self._reply(head, summary, turn_id=out.turn_id)
        else:  # a non-urgent notice: quiet hours hold it until morning
            outbox.post(
                self.db, self.settings.primary_channel, summary, "notice", turn_id=out.turn_id,
                settings=self.settings, background=True,
            )
        inbox.finish(self.db, ids, "done", turn_id=out.turn_id)

    # --- helpers ------------------------------------------------------------

    def _reply(self, row: sqlite3.Row, text: str, *, turn_id: int | None = None, record: bool = False) -> None:
        channel = row["reply_to"] or self.settings.primary_channel
        outbox.post(self.db, channel, text, "reply", turn_id=turn_id, conversation=row["conversation"])
        if record:  # the agent's side of the transcript, for recall and for fresh-session context
            self.db.execute(
                "INSERT INTO messages(conversation, role, channel, body, inbox_id, turn_id, created_at) "
                "VALUES (?, 'agent', ?, ?, ?, ?, ?)",
                (row["conversation"], channel, text, row["id"], turn_id, now()),
            )

    def _alert_cap_once(self, cap: int) -> None:
        today = commands.today_start(self.settings)
        if self.cap_alerted_on != today:
            self.cap_alerted_on = today
            outbox.post(
                self.db, self.settings.primary_channel,
                f"Daily turn limit reached ({cap}); background jobs are being skipped until midnight.", "alert",
            )

    async def _on_event(self, event: EngineEvent) -> None:
        """Engine events (text, tool calls, results). The dashboard reads the tool_calls table instead."""

    def _inside_workspace(self, tool_input: dict) -> bool:
        raw = tool_input.get("file_path") or tool_input.get("path")
        if not raw:
            return False
        root = self.settings.workspace.resolve()
        path = Path(raw)
        path = (path if path.is_absolute() else root / path).resolve()  # resolve() also folds any ".."
        return path == root or root in path.parents

    def make_gate(self, turn_id: int, lane: str):
        """The gate every tool call passes through, with an audit row per call.

        Placeholder rules until phase 8 brings the real policy: harness tools and file tools inside
        the workspace are allowed, everything else is denied.
        """

        async def gate(tool: str, tool_input: dict) -> GateResult:
            if tool.startswith(HARNESS_TOOL_PREFIX):
                allow, rule, reason = True, "invariant:harness-tools", ""
            elif tool in FILE_TOOLS and self._inside_workspace(tool_input):
                allow, rule, reason = True, "placeholder:workspace-files", ""
            else:
                allow, rule = False, "default-deny"
                reason = "No permission policy is loaded yet, so this tool is not allowed."
            self.db.execute(
                "INSERT INTO tool_calls(turn_id, tool, input_json, decision, rule, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (turn_id, tool, json.dumps(tool_input, default=str)[:4000], "allow" if allow else "deny", rule, now()),
            )
            return GateResult(allow, reason)

        return gate
