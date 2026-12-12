"""`python -m aoh doctor`: a green/red checklist of everything the harness needs.

It reads the same Settings as the real run, so "green" here means `aoh run` will start.
Each check returns (status, label, detail); status is "ok", "warn" or "fail".
Also reachable as `aohctl doctor`.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

from .config import Settings, load_settings

GREEN, YELLOW, RED, DIM, RESET = "\033[32m", "\033[33m", "\033[31m", "\033[2m", "\033[0m"
MARKS = {"ok": ("✓", GREEN), "warn": ("!", YELLOW), "fail": ("✗", RED)}

Check = tuple[str, str, str]


def check_python() -> Check:
    v = sys.version_info
    ok = v >= (3, 11)
    return ("ok" if ok else "fail", "python", f"{v.major}.{v.minor}.{v.micro}" + ("" if ok else " (need 3.11+)"))


def check_fts5() -> Check:
    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        return "ok", "sqlite fts5", f"available (sqlite {sqlite3.sqlite_version})"
    except sqlite3.OperationalError:
        return "warn", "sqlite fts5", "missing: recall will fall back to slower LIKE search"
    finally:
        db.close()


def check_engine(s: Settings) -> Check:
    name, why = s.resolve_engine()
    if name == "scripted":
        return "ok", "engine", "scripted (no CLAUDE_CODE_OAUTH_TOKEN; $0)" if s.engine == "auto" else f"scripted ({why})"
    return "warn", "engine", f"{name} ({why}); never run live by this project"


def check_api_key() -> Check:
    # load_settings() already exits when the key is set, so reaching here means it is not.
    return "ok", "api key guard", "ANTHROPIC_API_KEY is not set"


def check_telegram(s: Settings) -> Check:
    if not s.telegram_token:
        return "warn", "telegram", "TELEGRAM_BOT_TOKEN not set (web and console still work)"
    if not s.telegram_chat_id:
        return "warn", "telegram", "token set, but TELEGRAM_ALLOWED_CHAT_ID is not: message the bot, read the id from the log"
    return "ok", "telegram", f"token set, only chat {s.telegram_chat_id} is allowed"


def _writable(path: Path) -> str | None:
    """Return None if we can create files in `path` (creating it if needed), else the error."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path):
            pass
        return None
    except OSError as exc:
        return str(exc)


def check_dirs(s: Settings) -> Check:
    problems = []
    for label, path in (("data", s.data_dir), ("workspace", s.workspace)):
        err = _writable(path)
        if err:
            problems.append(f"{label} {path}: {err}")
    if problems:
        return "fail", "writable dirs", "; ".join(problems)
    return "ok", "writable dirs", f"{s.data_dir} and {s.workspace}"


def check_policy(s: Settings) -> Check:
    if not s.policy_path.is_file():
        return "fail", "policy file", f"{s.policy_path} not found"
    try:
        import yaml

        data = yaml.safe_load(s.policy_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # a broken policy must be loud, whatever the cause
        return "fail", "policy file", f"{s.policy_path} does not parse: {exc}"
    rules = data.get("rules", []) if isinstance(data, dict) else []
    return "ok", "policy file", f"{s.policy_path} ({len(rules)} rules)"


def run_checks(s: Settings) -> list[Check]:
    return [
        check_python(),
        check_fts5(),
        check_engine(s),
        check_api_key(),
        check_telegram(s),
        check_dirs(s),
        check_policy(s),
    ]


def main(settings: Settings | None = None) -> int:
    """Print the checklist; return 1 if anything failed (warnings are fine)."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    settings = settings or load_settings()  # exits with the $0 message if an API key is set
    color = sys.stdout.isatty() and "NO_COLOR" not in os.environ
    failed = False
    print("aoh doctor")
    for status, label, detail in run_checks(settings):
        mark, hue = MARKS[status]
        failed |= status == "fail"
        mark_txt = f"{hue}{mark}{RESET}" if color else mark
        print(f"  {mark_txt} {label:<15} {detail}")
    print("\nAll required checks passed." if not failed else "\nSome checks failed.")
    return 1 if failed else 0
