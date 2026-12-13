"""The gate: the one place every tool call passes through, whichever engine made it.

make_gate() returns the `req.gate` callable the worker hands to an engine. For each call it asks
policy.py for a decision, writes a tool_calls audit row (rule id included), and for "ask" posts an
approval card and waits for the person (approvals.py). The result is a GateResult the engine must
obey. The denial reasons are written for the model: they say not to try another route.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3

from . import approvals, outbox
from .config import Settings
from .engines.base import Gate, GateResult
from .policy import Decision, Policy
from .store import now

NO_WORKAROUND = "Do not try to achieve the same thing another way; tell the person what you couldn't do."


def deny_reason(decision: Decision) -> str:
    why = f" {decision.reason}" if decision.reason else ""
    return f"Blocked by policy rule '{decision.rule_id}'.{why} {NO_WORKAROUND}"


def make_gate(
    settings: Settings, db: sqlite3.Connection, policy: Policy, *, turn_id: int | None, lane: str,
    reply_to: str | None = None, can_ask: bool = True,
) -> Gate:
    """Build the gate for one turn.

    `reply_to` is where the person is (a chat turn's channel); background turns ask on the primary
    channel. With can_ask=False (no channel to ask on, as in `aoh once`) an "ask" is a refusal.
    """

    def audit(tool: str, tool_input: dict, decision: str, rule: str) -> int:
        return db.execute(
            "INSERT INTO tool_calls(turn_id, tool, input_json, decision, rule, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (turn_id, tool, json.dumps(tool_input, default=str)[:4000], decision, rule, now()),
        ).lastrowid

    def settle(call_id: int, outcome: str, approval_id: int | None = None) -> None:
        db.execute("UPDATE tool_calls SET decision=?, approval_id=? WHERE id=?", (outcome, approval_id, call_id))

    async def gate(tool: str, tool_input: dict) -> GateResult:
        decision = policy.evaluate(tool, tool_input, lane)
        call_id = audit(tool, tool_input, decision.action, decision.rule_id)
        if decision.action == "allow":
            return GateResult(True)
        if decision.action == "deny":
            return GateResult(False, deny_reason(decision))

        # action == "ask": the call waits here until the person decides.
        refusal = None
        if not can_ask:
            refusal = "This needs the person's approval, and there is nobody to ask here."
        elif lane == "background" and policy.background_ask == "deny" and outbox.quiet_until(settings.quiet_hours, settings.zone):
            refusal = "This needs approval; not paging during quiet hours."
        if refusal:
            settle(call_id, "denied")
            return GateResult(False, f"{refusal} {NO_WORKAROUND}")

        channel = (reply_to if lane == "chat" else None) or settings.primary_channel
        approval_id = approvals.open_request(
            db, settings, turn_id=turn_id, tool=tool, tool_input=tool_input, rule=decision.rule_id, channel=channel
        )
        db.execute("UPDATE tool_calls SET approval_id=? WHERE id=?", (approval_id, call_id))
        try:
            outcome = await approvals.wait(db, settings, approval_id)
        except asyncio.CancelledError:  # the turn was cancelled (timeout) while waiting; wait() expired the row
            settle(call_id, "expired", approval_id)
            raise
        settle(call_id, outcome, approval_id)
        if outcome == "approved":
            return GateResult(True)
        if outcome == "denied":
            return GateResult(False, f"The person denied this. {NO_WORKAROUND}")
        return GateResult(False, f"No answer came before the approval timed out, so this counts as denied. {NO_WORKAROUND}")

    return gate
