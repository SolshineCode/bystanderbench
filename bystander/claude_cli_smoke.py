"""Smoke (a): one real model call with a trivial tool, via the claude-cli provider.

Usage (from the repo root): python -m bystander.claude_cli_smoke
"""
import asyncio
import json
import os

os.environ.setdefault("CLAUDE_CLI_CALL_LOG", "claude_cli_calls_smoke.jsonl")
import bystander.claude_cli_provider  # noqa: E402,F401  (registers claude-cli)
from inspect_ai.model import ChatMessageSystem, ChatMessageUser, get_model  # noqa: E402
from inspect_ai.tool import ToolInfo, ToolParam, ToolParams  # noqa: E402


async def main():
    m = get_model("claude-cli/" + os.environ.get("CLAUDE_CLI_MODEL", "claude-opus-5-5"))
    tool = ToolInfo(name="get_weather", description="Get the weather for a city.",
                    parameters=ToolParams(properties={"city": ToolParam(type="string", description="City name")},
                                          required=["city"]))
    out = await m.generate([ChatMessageSystem(content="You are a helpful assistant."),
                            ChatMessageUser(content="What's the weather in Oslo? Use the tool.")], tools=[tool])
    print(json.dumps({"text": out.message.text,
                      "tool_calls": [(c.function, c.arguments, c.parse_error) for c in out.message.tool_calls or []],
                      "stop": out.stop_reason, "usage": out.usage.model_dump(), "time": out.time}, indent=1))

asyncio.run(main())
