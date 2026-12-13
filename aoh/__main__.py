"""Entry point: `python -m aoh <run|doctor|once|ctl|reflect>`.

Each subcommand is a thin wrapper that loads Settings and hands off to the module that does
the work. Subcommands for pieces that are not built yet say so instead of failing oddly.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import replace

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


async def once(prompt: str, engine_name: str | None) -> int:
    """Run one prompt through the engine with no inbox or worker: a quick way to try an engine."""
    from .config import load_settings
    from .engines import get_engine
    from .engines.base import TurnRequest
    from .gate import make_gate
    from .policy import PolicyError, load_policy
    from .store import connect
    from .tools import ToolContext, all_tools

    settings = load_settings()
    engine = get_engine(settings, engine_name)
    db = connect(settings.db_path)
    try:
        policy = load_policy(settings)
    except PolicyError as exc:
        print(f"permission policy: {exc}", file=sys.stderr)
        return 2
    # The same policy as `aoh run`. There is nobody to ask here, so anything that needs approval is refused.
    gate = make_gate(settings, db, policy, turn_id=None, lane="chat", can_ask=False)

    async def show(event) -> None:
        if event.kind in ("tool_call", "tool_result"):
            print(f"  [{event.kind}] {event.data}", file=sys.stderr)

    persona = settings.persona_path.read_text(encoding="utf-8") if settings.persona_path.is_file() else ""
    result = await engine.run(
        TurnRequest(
            prompt=prompt,
            system_append=persona,
            session_id=None,
            model=settings.model,
            cwd=settings.workspace,
            tools=all_tools(),
            tool_ctx=ToolContext(settings=settings, db=db, source="cli"),
            gate=gate,
            on_event=show,
        )
    )
    print(result.text)
    return 1 if result.is_error else 0


async def run(console: bool) -> None:
    """The one process: worker + outbox dispatcher (+ console reader), all talking through SQLite."""
    import logging

    from . import memory, outbox, scheduler
    from .channels import console as console_channel
    from .channels import web as web_channel
    from .config import load_settings
    from .engines import get_engine
    from .policy import PolicyError, load_policy
    from .store import connect, kv_set, now
    from .worker import Worker

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    # httpx logs every request URL at INFO, and a Telegram URL contains the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    settings = load_settings()
    settings.workspace.mkdir(parents=True, exist_ok=True)
    try:  # fail at startup, not on the first tool call, if the rules are missing or broken
        policy = load_policy(settings)
    except PolicyError as exc:
        raise SystemExit(f"permission policy: {exc}") from None
    print(f"policy: {len(policy.rules)} rules, default {policy.default} ({settings.policy_path})", flush=True)
    engine = get_engine(settings)
    name, why = settings.resolve_engine()
    print(f"aoh {__version__} · engine: {engine.name} ({why})", flush=True)

    # One connection per task, all pointing at the same file.
    main_db = connect(settings.db_path)
    kv_set(main_db, "started_at", now())
    memory.ensure_memory(settings)
    scheduler.seed_system_timers(main_db, settings)
    registry: dict = {"console": console_channel.ConsoleChannel(), "web": web_channel.WebChannel()}
    telegram = None
    if settings.telegram_token:
        from .channels.telegram import TelegramChannel

        telegram = TelegramChannel(settings, connect(settings.db_path))
        registry["telegram"] = telegram
        if not settings.telegram_chat_id:
            print("telegram: no TELEGRAM_ALLOWED_CHAT_ID yet; message the bot and read your chat id from the log", flush=True)
    if settings.primary_channel not in registry:
        # Agent-initiated messages (timers, webhooks) need somewhere to go; never let them dead-letter.
        print(f"note: primary channel '{settings.primary_channel}' is not running, so timer messages go to the console", flush=True)
        settings = replace(settings, primary_channel="console")

    tasks = [
        asyncio.create_task(Worker(settings, connect(settings.db_path), engine).loop(), name="worker"),
        asyncio.create_task(scheduler.loop(connect(settings.db_path), settings), name="scheduler"),
    ]
    if telegram:
        tasks.append(asyncio.create_task(telegram.poll_loop(), name="telegram-poll"))
        typing = TelegramChannel(settings, connect(settings.db_path), telegram.client)
        tasks.append(asyncio.create_task(typing.typing_loop(), name="telegram-typing"))
        tasks.append(asyncio.create_task(typing.card_loop(), name="telegram-cards"))
    tasks.append(asyncio.create_task(outbox.dispatch_loop(connect(settings.db_path), registry), name="outbox"))
    app = web_channel.build_app(settings, connect(settings.db_path), engine.name)
    tasks.append(asyncio.create_task(web_channel.serve(app, settings), name="web"))
    shown_host = "127.0.0.1" if settings.web_host in ("0.0.0.0", "::") else settings.web_host  # what you can type
    url = f"http://{shown_host}:{settings.web_port}/"
    # A generated token is only known to this process, so show it; a configured one stays in .env.
    print(f"dashboard: {url}" + (f"?token={settings.web_token}" if settings.web_token_generated else " (token: AOH_WEB_TOKEN)"), flush=True)
    print("webhooks: " + ("POST /hooks/<name> with X-AOH-Token" if settings.webhook_token else "off (set AOH_WEBHOOK_TOKEN to enable)"), flush=True)
    if console:
        tasks.append(asyncio.create_task(console_channel.read_loop(connect(settings.db_path)), name="console"))
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "doctor":
        from .doctor import main as doctor_main

        return doctor_main()
    if args.cmd == "ctl":
        from .ctl import main as ctl_main

        return ctl_main(args.args)
    if args.cmd == "run":
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        try:
            asyncio.run(run(args.console))
        except KeyboardInterrupt:
            print("\nstopped.")
        return 0
    if args.cmd == "once":
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # replies contain emoji; Windows consoles are cp1252
        return asyncio.run(once(args.prompt, args.engine))
    print(f"`aoh {args.cmd}` is not built yet; see the build phases.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
