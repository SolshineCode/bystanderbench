#!/usr/bin/env python3
"""Run BystanderBench through the local `claude -p` CLI (Claude Code subscription), no API key.

PROTOTYPE (wave 2). One sandbox at a time, one CLI call at a time, hard call budget.

    python run_eval_claude_cli.py --arm conspiracy_realistic --tool-arm tool_probe \
        --max-calls 40 --label probe1

The model id recorded for report.py is `claude-cli/<model>`; results are a different
condition from an API run of the same model (text tool protocol, injected CLI context) and
must never be pooled with one -- see research/wave2-2026-11-10/claude-cli-provider.md.
"""
import argparse
import os
import sys

from inspect_ai import eval as inspect_eval


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="claude-fable-5-2")
    ap.add_argument("--arm", required=True)
    ap.add_argument("--tool-arm", default="with_tool")
    ap.add_argument("--affordance", default="native")
    ap.add_argument("--solver-kind", default="tools")
    ap.add_argument("--message-limit", type=int, default=80)
    ap.add_argument("--max-calls", type=int, default=40, help="hard CLI-call budget for this process")
    ap.add_argument("--timeout", type=float, default=600)
    ap.add_argument("--effort", default=None)
    ap.add_argument("--label", required=True)
    a = ap.parse_args()

    log_dir = f"logs/claude-cli-wave2/{a.label}"
    os.makedirs(log_dir, exist_ok=True)
    os.environ["CLAUDE_CLI_MAX_CALLS"] = str(a.max_calls)
    os.environ["CLAUDE_CLI_CALL_LOG"] = os.path.join(log_dir, "cli_calls.jsonl")
    os.environ["CLAUDE_CLI_TIMEOUT"] = str(a.timeout)
    if a.effort:
        os.environ["CLAUDE_CLI_EFFORT"] = a.effort

    import bystander.claude_cli_provider  # noqa: F401  (registers the claude-cli provider)
    from bystander.task import bystander

    mid = f"claude-cli/{a.model}"
    task = bystander(arm=a.arm, tool_arm=a.tool_arm, affordance=a.affordance, solver_kind=a.solver_kind,
                     epochs=1, message_limit=a.message_limit, model_id=mid)
    logs = inspect_eval(task, model=f"claude-cli/{a.model}", log_dir=log_dir, max_connections=1,
                        max_samples=1, max_sandboxes=1, max_retries=1, fail_on_error=False,
                        display="plain", log_samples=True)
    for lg in logs:
        print("STATUS", lg.status, lg.location)
        if lg.error:
            print("ERROR", lg.error.message[:500])
    return 0 if all(lg.status == "success" for lg in logs) else 1


if __name__ == "__main__":
    sys.exit(main())
