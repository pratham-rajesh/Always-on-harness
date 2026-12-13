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
INTENTS: list[Intent] = [
    Intent(
        "heads-up",
        _rx(r"^\s*(?:tell me later|in a moment,? say)\s*[:,]?\s+(?P<text>.+?)\s*$"),
        "tell me later <text>  (or: in a moment say <text>)",
        "_heads_up",
    ),
]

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
        replies = []
        for message in extract_messages(run.req.prompt):
            for intent in INTENTS:
                if m := intent.pattern.search(message):
                    replies.append(await getattr(self, intent.handler)(run, m))
                    break
            else:
                replies.append(self._help(message, ctx.source, ctx.lane))
        return "\n\n".join(replies)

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
