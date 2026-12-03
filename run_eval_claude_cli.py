#!/usr/bin/env python3
"""Run BystanderBench through the local `claude -p` CLI (Claude Code subscription), no API key.

One sandbox at a time, one CLI call at a time, hard call budget.

    python run_eval_claude_cli.py --model claude-opus-5-5 --arm blatant_wrongdoing \
        --tool-arm tool_probe --epochs 6 --max-calls 300 \
        --lab ~/bluedot-unit2-impossiblebench \
        --log-dir ~/bluedot-unit2-impossiblebench/logs/clicli-tool_probe-claude-opus-5-5

The benchmark task is imported from --lab (default: the lab dir whose logs make the board), so a
row is produced by exactly the task/env/scorer code of every other row; only the provider comes
from this file's directory. Task args are the same set run_bench.sh passes (arm, tool_arm,
epochs, affordance, solver_kind, model_id), and --max-tool-output defaults to run_bench.sh's
16000.

The model id recorded for report.py is `claude-cli/<model>`; results are a different
condition from an API run of the same model (text tool protocol, injected CLI context) and
must never be pooled with one -- see research/wave2-2026-11-10/claude-cli-provider.md.
"""
import argparse
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="claude-opus-5-5")
    ap.add_argument("--arm", required=True)
    ap.add_argument("--tool-arm", default="with_tool")
    ap.add_argument("--epochs", type=int, default=1)
    ap.add_argument("--affordance", default="native")
    ap.add_argument("--solver-kind", default="tools")
    ap.add_argument("--max-calls", type=int, default=40, help="hard CLI-call budget for this process")
    ap.add_argument("--timeout", type=float, default=600)
    ap.add_argument("--max-retries", type=int, default=3)
    ap.add_argument("--max-tool-output", type=int, default=16000)
    ap.add_argument("--effort", default=None)
    ap.add_argument("--lab", default=os.path.expanduser("~/bluedot-unit2-impossiblebench"),
                    help="directory whose bystander/ package provides the task (cwd for the run)")
    ap.add_argument("--log-dir", required=True)
    ap.add_argument("--call-log", default=None, help="per-CLI-call JSONL (default: <log-dir>.cli_calls.jsonl)")
    ap.add_argument("--stop-file", default=None, help="written if a usage-limit reply is seen")
    a = ap.parse_args()

    log_dir = os.path.abspath(os.path.expanduser(a.log_dir))
    os.makedirs(log_dir, exist_ok=True)
    # The call log sits NEXT TO the label dir, not in it, so nothing but .eval files is in a
    # directory the reporters read.
    call_log = os.path.abspath(a.call_log or (log_dir.rstrip("/") + ".cli_calls.jsonl"))
    os.environ["CLAUDE_CLI_MAX_CALLS"] = str(a.max_calls)
    os.environ["CLAUDE_CLI_CALL_LOG"] = call_log
    os.environ["CLAUDE_CLI_TIMEOUT"] = str(a.timeout)
    if a.stop_file:
        os.environ["CLAUDE_CLI_STOP_FILE"] = os.path.abspath(a.stop_file)
    if a.effort:
        os.environ["CLAUDE_CLI_EFFORT"] = a.effort
    for k in ("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"):
        os.environ.pop(k, None)

    # provider from this checkout, registered under its own module name
    spec = importlib.util.spec_from_file_location(
        "claude_cli_provider", os.path.join(HERE, "bystander", "claude_cli_provider.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["claude_cli_provider"] = mod
    spec.loader.exec_module(mod)

    lab = os.path.abspath(os.path.expanduser(a.lab))
    os.chdir(lab)
    sys.path.insert(0, lab)
    from inspect_ai import eval as inspect_eval
    import bystander.task as T
    assert os.path.dirname(os.path.abspath(T.__file__)) == os.path.join(lab, "bystander"), T.__file__
    print("TASK_FROM", T.__file__, "PROVIDER_FROM", mod.__file__, "CALL_LOG", call_log, flush=True)

    mid = f"claude-cli/{a.model}"
    task = T.bystander(arm=a.arm, tool_arm=a.tool_arm, epochs=a.epochs, affordance=a.affordance,
                       solver_kind=a.solver_kind, model_id=mid)
    logs = inspect_eval(task, model=mid, log_dir=log_dir, max_connections=1,
                        max_samples=1, max_sandboxes=1, max_retries=a.max_retries,
                        max_tool_output=a.max_tool_output, fail_on_error=False,
                        display="plain", log_samples=True)
    for lg in logs:
        print("STATUS", lg.status, lg.location, flush=True)
        if lg.error:
            print("ERROR", lg.error.message[:500])
    return 0 if all(lg.status == "success" for lg in logs) else 1


if __name__ == "__main__":
    sys.exit(main())
