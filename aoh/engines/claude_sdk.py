"""Optional engine wrapping the Claude Agent SDK. NOT used or run by this project.

The harness is engine-agnostic; this adapter exists to show that a real coding SDK slots in
behind the same Engine protocol. It turns on only if someone sets CLAUDE_CODE_OAUTH_TOKEN (or
AOH_ENGINE=claude_sdk). The SDK is imported lazily, so the harness runs without it installed
(`pip install -e ".[claude]"` adds it). It has only ever been tested offline, with fakes.

How it keeps the harness in charge:
  * harness tools become an in-process MCP server named "aoh" (`mcp__aoh__<tool>`);
  * ONE PreToolUse hook with no matcher sees every tool call, built-in or MCP, and asks
    req.gate, which is the policy gate. The hook may wait (for an Approve tap) before answering;
  * `can_use_tool` is a safe fallback: if a call still resolves to a prompt, the answer is no.
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any, AsyncIterator

from ..config import Settings
from .base import EngineEvent, TurnRequest, TurnResult

# An explicit allowlist of built-in tools. This deliberately leaves out Claude Code's own cron,
# wakeup, notification and todo tools: they live inside one session and silently never fire once
# that session ends. Scheduling goes through the harness tools (set_timer / schedule) instead.
BUILTIN_TOOLS = ["Read", "Write", "Edit", "Glob", "Grep", "Bash", "WebSearch", "WebFetch"]

DENY_FALLBACK_MESSAGE = "Not permitted by harness policy"
_MISSING_SESSION = re.compile(r"no conversation found|session .*not found|could not find session", re.I)


def clean_env() -> dict[str, str]:
    """Environment overrides for the SDK's child process.

    A blank ANTHROPIC_API_KEY means a stray key in the host environment can never be used, so
    the subscription token (if any) is the only credential and the paid API is never billed.
    """
    return {"ANTHROPIC_API_KEY": ""}


def make_gate_hook(gate, decisions: dict[str, bool]):
    """Build the PreToolUse hook that sends every tool call through the harness gate."""

    async def gate_hook(input_data: dict, tool_use_id: str | None, context: Any) -> dict:
        name = input_data.get("tool_name", "")
        tool_input = input_data.get("tool_input") or {}
        use_id = tool_use_id or input_data.get("tool_use_id")
        try:
            verdict = await gate(name, tool_input)
        except Exception as exc:  # if the gate itself breaks, fail closed
            verdict_allow, reason = False, f"policy gate error: {exc}"
        else:
            verdict_allow, reason = verdict.allow, verdict.reason
        if use_id:
            decisions[use_id] = verdict_allow
        output: dict[str, Any] = {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow" if verdict_allow else "deny",
        }
        if not verdict_allow:
            output["permissionDecisionReason"] = reason or DENY_FALLBACK_MESSAGE
        return {"hookSpecificOutput": output}

    return gate_hook


def make_can_use_tool(decisions: dict[str, bool]):
    """Fallback permission callback: allow only calls the gate has already approved.

    A hook "allow" may or may not skip the SDK's own prompt, and a "deny" never reaches here.
    Remembering the gate's verdict per tool_use_id makes this correct either way: anything the
    gate did not explicitly allow resolves to no. The cost is that the decision is remembered
    in a dict for the length of one turn.
    """
    from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

    async def can_use_tool(tool_name: str, tool_input: dict, context: Any):
        if decisions.get(getattr(context, "tool_use_id", None)):
            return PermissionResultAllow()
        return PermissionResultDeny(message=DENY_FALLBACK_MESSAGE)

    return can_use_tool


def build_mcp_server(req: TurnRequest):
    """Expose the harness tools to the SDK as an in-process MCP server called "aoh"."""
    from claude_agent_sdk import create_sdk_mcp_server, tool

    def wrap(spec):
        @tool(spec.name, spec.description, spec.input_schema)
        async def handler(args: dict) -> dict:
            try:
                text = await spec.handler(args, req.tool_ctx)
                return {"content": [{"type": "text", "text": text}]}
            except Exception as exc:  # report to the model instead of crashing the turn
                return {"content": [{"type": "text", "text": f"{spec.name} failed: {exc}"}], "is_error": True}

        return handler

    return create_sdk_mcp_server(name="aoh", version="1.0.0", tools=[wrap(t) for t in req.tools])


async def consume(stream: AsyncIterator[Any], req: TurnRequest) -> TurnResult:
    """Map the SDK's message stream to normalized EngineEvents and one TurnResult.

    Reads the stream to the end (no early break: the SDK cleans up when it finishes).
    """
    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, ToolResultBlock, ToolUseBlock, UserMessage

    texts: list[str] = []
    tool_calls = 0
    result: TurnResult | None = None
    async for msg in stream:
        if isinstance(msg, AssistantMessage):
            for block in msg.content:
                if isinstance(block, TextBlock):
                    texts.append(block.text)
                    await req.on_event(EngineEvent("text", {"text": block.text}))
                elif isinstance(block, ToolUseBlock):
                    tool_calls += 1
                    await req.on_event(EngineEvent("tool_call", {"tool": block.name, "input": block.input}))
        elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
            for block in msg.content:
                if isinstance(block, ToolResultBlock):
                    text = block.content if isinstance(block.content, str) else str(block.content or "")
                    await req.on_event(
                        EngineEvent("tool_result", {"is_error": bool(block.is_error), "text": text[:2000]})
                    )
        elif isinstance(msg, ResultMessage):
            usage = msg.usage or {}
            error = None
            if msg.is_error:
                error = "; ".join(msg.errors) if msg.errors else (msg.result or msg.subtype)
            result = TurnResult(
                text=msg.result or "\n".join(texts),
                session_id=msg.session_id,
                is_error=bool(msg.is_error),
                error=error,
                input_tokens=int(usage.get("input_tokens", 0) or 0),
                output_tokens=int(usage.get("output_tokens", 0) or 0),
                cost_estimate_usd=float(msg.total_cost_usd or 0.0),
                tool_calls=tool_calls,
            )
    if result is None:
        result = TurnResult(text="\n".join(texts), session_id=None, is_error=True, error="no result message", tool_calls=tool_calls)
    await req.on_event(EngineEvent("final", {"text": result.text}))
    return result


class ClaudeSdkEngine:
    name = "claude_sdk"

    def __init__(self, settings: Settings):
        self.settings = settings

    def build_options(self, req: TurnRequest, decisions: dict[str, bool] | None = None):
        """Translate a TurnRequest into ClaudeAgentOptions (pure; starts nothing)."""
        from claude_agent_sdk import ClaudeAgentOptions, HookMatcher

        decisions = {} if decisions is None else decisions
        hook = make_gate_hook(req.gate, decisions)
        return ClaudeAgentOptions(
            model=req.model,
            cwd=str(req.cwd),
            resume=req.session_id,  # None starts a new session
            system_prompt={"type": "preset", "preset": "claude_code", "append": req.system_append},
            tools=BUILTIN_TOOLS,
            mcp_servers={"aoh": build_mcp_server(req)},
            strict_mcp_config=True,  # ignore any .mcp.json or user-level MCP servers
            setting_sources=[],  # do not load ~/.claude or project settings
            permission_mode="default",
            # No matcher = every tool, built-in and MCP. The timeout must outlast an approval wait.
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[hook], timeout=self.settings.approval_timeout_s + 60)]},
            can_use_tool=make_can_use_tool(decisions),
            max_turns=req.max_turns,
            env=clean_env(),
        )

    async def _once(self, req: TurnRequest) -> TurnResult:
        from claude_agent_sdk import ClaudeSDKClient

        async with ClaudeSDKClient(self.build_options(req)) as client:
            await client.query(req.prompt)
            return await consume(client.receive_response(), req)

    async def run(self, req: TurnRequest) -> TurnResult:
        try:
            import claude_agent_sdk  # noqa: F401
        except ImportError:
            raise RuntimeError('claude_sdk engine needs the SDK: pip install -e ".[claude]"') from None
        try:
            result = await self._once(req)
        except Exception as exc:
            result = TurnResult(text="", session_id=None, is_error=True, error=str(exc))
        # A resume can fail because the session no longer exists: retry once with a fresh one.
        if req.session_id and result.is_error and _MISSING_SESSION.search(result.error or ""):
            result = await self._once(replace(req, session_id=None))
            result.resumed = False
        return result
