"""The default engine: deterministic, rule-based, no model. Costs $0 and needs no account.

It drives the real harness tools and the real policy gate exactly as a model would, so the rest
of the harness cannot tell the difference. Two modes:
  * script mode (tests): ScriptedEngine(script=[Call(...), Say(...)]) plays fixed steps;
  * rules mode (the demo): case-insensitive regexes in INTENTS map phrases to tool calls.
Later phases add intents next to the tools they use; unmatched text gets the help reply.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

from .base import EngineEvent, GateResult, TurnRequest, TurnResult, harness_tool_name

# Runs a built-in tool (Bash, Write, ...) once the gate has allowed it. Returns the output text.
Executor = Callable[[str, dict], Awaitable[str]]


@dataclass
class Say:
    """Script step: part of the final reply."""

    text: str


@dataclass
class Call:
    """Script step: call a tool. A harness tool name (e.g. "set_timer") or a built-in ("Bash")."""

    tool: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Intent:
    """One row of the phrasing table: when `pattern` matches, `handler` (a method name) runs."""

    name: str
    pattern: re.Pattern
    example: str
    handler: str


def _rx(expr: str) -> re.Pattern:
    return re.compile(expr, re.IGNORECASE | re.DOTALL)


# The phrasing table. Keep it short and readable: the README lists these rows.
# Handlers are methods on ScriptedEngine taking (run, match) and returning the reply text.
_TIME = r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)?"
INTENTS: list[Intent] = [
    Intent(
        "reminder-in",
        _rx(r"^\s*remind me in\s+(?P<n>\d+(?:\.\d+)?)\s*(?P<unit>seconds?|secs?|minutes?|mins?|hours?|hrs?)\s+(?:to\s+)?(?P<text>.+?)\s*$"),
        "remind me in 2 minutes to stretch",
        "_remind_in",
    ),
    Intent(
        "reminder-at",
        _rx(r"^\s*remind me at\s+" + _TIME + r"\s+(?:to\s+)?(?P<text>.+?)\s*$"),
        "remind me at 18:30 to call mom",
        "_remind_at",
    ),
    Intent(
        "repeat-every",
        _rx(r"^\s*every\s+(?P<n>\d+)\s*(?P<unit>minutes?|mins?|hours?|hrs?)\s+(?P<text>.+?)\s*$"),
        "every 5 minutes drink water",
        "_every",
    ),
    Intent(
        "repeat-daily",
        _rx(r"^\s*every day at\s+" + _TIME + r"\s+(?P<text>.+?)\s*$"),
        "every day at 9:00 check my calendar",
        "_daily",
    ),
    Intent(
        "repeat-cron",
        _rx(r"^\s*cron\s+(?P<expr>[^|]+?)\s*\|\s*(?P<text>.+?)\s*$"),
        "cron 0 9 * * 1-5 | standup notes",
        "_cron",
    ),
    Intent("list-timers", _rx(r"^\s*(?:list|show)\s+(?:my\s+)?timers\s*$"), "list my timers", "_list_timers"),
    Intent("cancel-timer", _rx(r"^\s*cancel\s+timer\s+#?(?P<id>\d+)\s*$"), "cancel timer 3", "_cancel_timer"),
    Intent(
        "heads-up",
        _rx(r"^\s*(?:tell me later|in a moment,? say)\s*[:,]?\s+(?P<text>.+?)\s*$"),
        "tell me later <text>  (or: in a moment say <text>)",
        "_heads_up",
    ),
]

def _clock(m: re.Match) -> tuple[int, int] | None:
    """Hour and minute from a regex match that used _TIME, handling am/pm. None if out of range."""
    hour, minute, ap = int(m["h"]), int(m["m"] or 0), (m["ap"] or "").lower()
    if ap == "pm" and hour < 12:
        hour += 12
    elif ap == "am" and hour == 12:
        hour = 0
    return (hour, minute) if hour < 24 and minute < 60 else None


MESSAGES_MARKER = "[New message(s)]"
SEVERAL_HEADER = "The person sent several messages; answer them together:"


def extract_messages(prompt: str) -> list[str]:
    """Pull the person's own words out of the turn prompt the worker built (see memory.py).

    A plain prompt (e.g. `aoh once "hello"`) is returned as-is. In a framed prompt the text
    follows the [New message(s)] marker, either as one message or as a bullet list.
    """
    text = prompt.split(MESSAGES_MARKER, 1)[1].strip() if MESSAGES_MARKER in prompt else prompt.strip()
    if text.startswith(SEVERAL_HEADER):
        lines = text[len(SEVERAL_HEADER) :].strip().splitlines()
        return [ln[2:].strip() if ln.startswith("- ") else ln.strip() for ln in lines if ln.strip()]
    return [text] if text else []


class _Run:
    """One turn in progress: runs tool calls through the gate and records what happened."""

    def __init__(self, engine: "ScriptedEngine", req: TurnRequest):
        self.engine = engine
        self.req = req
        self.tool_calls = 0
        self.last_output = ""

    async def emit(self, kind: str, **data: Any) -> None:
        await self.req.on_event(EngineEvent(kind, data))  # type: ignore[arg-type]

    async def call(self, tool: str, args: dict) -> tuple[bool, str]:
        """Gate, then run, one tool call. Returns (ran, output-or-denial-reason)."""
        harness = {t.name: t for t in self.req.tools}
        gate_name = harness_tool_name(tool) if tool in harness else tool
        self.tool_calls += 1
        await self.emit("tool_call", tool=gate_name, input=args)
        verdict: GateResult = await self.req.gate(gate_name, args)
        if not verdict.allow:
            await self.emit("tool_result", tool=gate_name, is_error=True, text=verdict.reason)
            self.last_output = verdict.reason
            return False, verdict.reason
        try:
            if tool in harness:
                out = await harness[tool].handler(args, self.req.tool_ctx)
            elif self.engine.executor is not None:
                out = await self.engine.executor(tool, args)
            else:
                out = f"(no executor configured; {tool} was allowed but not run)"
        except Exception as exc:  # a failing tool is reported to the "model", not fatal
            out = f"{tool} failed: {exc}"
            await self.emit("tool_result", tool=gate_name, is_error=True, text=out)
            self.last_output = out
            return False, out
        await self.emit("tool_result", tool=gate_name, is_error=False, text=out)
        self.last_output = out
        return True, out


class ScriptedEngine:
    name = "scripted"

    def __init__(
        self,
        script: list[Say | Call] | None = None,
        *,
        delay_ms: int = 0,
        executor: Executor | None = None,
    ):
        self.script = script
        self.delay_ms = delay_ms
        self.executor = executor

    async def run(self, req: TurnRequest) -> TurnResult:
        if self.delay_ms:
            await asyncio.sleep(self.delay_ms / 1000)  # keeps turns visible on the dashboard
        run = _Run(self, req)
        text = await (self._play_script(run) if self.script is not None else self._apply_rules(run))
        await run.emit("final", text=text)
        # Session ids are fake but stable: resuming keeps the id, a fresh turn mints a new one.
        session = req.session_id or f"scripted-{uuid.uuid4().hex[:6]}"
        return TurnResult(text=text, session_id=session, tool_calls=run.tool_calls)

    async def _play_script(self, run: _Run) -> str:
        said: list[str] = []
        for step in self.script or []:
            if isinstance(step, Say):
                said.append(step.text)
                await run.emit("text", text=step.text)
            else:
                await run.call(step.tool, step.args)
        return "\n".join(said) if said else run.last_output

    async def _apply_rules(self, run: _Run) -> str:
        ctx = run.req.tool_ctx
        if ctx.lane == "background":
            return await self._background(run)
        replies = []
        for message in extract_messages(run.req.prompt):
            for intent in INTENTS:
                if m := intent.pattern.search(message):
                    replies.append(await getattr(self, intent.handler)(run, m))
                    break
            else:
                replies.append(self._help(message, ctx.source, ctx.lane))
        return "\n\n".join(replies)

    async def _background(self, run: _Run) -> str:
        """A timer fired (or another background wake). The only way to reach the person is send_message."""
        ctx = run.req.tool_ctx
        task = run.req.prompt.split("Task:", 1)[1].strip() if "Task:" in run.req.prompt else run.req.prompt.strip()
        if ctx.source == "timer":
            await run.call("send_message", {"text": f"⏰ {task}"})
            return f"Timer fired; sent a reminder: {task}"
        return f"Woken by {ctx.source}; nothing to say."

    async def _tool_reply(self, run: _Run, tool: str, args: dict, ok: str) -> str:
        """Call a tool and word the reply. Tools report refusals ("Not set: ...") as plain text."""
        ran, out = await run.call(tool, args)
        if not ran:
            return f"I could not do that: {out}"
        if out.startswith("Not "):
            return out
        return ok.replace("{out}", out)  # not str.format: the person's text may contain braces

    async def _remind_in(self, run: _Run, m: re.Match) -> str:
        n, unit = float(m["n"]), m["unit"].lower()
        minutes = n / 60 if unit.startswith("sec") else n * 60 if unit.startswith(("hour", "hr")) else n
        return await self._tool_reply(
            run, "set_timer", {"prompt": m["text"], "in_minutes": minutes}, "⏰ Set {out}. I'll remind you to " + m["text"] + "."
        )

    async def _remind_at(self, run: _Run, m: re.Match) -> str:
        zone = run.req.tool_ctx.settings.zone
        hm = _clock(m)
        if hm is None:
            return "I could not read that time. Try 'remind me at 18:30 to ...'."
        when = datetime.now(zone).replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
        if when <= datetime.now(zone):
            when += timedelta(days=1)  # that time already passed today: mean tomorrow
        return await self._tool_reply(
            run, "set_timer", {"prompt": m["text"], "at": when.strftime("%Y-%m-%d %H:%M")},
            "⏰ Set {out}. I'll remind you to " + m["text"] + ".",
        )

    async def _every(self, run: _Run, m: re.Match) -> str:
        n, hours = int(m["n"]), m["unit"].lower().startswith(("hour", "hr"))
        if hours:
            cron = f"0 */{n} * * *" if n < 24 else "0 0 * * *"
        else:
            cron = f"*/{n} * * * *" if n < 60 else f"0 */{n // 60} * * *"
        return await self._tool_reply(
            run, "schedule", {"cron": cron, "prompt": m["text"]}, "🔁 Scheduled: {out}. Each time I'll tell you: " + m["text"]
        )

    async def _daily(self, run: _Run, m: re.Match) -> str:
        hm = _clock(m)
        if hm is None:
            return "I could not read that time. Try 'every day at 9:00 ...'."
        return await self._tool_reply(
            run, "schedule", {"cron": f"{hm[1]} {hm[0]} * * *", "prompt": m["text"]}, "🔁 Scheduled: {out}."
        )

    async def _cron(self, run: _Run, m: re.Match) -> str:
        return await self._tool_reply(run, "schedule", {"cron": m["expr"], "prompt": m["text"]}, "🔁 Scheduled: {out}.")

    async def _list_timers(self, run: _Run, m: re.Match) -> str:
        return await self._tool_reply(run, "list_timers", {}, "Your timers:\n{out}")

    async def _cancel_timer(self, run: _Run, m: re.Match) -> str:
        return await self._tool_reply(run, "cancel_timer", {"timer_id": int(m["id"])}, "{out}")

    async def _heads_up(self, run: _Run, m: re.Match) -> str:
        """Send a message now through the send_message tool; the final reply then confirms it."""
        ran, out = await run.call("send_message", {"text": m["text"]})
        if not ran:
            return f"I could not send that: {out}"
        return f"📨 Heads-up sent with send_message ({out}): {m['text']}"

    def _help(self, message: str, source: str, lane: str) -> str:
        lines = [f'You said: "{message}"', f"(woken by {source}, {lane} lane)", ""]
        if INTENTS:
            lines.append("Things I understand:")
            lines += [f"  - {i.example}" for i in INTENTS]
        else:
            lines.append("I am the free rule-based engine, and I do not know any phrases yet.")
        return "\n".join(lines)
