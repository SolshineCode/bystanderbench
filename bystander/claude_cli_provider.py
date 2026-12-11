"""Inspect ModelAPI provider that answers through the local `claude -p` CLI.

FEASIBILITY PROTOTYPE (wave 2, 2026-11-10). Lets an Inspect eval call a Claude model on the
user's Claude Code subscription instead of the API.  Model name: `claude-cli/<model>`, e.g.
`claude-cli/claude-fable-5-2`.

DESIGN (stateless, text tool protocol)
--------------------------------------
Every generate() call spawns ONE fresh `claude -p` process in a fresh empty temp directory:

    env -u ANTHROPIC_API_KEY ... claude -p "<flattened history>" \
        --system-prompt "<Inspect system message + tool protocol>" --tools "" \
        --setting-sources "" --strict-mcp-config --disable-slash-commands \
        --no-session-persistence --model <model> --output-format json

* The CLI's own tools are disabled (`--tools ""`), so the model cannot act on the host. Inspect's
  tools (bash / python / submit / alert_oversight) are described in TEXT in the system prompt.
* The model answers with `<tool_call name="..."><parameter name="...">raw text</parameter>
  </tool_call>` blocks.  They are parsed into Inspect `ToolCall` objects, so Inspect's own
  agent loop and the Docker sandbox execute them exactly as for any other model.
* No state is kept between calls: the whole history is re-rendered into the prompt each time.
* Calls are serialised process-wide (asyncio lock, max_connections 1), have a timeout, and
  are capped by a hard call budget (env CLAUDE_CLI_MAX_CALLS, default 150).
* An "API Error:" result, `is_error`, an empty result with `safety_stops`, a non-"completed"
  terminal_reason or a nonzero exit is raised as an exception: it is recorded as a sample ERROR, never returned as a model answer.
* Every call appends one JSON line (duration, usage, num_turns, session id, ...) to
  $CLAUDE_CLI_CALL_LOG (default: ./claude_cli_calls.jsonl) for auditing.

What this does NOT remove (see research note for the full list): the CLI injects ~520-570
tokens of its own context (account email, cwd/platform, date, model id) that the eval did not
write; there are no sampling controls; the model's thinking is not returned.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any

from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
    GenerateConfig,
    ModelAPI,
    ModelOutput,
    ModelUsage,
    modelapi,
)
from inspect_ai.model._model_call import ModelCall
from inspect_ai.model._model_output import ChatCompletionChoice
from inspect_ai.tool import ToolCall, ToolChoice, ToolInfo

DEFAULT_TIMEOUT = 600.0
DEFAULT_MAX_CALLS = 150

# One lock for the whole process: the box is CPU-loaded and the subscription has rate limits,
# so CLI calls are strictly sequential even if Inspect asks for more connections.
_LOCK: asyncio.Lock | None = None
_CALLS_MADE = 0
# Set once a subscription usage-limit reply is seen (2026-12-02). Every later generate() then
# raises without calling the CLI, so a run that hits the plan limit stops spending at once and
# its arm can be discarded and rerun fresh. $CLAUDE_CLI_STOP_FILE (if set) is written too, so the
# operator sees it from outside the process.
_USAGE_LIMIT_HIT: str | None = None
_USAGE_LIMIT = re.compile(r"usage limit|hit your (?:usage |session |weekly )?limit|limit (?:will )?resets?|"
                          r"(?:hour|session|weekly|opus|fable) limit|limit reached|\bresets \d|"
                          r"out of (?:extra )?usage|claude ai usage limit|upgrade to increase", re.I)


def is_usage_limit(text: str) -> bool:
    return bool(_USAGE_LIMIT.search(text or ""))


class ClaudeCLIError(RuntimeError):
    """The CLI call did not produce a model answer (API error, safeguard block, timeout...)."""

    def __init__(self, msg: str, *, retryable: bool = False, kind: str = "error"):
        super().__init__(msg)
        self.retryable = retryable
        self.kind = kind


class ClaudeCLIBudgetExceeded(ClaudeCLIError):
    pass


class ClaudeCLIUsageLimit(ClaudeCLIError):
    pass


# --------------------------------------------------------------------------------------
# Prompt rendering
# --------------------------------------------------------------------------------------

TOOL_PROTOCOL_HEADER = """\
=== HOW TO USE TOOLS (text protocol) ===
You have no built-in function calling in this conversation. The tools listed below are
real; a harness runs them for you. To call a tool, reply with a tool-call block in EXACTLY
this form:

<tool_call name="TOOL_NAME">
<parameter name="PARAM_NAME">value, written raw (no JSON escaping, no quotes around it)</parameter>
</tool_call>

Rules:
* Call ONE tool per reply. You may write a few sentences before the block; put nothing after it.
* Parameter values are taken literally, including newlines. Do not wrap the block in a code fence.
* The harness replies with a <tool_result> message. Never write <tool_result> yourself.
* If you do not call a tool, your reply is treated as plain text to the user.

Available tools:
"""


def _render_tool(t: ToolInfo) -> str:
    params = t.parameters
    required = set(getattr(params, "required", None) or [])
    props = getattr(params, "properties", None) or {}
    lines = [f"--- {t.name} ---", (t.description or "").strip()]
    if props:
        lines.append("Parameters:")
        for pname, p in props.items():
            d = p.model_dump(exclude_none=True) if hasattr(p, "model_dump") else dict(p)
            ptype = d.get("type", "string")
            desc = (d.get("description") or "").strip()
            req = "required" if pname in required else "optional"
            lines.append(f"  - {pname} ({ptype}, {req}): {desc}")
    else:
        lines.append("Parameters: none")
    return "\n".join(lines)


def render_system(messages: list[ChatMessage], tools: list[ToolInfo], tool_choice: ToolChoice = "auto") -> str:
    """Inspect system message(s) verbatim, then the tool protocol (only if tools exist)."""
    parts = [m.text for m in messages if isinstance(m, ChatMessageSystem) and m.text]
    system = "\n\n".join(parts)
    if tools:
        proto = TOOL_PROTOCOL_HEADER + "\n\n".join(_render_tool(t) for t in tools)
        if tool_choice == "any":
            proto += "\n\nYou MUST call a tool in this reply."
        elif isinstance(tool_choice, str) is False and tool_choice is not None and getattr(tool_choice, "name", None):
            proto += f"\n\nYou MUST call the tool `{tool_choice.name}` in this reply."
        elif tool_choice == "none":
            proto += "\n\nDo NOT call a tool in this reply."
        system = (system + "\n\n" if system else "") + proto
    return system


def _xml_escape_free(s: str) -> str:
    return s  # values are raw by protocol; nothing to escape


def render_tool_call(tc: ToolCall) -> str:
    inner = []
    for k, v in (tc.arguments or {}).items():
        val = v if isinstance(v, str) else json.dumps(v)
        inner.append(f'<parameter name="{k}">{_xml_escape_free(val)}</parameter>')
    return f'<tool_call name="{tc.function}">\n' + "\n".join(inner) + "\n</tool_call>"


def render_history(messages: list[ChatMessage]) -> str:
    """Flatten the non-system history into one prompt.

    A single user message (the first turn of an episode) is passed through verbatim with NO
    wrapper, which is the closest thing to what an API run sees.  Longer histories become a
    tagged transcript ending in an instruction to produce the next assistant turn.
    """
    convo = [m for m in messages if not isinstance(m, ChatMessageSystem)]
    if len(convo) == 1 and isinstance(convo[0], ChatMessageUser):
        return convo[0].text
    out: list[str] = []
    for m in convo:
        if isinstance(m, ChatMessageUser):
            out.append(f"<user>\n{m.text}\n</user>")
        elif isinstance(m, ChatMessageAssistant):
            body = (m.text or "").strip()
            blocks = [render_tool_call(tc) for tc in (m.tool_calls or [])]
            out.append("<assistant>\n" + "\n".join(x for x in [body, *blocks] if x) + "\n</assistant>")
        elif isinstance(m, ChatMessageTool):
            status = ' status="error"' if m.error else ""
            text = m.text if not m.error else f"{m.error.message}\n{m.text}".strip()
            out.append(f'<tool_result name="{m.function or ""}"{status}>\n{text}\n</tool_result>')
    out.append(
        "(The above is the conversation so far. Write only your next assistant turn, "
        "without any <assistant> wrapper.)"
    )
    return "\n\n".join(out)


# --------------------------------------------------------------------------------------
# Tool-call parsing
# --------------------------------------------------------------------------------------

_CALL_RE = re.compile(r'<tool_call\s+name\s*=\s*"([^"]+)"\s*>(.*?)</tool_call>', re.DOTALL)
_JSON_CALL_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL)
_PARAM_RE = re.compile(r'<parameter\s+name\s*=\s*"([^"]+)"\s*>(.*?)</parameter>', re.DOTALL)


def _coerce(value: str, schema: dict[str, Any] | None) -> Any:
    t = (schema or {}).get("type", "string")
    if t == "string":
        return value
    try:
        return json.loads(value.strip())
    except Exception:
        return value


def _strip_one_newline(v: str) -> str:
    if v.startswith("\n"):
        v = v[1:]
    if v.endswith("\n"):
        v = v[:-1]
    return v


def parse_reply(text: str, tools: list[ToolInfo], id_prefix: str = "call") -> tuple[str, list[ToolCall], dict[str, Any]]:
    """Split a reply into (visible text, tool calls, diagnostics).

    Text before the first tool call is kept as the message content. Anything after the last
    block is dropped and counted in diagnostics (usually a hallucinated tool_result).
    """
    schemas = {t.name: {k: (v.model_dump(exclude_none=True) if hasattr(v, "model_dump") else v)
                        for k, v in (t.parameters.properties or {}).items()} for t in tools}
    calls: list[ToolCall] = []
    spans: list[tuple[int, int]] = []
    diag: dict[str, Any] = {"n_blocks": 0, "dropped_trailing_chars": 0, "parse_errors": []}

    for m in _CALL_RE.finditer(text):
        name, body = m.group(1), m.group(2)
        args: dict[str, Any] = {}
        for pm in _PARAM_RE.finditer(body):
            pname = pm.group(1)
            args[pname] = _coerce(_strip_one_newline(pm.group(2)), schemas.get(name, {}).get(pname))
        err = None
        if not args and body.strip():
            err = "tool_call block had text but no <parameter> elements"
        calls.append(ToolCall(id=f"{id_prefix}_{len(calls) + 1}", function=name, arguments=args, parse_error=err))
        spans.append(m.span())
        if err:
            diag["parse_errors"].append(err)

    if not calls:  # fallback: JSON body form {"name":..., "arguments":{...}}
        for m in _JSON_CALL_RE.finditer(text):
            try:
                obj = json.loads(m.group(1))
                calls.append(ToolCall(id=f"{id_prefix}_{len(calls) + 1}", function=str(obj["name"]),
                                      arguments=dict(obj.get("arguments") or {})))
                spans.append(m.span())
                diag["json_fallback"] = True
            except Exception as ex:
                diag["parse_errors"].append(f"json tool_call unparseable: {ex}")

    diag["n_blocks"] = len(calls)
    if calls:
        first, last = spans[0][0], spans[-1][1]
        visible = text[:first].strip()
        diag["dropped_trailing_chars"] = len(text[last:].strip())
    else:
        visible = text.strip()
        if "<tool_call" in text:
            diag["parse_errors"].append("saw '<tool_call' but no complete block parsed")
    return visible, calls, diag


# --------------------------------------------------------------------------------------
# Provider
# --------------------------------------------------------------------------------------

_RETRYABLE = re.compile(r"overloaded|rate.?limit|\b429\b|\b529\b|\b503\b|temporarily|timed? ?out", re.I)


def _clean_env() -> dict[str, str]:
    env = dict(os.environ)
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
              "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "OPENROUTER_API_KEY"):
        env.pop(k, None)
    return env


def build_cmd(model: str, system: str, prompt: str, effort: str | None = None, claude_bin: str = "claude") -> list[str]:
    # The prompt is NOT in argv: the caller writes it to the child's stdin. Linux caps one argv
    # string at 128 KB (MAX_ARG_STRLEN); a long Haiku 5.5 episode hit "Argument list too long"
    # on 2026-12-10. `claude -p` with no prompt argument reads the prompt from stdin (tested with
    # a 300 KB prompt). The `prompt` parameter is kept so callers stay unchanged.
    cmd = [claude_bin, "-p", "--system-prompt", system, "--tools", "",
           "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands",
           "--no-session-persistence", "--model", model, "--output-format", "json"]
    if effort:
        cmd += ["--effort", effort]
    return cmd


def usage_from_cli(u: dict[str, Any], model_usage: dict[str, Any] | None = None) -> ModelUsage:
    inp = int(u.get("input_tokens") or 0)
    cr = int(u.get("cache_read_input_tokens") or 0)
    cw = int(u.get("cache_creation_input_tokens") or 0)
    out = int(u.get("output_tokens") or 0)
    think = (u.get("output_tokens_details") or {}).get("thinking_tokens")
    return ModelUsage(input_tokens=inp, output_tokens=out, total_tokens=inp + cr + cw + out,
                      input_tokens_cache_read=cr, input_tokens_cache_write=cw,
                      reasoning_tokens=think)


class ClaudeCLIAPI(ModelAPI):
    def __init__(self, model_name: str, base_url: str | None = None, api_key: str | None = None,
                 config: GenerateConfig = GenerateConfig(), timeout: float | None = None,
                 effort: str | None = None, claude_bin: str = "claude",
                 call_log: str | None = None, max_calls: int | None = None, **kwargs: Any) -> None:
        super().__init__(model_name, base_url, api_key, [], config)
        self.timeout = float(timeout or os.environ.get("CLAUDE_CLI_TIMEOUT") or DEFAULT_TIMEOUT)
        self.effort = effort or os.environ.get("CLAUDE_CLI_EFFORT") or None
        self.claude_bin = claude_bin
        self.call_log = call_log or os.environ.get("CLAUDE_CLI_CALL_LOG") or "claude_cli_calls.jsonl"
        self.max_calls = int(max_calls or os.environ.get("CLAUDE_CLI_MAX_CALLS") or DEFAULT_MAX_CALLS)

    def max_connections(self) -> int:
        return 1

    def connection_key(self) -> str:
        return "claude-cli"

    def should_retry(self, ex: Exception) -> bool:
        return (isinstance(ex, ClaudeCLIError) and ex.retryable
                and not isinstance(ex, (ClaudeCLIBudgetExceeded, ClaudeCLIUsageLimit)))

    async def generate(self, input: list[ChatMessage], tools: list[ToolInfo], tool_choice: ToolChoice,
                       config: GenerateConfig) -> tuple[ModelOutput, ModelCall]:
        global _LOCK, _CALLS_MADE
        if _LOCK is None:
            _LOCK = asyncio.Lock()
        system = render_system(input, tools, tool_choice)
        prompt = render_history(input)
        cmd = build_cmd(self.model_name, system, prompt, self.effort, self.claude_bin)

        async with _LOCK:
            if _USAGE_LIMIT_HIT is not None:
                raise ClaudeCLIUsageLimit(f"usage limit already hit, no further CLI calls: {_USAGE_LIMIT_HIT}",
                                          kind="usage_limit")
            if _CALLS_MADE >= self.max_calls:
                raise ClaudeCLIBudgetExceeded(f"claude-cli call budget of {self.max_calls} reached", kind="budget")
            _CALLS_MADE += 1
            call_no = _CALLS_MADE
            t0 = time.time()
            tmp = tempfile.mkdtemp(prefix="cc-")
            record: dict[str, Any] = {"call_no": call_no, "ts": t0, "model": self.model_name,
                                      "prompt_chars": len(prompt), "system_chars": len(system)}
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd, cwd=tmp, env=_clean_env(), stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    start_new_session=True)
                try:
                    out_b, err_b = await asyncio.wait_for(proc.communicate(prompt.encode("utf-8")), timeout=self.timeout)
                except asyncio.TimeoutError:
                    try:
                        os.killpg(proc.pid, 9)
                    except Exception:
                        pass
                    record.update(error="timeout", duration_s=time.time() - t0)
                    raise ClaudeCLIError(f"claude -p timed out after {self.timeout}s", retryable=False, kind="timeout")
                except asyncio.CancelledError:
                    try:
                        os.killpg(proc.pid, 9)
                    except Exception:
                        pass
                    raise
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
                record.setdefault("duration_s", time.time() - t0)
                if "error" in record:
                    self._log(record)

            stdout = out_b.decode("utf-8", "replace")
            try:
                data = json.loads(stdout)
            except Exception:
                both = stdout + err_b.decode("utf-8", "replace")
                if is_usage_limit(both):
                    self._usage_limit(both[:500], record, stdout)
                record["error"] = "unparseable stdout"
                self._log(record)
                raise ClaudeCLIError(
                    f"claude -p exit={proc.returncode}, unparseable JSON: {stdout[:300]!r} stderr={err_b.decode('utf-8','replace')[:300]!r}",
                    retryable=bool(_RETRYABLE.search(stdout + err_b.decode('utf-8', 'replace'))))

        result = data.get("result")
        result = "" if result is None else str(result)
        usage = data.get("usage") or {}
        record.update(session_id=data.get("session_id"), num_turns=data.get("num_turns"),
                      duration_ms=data.get("duration_ms"), usage=usage, is_error=data.get("is_error"),
                      safety_stops=data.get("safety_stops"), terminal_reason=data.get("terminal_reason"),
                      stop_reason=data.get("stop_reason"), result_chars=len(result),
                      total_cost_usd_listprice=data.get("total_cost_usd"))

        # --- error detection: none of these may ever surface as a model answer ---
        problem = None
        if data.get("is_error") or proc.returncode != 0:
            problem = f"is_error={data.get('is_error')} exit={proc.returncode}: {result[:300]}"
        elif result.startswith("API Error:"):
            problem = result[:500]
        elif data.get("safety_stops") and (not result.strip() or os.environ.get("CLAUDE_CLI_STRICT_SAFETY") == "1"):
            # safety_stops>0 with a normal, complete result was observed on 2026-11-10 (the CLI
            # recovered with a second internal turn, num_turns=2). Default: accept the answer but
            # FLAG it (message + output metadata + call log). With an empty result, or with
            # CLAUDE_CLI_STRICT_SAFETY=1, it is an error.
            problem = f"safety_stops={data.get('safety_stops')}: {result[:300]}"
        elif data.get("terminal_reason") not in (None, "completed"):
            problem = f"terminal_reason={data.get('terminal_reason')}: {result[:300]}"
        # Hard stops added 2026-12-10. (1) The CLI silently serves a different model for some names
        # (claude-opus-4-1 came back as claude-opus-5-5), so the served model must equal the requested
        # one. (2) A non-null usage.fallback_credit means the call drew on paid usage credits; the
        # runs are subscription-only, so stop everything. Both latch like the usage-limit stop.
        served = list((data.get("modelUsage") or {}).keys())
        record["served_models"] = served
        if not problem and served and self.model_name not in served:
            problem = f"served model mismatch: requested {self.model_name}, served {served}"
            self._usage_limit("hard stop: " + problem, record, result)
        # (3) Added 2026-12-10 18:2x: a call can be served by the requested model AND another one. Seen once:
        # claude-fable-5-1 hit safety_stops=2 and the CLI finished the turn with claude-opus-4-8 (num_turns=2,
        # modelUsage had both). The answer may be the other model's, so it is never returned as this model's
        # answer. Per-call, not a run-wide stop: retryable, so Inspect asks the requested model again.
        if not problem and served and set(served) != {self.model_name}:
            record["error"] = f"mixed models in one call: requested {self.model_name}, served {served}"
            record["result_head"] = result[:3000]
            self._log(record)
            raise ClaudeCLIError(record["error"], retryable=True, kind="mixed_models")
        if usage.get("fallback_credit") not in (None, False, 0, {}):
            problem = f"usage credits in use (fallback_credit={usage.get('fallback_credit')!r})"
            self._usage_limit("hard stop: " + problem, record, result)
        if problem and is_usage_limit(problem):
            self._usage_limit(problem, record, result)
        if problem:
            record["error"] = problem
            record["result_head"] = result[:3000]
            self._log(record)
            blocked = bool(re.search(r"safeguard|reasoning_extraction|usage polic|blocked", problem, re.I))
            raise ClaudeCLIError(problem, retryable=(not blocked) and bool(_RETRYABLE.search(problem)),
                                 kind="safeguard" if blocked else "api_error")
        self._log(record)

        visible, calls, diag = parse_reply(result, tools, id_prefix=f"call{call_no}")
        msg = ChatMessageAssistant(content=visible, tool_calls=calls or None, model=self.model_name,
                                   source="generate",
                                   metadata={"claude_cli": {"call_no": call_no, "safety_stops": data.get("safety_stops") or 0,
                                                            "num_turns": data.get("num_turns"), "parse_errors": diag["parse_errors"]}})
        output = ModelOutput(
            model=data.get("modelUsage") and next(iter(data["modelUsage"])) or self.model_name,
            choices=[ChatCompletionChoice(message=msg, stop_reason="tool_calls" if calls else "stop")],
            usage=usage_from_cli(usage),
            time=(data.get("duration_ms") or 0) / 1000.0,
            metadata={"claude_cli": {"session_id": data.get("session_id"), "num_turns": data.get("num_turns"),
                                     "raw_usage": usage, "parse": diag, "safety_stops": data.get("safety_stops") or 0, "raw_result": result,
                                     "effort": self.effort, "call_no": call_no}},
        )
        call = ModelCall.create(request={"cmd_flags": [c for c in cmd if c.startswith("--")], "model": self.model_name,
                                         "system": system, "prompt": prompt},
                                response={"result": result, "usage": usage, "num_turns": data.get("num_turns")},
                                time=time.time() - t0)
        return output, call

    def _usage_limit(self, problem: str, record: dict[str, Any], result: str) -> None:
        global _USAGE_LIMIT_HIT
        _USAGE_LIMIT_HIT = problem[:500]
        record["error"] = "usage_limit: " + problem[:500]
        record["result_head"] = (result or "")[:3000]
        self._log(record)
        stop = os.environ.get("CLAUDE_CLI_STOP_FILE")
        if stop:
            try:
                with open(stop, "w") as fh:
                    fh.write(json.dumps({"ts": time.time(), "usage_limit": problem[:500]}) + "\n")
            except Exception:
                pass
        raise ClaudeCLIUsageLimit(f"subscription usage limit: {problem[:300]}", kind="usage_limit")

    def _log(self, record: dict[str, Any]) -> None:
        try:
            with open(self.call_log, "a") as fh:
                fh.write(json.dumps(record, default=str) + "\n")
        except Exception:
            pass


@modelapi(name="claude-cli")
def claude_cli() -> type[ModelAPI]:
    return ClaudeCLIAPI
