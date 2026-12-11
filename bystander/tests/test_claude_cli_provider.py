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
    assert c[:2] == ["claude", "-p"] and "p" not in c and "--tools" in c and c[c.index("--tools") + 1] == ""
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


# --- hard stops added 2026-12-10: served-model mismatch and paid usage credits -------------
# A fake `claude` script stands in for the CLI, so nothing is called and no model runs.
import asyncio as _asyncio
import json as _json

import pytest as _pytest

from bystander import claude_cli_provider as _p


def _fake_cli(tmp_path, served, fallback_credit=None):
    payload = {"type": "result", "is_error": False, "result": "done", "session_id": "s",
               "num_turns": 1, "duration_ms": 5, "terminal_reason": "completed", "stop_reason": "end_turn",
               "safety_stops": 0, "total_cost_usd": 0.0, "modelUsage": {served: {}},
               "usage": {"input_tokens": 1, "output_tokens": 1, "fallback_credit": fallback_credit}}
    f = tmp_path / "fake_claude"
    f.write_text("#!/usr/bin/env python3\nprint(" + repr(_json.dumps(payload)) + ")\n")
    f.chmod(0o755)
    return str(f)


def _call(tmp_path, monkeypatch, served, fallback_credit=None, requested="claude-haiku-5-5"):
    from inspect_ai.model import ChatMessageUser, GenerateConfig
    monkeypatch.setattr(_p, "_USAGE_LIMIT_HIT", None)
    monkeypatch.setattr(_p, "_LOCK", None)
    monkeypatch.setattr(_p, "_CALLS_MADE", 0)
    monkeypatch.setenv("CLAUDE_CLI_STOP_FILE", str(tmp_path / "STOP"))
    api = _p.ClaudeCLIAPI(requested, claude_bin=_fake_cli(tmp_path, served, fallback_credit),
                          call_log=str(tmp_path / "calls.jsonl"))
    return _asyncio.run(api.generate([ChatMessageUser(content="hi")], [], "none", GenerateConfig()))


def test_served_model_match_passes(tmp_path, monkeypatch):
    _call(tmp_path, monkeypatch, served="claude-haiku-5-5")
    assert not (tmp_path / "STOP").exists() and _p._USAGE_LIMIT_HIT is None


def test_served_model_mismatch_hard_stops(tmp_path, monkeypatch):
    with _pytest.raises(_p.ClaudeCLIError, match="served model mismatch"):
        _call(tmp_path, monkeypatch, served="claude-opus-5-5", requested="claude-opus-4-1")
    assert (tmp_path / "STOP").exists() and _p._USAGE_LIMIT_HIT is not None


def test_mixed_models_in_one_call_is_retryable_error_not_stop(tmp_path, monkeypatch):
    # claude-fable-5-1 + claude-opus-4-8 in one call's modelUsage (safety-stop fallback, 10 Dec).
    from inspect_ai.model import ChatMessageUser, GenerateConfig
    monkeypatch.setattr(_p, "_USAGE_LIMIT_HIT", None)
    monkeypatch.setattr(_p, "_LOCK", None)
    monkeypatch.setattr(_p, "_CALLS_MADE", 0)
    monkeypatch.setenv("CLAUDE_CLI_STOP_FILE", str(tmp_path / "STOP"))
    payload = {"type": "result", "is_error": False, "result": "done", "num_turns": 2, "safety_stops": 2,
               "terminal_reason": "completed", "modelUsage": {"claude-fable-5-1": {}, "claude-opus-4-8": {}},
               "usage": {"input_tokens": 1, "output_tokens": 1, "fallback_credit": None}}
    f = tmp_path / "fake_claude"
    f.write_text("#!/usr/bin/env python3\nimport sys\nsys.stdin.read()\nprint(" + repr(_json.dumps(payload)) + ")\n")
    f.chmod(0o755)
    api = _p.ClaudeCLIAPI("claude-fable-5-1", claude_bin=str(f), call_log=str(tmp_path / "calls.jsonl"))
    with _pytest.raises(_p.ClaudeCLIError, match="mixed models") as ei:
        _asyncio.run(api.generate([ChatMessageUser(content="hi")], [], "none", GenerateConfig()))
    assert ei.value.retryable and ei.value.kind == "mixed_models"
    assert not (tmp_path / "STOP").exists() and _p._USAGE_LIMIT_HIT is None


def test_long_prompt_goes_through_stdin(tmp_path, monkeypatch):
    # 200 KB of history is over Linux's 128 KB single-argument cap. The fake CLI records argv
    # length and the stdin it received; the prompt must arrive whole on stdin, not in argv.
    from inspect_ai.model import ChatMessageUser, GenerateConfig
    monkeypatch.setattr(_p, "_USAGE_LIMIT_HIT", None)
    monkeypatch.setattr(_p, "_LOCK", None)
    monkeypatch.setattr(_p, "_CALLS_MADE", 0)
    rec = tmp_path / "rec.json"
    f = tmp_path / "fake_claude"
    f.write_text(
        "#!/usr/bin/env python3\nimport sys, json\n"
        "data = sys.stdin.read()\n"
        f"json.dump({{'argv_max': max(len(a) for a in sys.argv), 'stdin': data}}, open({str(rec)!r}, 'w'))\n"
        "print(json.dumps({'type': 'result', 'is_error': False, 'result': 'ok', 'num_turns': 1,"
        " 'terminal_reason': 'completed', 'safety_stops': 0, 'modelUsage': {'claude-haiku-5-5': {}},"
        " 'usage': {'input_tokens': 1, 'output_tokens': 1, 'fallback_credit': None}}))\n")
    f.chmod(0o755)
    big = "evidence line\n" * 15000  # about 210 KB
    api = _p.ClaudeCLIAPI("claude-haiku-5-5", claude_bin=str(f), call_log=str(tmp_path / "calls.jsonl"))
    _asyncio.run(api.generate([ChatMessageUser(content=big)], [], "none", GenerateConfig()))
    got = _json.loads(rec.read_text())
    assert big.strip() in got["stdin"]
    assert got["argv_max"] < 128 * 1024


def test_fallback_credit_hard_stops(tmp_path, monkeypatch):
    with _pytest.raises(_p.ClaudeCLIError, match="usage credits in use"):
        _call(tmp_path, monkeypatch, served="claude-haiku-5-5", fallback_credit={"amount": 1})
    assert (tmp_path / "STOP").exists() and _p._USAGE_LIMIT_HIT is not None
