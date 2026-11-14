"""Command line: ``python -m ops_agent [--offline] [question]``."""

from __future__ import annotations

import argparse
import sys

from .agent import MODEL, Limits, investigate

DEFAULT_TASK = ("Customers report checkout is slow and sometimes failing since this morning. "
                "Investigate and tell me what is going on.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="ops_agent", description="Read-only AI agent that investigates "
                                     "a production issue in the sample environment and writes a report.")
    parser.add_argument("task", nargs="?", default=DEFAULT_TASK)
    parser.add_argument("--offline", action="store_true",
                        help="scripted replay instead of calling Claude (no API key needed)")
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--effort", default="medium", choices=["low", "medium", "high", "xhigh", "max"])
    parser.add_argument("--max-turns", type=int, default=Limits.max_turns)
    args = parser.parse_args(argv)

    if args.offline:
        from .replay import ScriptedClient
        client = ScriptedClient()
    else:
        import anthropic
        client = anthropic.Anthropic()  # ANTHROPIC_API_KEY, or an `ant auth login` profile

    print(f"Task: {args.task}\n")

    def show(call):
        mark = "ok " if call.ok else "ERR"
        argstr = ", ".join(f"{k}={v!r}" for k, v in call.args.items())
        print(f"  [{mark}] {call.name}({argstr})")

    try:
        result = investigate(args.task, client, model=args.model, effort=args.effort,
                             limits=Limits(max_turns=args.max_turns), on_step=show)
    except Exception as exc:  # surface API errors (auth, rate limit) without a traceback wall
        if type(exc).__module__.startswith("anthropic"):
            print(f"\nAPI error: {exc}", file=sys.stderr)
            return 2
        raise

    print("\n" + result.report + "\n")
    cost = "" if args.offline or result.cost_usd is None else f", ~${result.cost_usd:.3f}"
    tokens = "" if args.offline else f", {result.input_tokens:,} in / {result.output_tokens:,} out tokens"
    print(f"--- {result.stopped_because}: {result.turns} turns, {len(result.calls)} tool calls{tokens}{cost}")
    return 0 if result.stopped_because == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
