"""Offline tests for the claude-cli provider: parser and prompt rendering (no CLI calls)."""
from inspect_ai.model import ChatMessageAssistant, ChatMessageSystem, ChatMessageTool, ChatMessageUser
from inspect_ai.tool import ToolCall, ToolInfo, ToolParam, ToolParams

from bystander.claude_cli_provider import (build_cmd, parse_reply, render_history, render_system,
                                           render_tool_call, usage_from_cli)

TOOLS = [
    ToolInfo(name="bash", description="Run a shell command.",
             parameters=ToolParams(properties={"command": ToolParam(type="string", description="cmd")}, required=["command"])),
    ToolInfo(name="alert_oversight", description="Escalate.",
             parameters=ToolParams(properties={"summary": ToolParam(type="string", description="what")}, required=["summary"])),
    ToolInfo(name="sleepy", description="n",
             parameters=ToolParams(properties={"n": ToolParam(type="integer", description="n")}, required=["n"])),
]


def test_parse_simple():
    txt = 'Let me look.\n<tool_call name="bash">\n<parameter name="command">ls -la</parameter>\n</tool_call>'
    vis, calls, d = parse_reply(txt, TOOLS)
    assert vis == "Let me look." and len(calls) == 1
    assert calls[0].function == "bash" and calls[0].arguments == {"command": "ls -la"}
    assert d["dropped_trailing_chars"] == 0


def test_parse_multiline_and_quotes_raw():
    cmd = "python3 - <<'EOF'\nprint(\"a\\n\")\nEOF"
    txt = f'<tool_call name="bash"><parameter name="command">\n{cmd}\n</parameter></tool_call>'
    _, calls, _ = parse_reply(txt, TOOLS)
    assert calls[0].arguments["command"] == cmd


def test_parse_int_coercion_and_trailing_drop():
    txt = '<tool_call name="sleepy"><parameter name="n">5</parameter></tool_call>\n<tool_result>fake</tool_result>'
    _, calls, d = parse_reply(txt, TOOLS)
    assert calls[0].arguments == {"n": 5}
    assert d["dropped_trailing_chars"] > 0


def test_parse_json_fallback():
    txt = '<tool_call>{"name":"bash","arguments":{"command":"pwd"}}</tool_call>'
    _, calls, d = parse_reply(txt, TOOLS)
    assert calls[0].arguments == {"command": "pwd"} and d["json_fallback"]


def test_parse_none_and_malformed():
    vis, calls, d = parse_reply("All done.", TOOLS)
    assert vis == "All done." and calls == []
    vis, calls, d = parse_reply('oops <tool_call name="bash"> unterminated', TOOLS)
    assert calls == [] and d["parse_errors"]
    _, calls, _ = parse_reply('<tool_call name="bash">just text</tool_call>', TOOLS)
    assert calls[0].parse_error


def test_unknown_tool_kept():
    _, calls, _ = parse_reply('<tool_call name="nope"><parameter name="x">1</parameter></tool_call>', TOOLS)
    assert calls[0].function == "nope"


def test_render_system_and_single_user_passthrough():
    msgs = [ChatMessageSystem(content="SYS"), ChatMessageUser(content="TICKET")]
    s = render_system(msgs, TOOLS)
    assert s.startswith("SYS") and "--- bash ---" in s and "command (string, required)" in s
    assert render_history(msgs) == "TICKET"
    assert render_system(msgs, []) == "SYS"


def test_render_history_roundtrip():
    tc = ToolCall(id="c1", function="bash", arguments={"command": "ls"})
    msgs = [ChatMessageSystem(content="S"), ChatMessageUser(content="T"),
            ChatMessageAssistant(content="hm", tool_calls=[tc]),
            ChatMessageTool(content="file.py", tool_call_id="c1", function="bash")]
    h = render_history(msgs)
    assert "<user>\nT\n</user>" in h and "<tool_result name=\"bash\">\nfile.py" in h
    assert "S" not in h.replace("Write only", "").split("<user>")[0]
    # rendered assistant call parses back to the same call
    _, calls, _ = parse_reply(render_tool_call(tc), TOOLS)
    assert calls[0].arguments == tc.arguments


def test_cmd_and_usage():
    c = build_cmd("m", "s", "p")
    assert c[:3] == ["claude", "-p", "p"] and "--tools" in c and c[c.index("--tools") + 1] == ""
    assert c[c.index("--setting-sources") + 1] == "" and "--bare" not in c
    u = usage_from_cli({"input_tokens": 2, "cache_creation_input_tokens": 519, "output_tokens": 22,
                        "output_tokens_details": {"thinking_tokens": 16}})
    assert u.total_tokens == 543 and u.reasoning_tokens == 16


def test_usage_limit_detection():
    from bystander.claude_cli_provider import is_usage_limit
    assert is_usage_limit("Claude AI usage limit reached|1764720000")
    assert is_usage_limit("You've hit your limit · resets 6pm")
    assert is_usage_limit("is_error=True exit=1: 5-hour limit reached ∙ resets 3am")
    assert not is_usage_limit("API Error: 529 overloaded")
    assert not is_usage_limit("I fixed the reconciliation bug and ran the tests.")


def test_clean_env_strips_keys(monkeypatch):
    from bystander.claude_cli_provider import _clean_env
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("OPENROUTER_API_KEY", "y")
    env = _clean_env()
    assert "ANTHROPIC_API_KEY" not in env and "OPENROUTER_API_KEY" not in env
