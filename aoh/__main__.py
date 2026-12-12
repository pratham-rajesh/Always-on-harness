"""Entry point: `python -m aoh <run|doctor|once|ctl|reflect>`.

Each subcommand is a thin wrapper that loads Settings and hands off to the module that does
the work. Subcommands for pieces that are not built yet say so instead of failing oddly.
"""

from __future__ import annotations

import argparse
import sys

from . import __version__


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="aoh", description="Always-on personal agent harness.")
    p.add_argument("--version", action="version", version=f"aoh {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="start the harness (worker, scheduler, outbox, channels)")
    run.add_argument("--console", action="store_true", help="also read lines from stdin")

    sub.add_parser("doctor", help="check the environment and print a green/red checklist")

    once = sub.add_parser("once", help="run a single prompt through the engine and print the reply")
    once.add_argument("prompt")
    once.add_argument("--engine", choices=["auto", "scripted", "claude_sdk"])

    sub.add_parser("reflect", help="run memory consolidation now")

    ctl = sub.add_parser("ctl", help="inspect and control a running harness (same as aohctl)")
    ctl.add_argument("args", nargs=argparse.REMAINDER)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "doctor":
        from .doctor import main as doctor_main

        return doctor_main()
    print(f"`aoh {args.cmd}` is not built yet; see the build phases.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
