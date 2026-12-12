"""Engine tests: the scripted engine (script and rules modes), engine selection, and the
Claude adapter exercised offline only. Nothing here contacts a model."""

import pytest

from aoh.config import load_settings
from aoh.engines import get_engine
from aoh.engines.base import GateResult, TurnRequest
from aoh.engines.scripted import INTENTS, Call, Say, ScriptedEngine, extract_messages
from aoh.tools import ToolContext, ToolSpec


def make_settings(tmp_path, **env):
    return load_settings({"AOH_DATA_DIR": str(tmp_path / "d"), "AOH_WORKSPACE": str(tmp_path / "w"), **env})


def make_request(tmp_path, prompt="hello", *, tools=(), gate=None, events=None, session_id=None, source="cli", lane="chat"):
    settings = make_settings(tmp_path)

    async def allow(tool, tool_input):
        return GateResult(True)

    async def sink(event):
        if events is not None:
            events.append(event)

    return TurnRequest(
        prompt=prompt, system_append="", session_id=session_id, model="sonnet", cwd=tmp_path,
        tools=list(tools), tool_ctx=ToolContext(settings=settings, source=source, lane=lane),
        gate=gate or allow, on_event=sink,
    )


def echo_tool():
    async def handler(args, ctx):
        return f"echo:{args.get('text')}"

    return ToolSpec("echo", "Echo text back.", {"type": "object", "properties": {"text": {"type": "string"}}}, handler)


# --- scripted engine -------------------------------------------------------

def test_extract_messages_plain_single_and_batched():
    assert extract_messages("hello") == ["hello"]
    assert extract_messages("[Wake] x\n[New message(s)]\nhi there") == ["hi there"]
    batched = "[New message(s)]\nThe person sent several messages; answer them together:\n- a\n- b"
    assert extract_messages(batched) == ["a", "b"]


async def test_help_reply_echoes_the_message_and_wake_reason(tmp_path):
    result = await ScriptedEngine().run(make_request(tmp_path, "hello", source="telegram"))
    assert 'You said: "hello"' in result.text and "telegram, chat lane" in result.text
    assert result.session_id.startswith("scripted-") and not result.is_error


async def test_batched_messages_are_each_answered(tmp_path):
    prompt = "[New message(s)]\nThe person sent several messages; answer them together:\n- one\n- two"
    text = (await ScriptedEngine().run(make_request(tmp_path, prompt))).text
    assert 'You said: "one"' in text and 'You said: "two"' in text


async def test_resumed_session_keeps_its_id(tmp_path):
    result = await ScriptedEngine().run(make_request(tmp_path, session_id="scripted-abc123"))
    assert result.session_id == "scripted-abc123"


async def test_script_runs_harness_tool_through_gate_under_mcp_name(tmp_path):
    seen, events = [], []

    async def gate(tool, tool_input):
        seen.append(tool)
        return GateResult(True)

    engine = ScriptedEngine([Call("echo", {"text": "hi"}), Say("done")])
    result = await engine.run(make_request(tmp_path, tools=[echo_tool()], gate=gate, events=events))
    assert seen == ["mcp__aoh__echo"] and result.text == "done" and result.tool_calls == 1
    kinds = [e.kind for e in events]
    assert kinds == ["tool_call", "tool_result", "text", "final"]
    assert events[1].data["text"] == "echo:hi"


async def test_denied_call_is_not_run_and_reason_comes_back(tmp_path):
    ran = []

    async def executor(tool, args):
        ran.append(tool)
        return "ran"

    async def deny(tool, tool_input):
        return GateResult(False, "nope")

    events = []
    engine = ScriptedEngine([Call("Bash", {"command": "ls"})], executor=executor)
    result = await engine.run(make_request(tmp_path, gate=deny, events=events))
    assert ran == [] and result.text == "nope"
    assert events[1].data == {"tool": "Bash", "is_error": True, "text": "nope"}


async def test_allowed_builtin_goes_to_the_executor(tmp_path):
    async def executor(tool, args):
        return f"{tool}:{args['command']}"

    engine = ScriptedEngine([Call("Bash", {"command": "ls"})], executor=executor)
    assert (await engine.run(make_request(tmp_path))).text == "Bash:ls"


async def test_a_failing_tool_is_reported_not_raised(tmp_path):
    async def boom(args, ctx):
        raise ValueError("bad")

    tool = ToolSpec("boom", "x", {"type": "object"}, boom)
    result = await ScriptedEngine([Call("boom")]).run(make_request(tmp_path, tools=[tool]))
    assert "boom failed: bad" in result.text and not result.is_error


def test_intent_table_is_well_formed():
    assert all(i.example and hasattr(ScriptedEngine, i.handler) for i in INTENTS)


# --- engine selection ($0) --------------------------------------------------

def test_auto_picks_scripted_without_a_token(tmp_path):
    assert get_engine(make_settings(tmp_path)).name == "scripted"


def test_explicit_scripted_wins_over_a_token(tmp_path):
    s = make_settings(tmp_path, AOH_ENGINE="scripted", CLAUDE_CODE_OAUTH_TOKEN="t")
    assert get_engine(s).name == "scripted"


def test_auto_with_a_token_selects_claude_without_starting_it(tmp_path):
    s = make_settings(tmp_path, CLAUDE_CODE_OAUTH_TOKEN="t")
    assert get_engine(s).name == "claude_sdk"  # constructing it must not touch the SDK or network


# --- claude adapter, offline -------------------------------------------------

sdk = pytest.importorskip("claude_agent_sdk")
from aoh.engines import claude_sdk as adapter  # noqa: E402


def test_build_options_sets_the_isolation_and_gate_fields(tmp_path):
    req = make_request(tmp_path, session_id="sess-1", tools=[echo_tool()])
    req.system_append = "PERSONA"
    opts = adapter.ClaudeSdkEngine(make_settings(tmp_path)).build_options(req)
    assert opts.model == "sonnet" and opts.resume == "sess-1" and opts.cwd == str(tmp_path)
    assert opts.tools == adapter.BUILTIN_TOOLS
    assert not {"CronCreate", "ScheduleWakeup", "PushNotification"} & set(opts.tools)
    assert opts.strict_mcp_config is True and opts.setting_sources == []
    assert opts.system_prompt == {"type": "preset", "preset": "claude_code", "append": "PERSONA"}
    assert opts.env == {"ANTHROPIC_API_KEY": ""} and opts.permission_mode == "default"
    assert "aoh" in opts.mcp_servers and opts.can_use_tool is not None
    (matcher,) = opts.hooks["PreToolUse"]
    assert matcher.matcher is None and matcher.timeout > 300  # outlasts the approval wait


async def test_gate_hook_maps_decisions_to_hook_output():
    async def gate(tool, tool_input):
        return GateResult(tool == "Read", "denied by test")

    decisions = {}
    hook = adapter.make_gate_hook(gate, decisions)
    allow = await hook({"tool_name": "Read", "tool_input": {}}, "t1", None)
    deny = await hook({"tool_name": "Bash", "tool_input": {}}, "t2", None)
    assert allow == {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}
    assert deny["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert deny["hookSpecificOutput"]["permissionDecisionReason"] == "denied by test"
    assert decisions == {"t1": True, "t2": False}


async def test_gate_hook_fails_closed_when_the_gate_raises():
    async def gate(tool, tool_input):
        raise RuntimeError("db down")

    out = await adapter.make_gate_hook(gate, {})({"tool_name": "Bash", "tool_input": {}}, "t", None)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


async def test_can_use_tool_allows_only_what_the_gate_allowed():
    can_use = adapter.make_can_use_tool({"ok": True, "no": False})
    ctx = lambda i: sdk.ToolPermissionContext(tool_use_id=i)  # noqa: E731
    assert isinstance(await can_use("Bash", {}, ctx("ok")), sdk.PermissionResultAllow)
    assert isinstance(await can_use("Bash", {}, ctx("no")), sdk.PermissionResultDeny)
    assert isinstance(await can_use("Bash", {}, ctx("unknown")), sdk.PermissionResultDeny)


async def test_fake_message_stream_maps_to_events_and_result(tmp_path):
    events = []
    req = make_request(tmp_path, events=events)

    async def stream():
        yield sdk.AssistantMessage(
            content=[sdk.TextBlock("working"), sdk.ToolUseBlock("u1", "mcp__aoh__echo", {"text": "x"})], model="m"
        )
        yield sdk.UserMessage(content=[sdk.ToolResultBlock("u1", "echo:x")])
        yield sdk.ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=2,
            session_id="sess-9", total_cost_usd=0.01, usage={"input_tokens": 10, "output_tokens": 5}, result="all done",
        )

    result = await adapter.consume(stream(), req)
    assert (result.text, result.session_id, result.tool_calls) == ("all done", "sess-9", 1)
    assert (result.input_tokens, result.output_tokens, result.cost_estimate_usd) == (10, 5, 0.01)
    assert [e.kind for e in events] == ["text", "tool_call", "tool_result", "final"]


async def test_harness_tools_are_registered_on_the_aoh_server(tmp_path, monkeypatch):
    captured = {}
    real = sdk.create_sdk_mcp_server

    def spy(name, version="1.0.0", tools=None):
        captured.update(name=name, tools=tools)
        return real(name=name, version=version, tools=tools)

    monkeypatch.setattr(sdk, "create_sdk_mcp_server", spy)
    adapter.build_mcp_server(make_request(tmp_path, tools=[echo_tool()]))
    assert captured["name"] == "aoh"  # the CLI exposes its tools as mcp__aoh__<name>
    (registered,) = captured["tools"]
    assert registered.name == "echo"
    reply = await registered.handler({"text": "hi"})
    assert reply == {"content": [{"type": "text", "text": "echo:hi"}]}


async def test_run_retries_fresh_when_the_session_is_gone(tmp_path, monkeypatch):
    calls = []

    async def fake_once(self, req):
        calls.append(req.session_id)
        if req.session_id:
            return adapter.TurnResult(text="", session_id=None, is_error=True, error="No conversation found with session ID")
        return adapter.TurnResult(text="fresh", session_id="new")

    monkeypatch.setattr(adapter.ClaudeSdkEngine, "_once", fake_once)
    result = await adapter.ClaudeSdkEngine(make_settings(tmp_path)).run(make_request(tmp_path, session_id="old"))
    assert calls == ["old", None] and result.text == "fresh" and result.resumed is False
