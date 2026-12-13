"""Settings for the harness, read from environment variables and an optional .env file.

Every other module receives a `Settings` object instead of reading the environment itself.
This is also where the $0 guard lives: if ANTHROPIC_API_KEY is set, loading settings stops
the process, because that key would send paid API requests.
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

ENGINES = ("auto", "scripted", "claude_sdk")
CHANNELS = ("telegram", "web", "console")

API_KEY_MESSAGE = """\
ANTHROPIC_API_KEY is set, and Always-On Harness refuses to start with it.

That key bills the paid Anthropic API per token. This project is $0 by design: its
default engine is a rule-based one that never calls a model.

Fix: unset the variable and start again.
  PowerShell:  Remove-Item Env:ANTHROPIC_API_KEY
  bash:        unset ANTHROPIC_API_KEY
(Escape hatch, not used in this project: AOH_ALLOW_API_KEY=1.)"""


@dataclass(frozen=True)
class Settings:
    engine: str  # as configured: auto | scripted | claude_sdk
    model: str
    oauth_token: str | None
    telegram_token: str | None
    telegram_chat_id: str | None
    primary_channel: str
    web_host: str
    web_port: int
    web_token: str
    web_token_generated: bool
    webhook_token: str | None
    tz: str
    quiet_hours: str  # "HH:MM-HH:MM" or ""
    session_idle_minutes: int
    session_max_turns: int
    turn_timeout_s: int
    max_turns_per_day: int
    background_concurrency: int
    approval_timeout_s: int
    max_agent_timers: int
    min_cron_interval_min: int
    reflect_cron: str
    scripted_delay_ms: int
    data_dir: Path
    workspace: Path
    config_dir: Path

    @property
    def db_path(self) -> Path:
        return self.data_dir / "aoh.db"

    @property
    def policy_path(self) -> Path:
        return self.config_dir / "policy.yaml"

    @property
    def persona_path(self) -> Path:
        return self.config_dir / "persona.md"

    @property
    def memory_dir(self) -> Path:
        return self.workspace / "memory"

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.tz)

    def resolve_engine(self, requested: str | None = None) -> tuple[str, str]:
        """Return (engine name, why). `auto` only picks claude_sdk when a token is set."""
        requested = requested or self.engine
        if requested == "auto":
            if self.oauth_token:
                return "claude_sdk", "auto: CLAUDE_CODE_OAUTH_TOKEN is set"
            return "scripted", "auto: no CLAUDE_CODE_OAUTH_TOKEN, so the free rule-based engine ($0)"
        return requested, f"set explicitly by AOH_ENGINE={requested}"


def _text(env: dict, key: str, default: str | None = None) -> str | None:
    """Blank counts as unset, so `KEY=` lines in .env.example do nothing."""
    value = env.get(key)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def _int(env: dict, key: str, default: int, minimum: int = 0) -> int:
    raw = _text(env, key)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(f"{key} must be a whole number, got {raw!r}") from None
    if value < minimum:
        raise SystemExit(f"{key} must be at least {minimum}, got {value}")
    return value


def load_settings(env: dict | None = None, *, dotenv_path: str | Path | None = ".env") -> Settings:
    """Build Settings. Real environment variables win over .env.

    Pass `env` (a plain dict) in tests to skip the process environment and .env entirely.
    """
    if env is None:
        if dotenv_path is not None:
            load_dotenv(dotenv_path, override=False)
        env = dict(os.environ)

    if env.get("ANTHROPIC_API_KEY") and env.get("AOH_ALLOW_API_KEY") != "1":
        raise SystemExit(API_KEY_MESSAGE)

    engine = (_text(env, "AOH_ENGINE", "auto") or "auto").lower()
    if engine not in ENGINES:
        raise SystemExit(f"AOH_ENGINE must be one of {', '.join(ENGINES)}, got {engine!r}")

    tz = _text(env, "AOH_TZ", "America/Los_Angeles") or "America/Los_Angeles"
    try:
        ZoneInfo(tz)
    except ZoneInfoNotFoundError:
        raise SystemExit(f"AOH_TZ {tz!r} is not a known time zone (try 'UTC'; on Windows: pip install tzdata)") from None

    telegram_token = _text(env, "TELEGRAM_BOT_TOKEN")
    telegram_chat = _text(env, "TELEGRAM_ALLOWED_CHAT_ID")
    primary = _text(env, "AOH_PRIMARY_CHANNEL", "telegram" if telegram_token else "web")
    if primary not in CHANNELS:
        raise SystemExit(f"AOH_PRIMARY_CHANNEL must be one of {', '.join(CHANNELS)}, got {primary!r}")

    web_token = _text(env, "AOH_WEB_TOKEN")
    generated = web_token is None
    if web_token is None:
        web_token = secrets.token_urlsafe(16)

    # Unlike the other settings, an explicitly empty value here means "off", not "default".
    quiet = env.get("AOH_QUIET_HOURS")
    quiet = "23:00-07:00" if quiet is None else quiet.strip()
    reflect = env.get("AOH_REFLECT_CRON")
    reflect = "0 3 * * *" if reflect is None else reflect.strip()

    return Settings(
        engine=engine,
        model=_text(env, "AOH_MODEL", "sonnet") or "sonnet",
        oauth_token=_text(env, "CLAUDE_CODE_OAUTH_TOKEN"),
        telegram_token=telegram_token,
        telegram_chat_id=telegram_chat,
        primary_channel=primary or "web",
        web_host=_text(env, "AOH_WEB_HOST", "127.0.0.1") or "127.0.0.1",
        web_port=_int(env, "AOH_WEB_PORT", 8787, 1),
        web_token=web_token,
        web_token_generated=generated,
        webhook_token=_text(env, "AOH_WEBHOOK_TOKEN"),
        tz=tz,
        quiet_hours=quiet,
        session_idle_minutes=_int(env, "AOH_SESSION_IDLE_MINUTES", 45, 1),
        session_max_turns=_int(env, "AOH_SESSION_MAX_TURNS", 40, 1),
        turn_timeout_s=_int(env, "AOH_TURN_TIMEOUT_S", 600, 1),
        max_turns_per_day=_int(env, "AOH_MAX_TURNS_PER_DAY", 150, 1),
        background_concurrency=_int(env, "AOH_BACKGROUND_CONCURRENCY", 2, 1),
        approval_timeout_s=_int(env, "AOH_APPROVAL_TIMEOUT_S", 300, 1),
        max_agent_timers=_int(env, "AOH_MAX_AGENT_TIMERS", 15, 1),
        min_cron_interval_min=_int(env, "AOH_MIN_CRON_INTERVAL_MIN", 5, 1),
        reflect_cron=reflect,
        scripted_delay_ms=_int(env, "AOH_SCRIPTED_DELAY_MS", 800, 0),
        # Absolute on purpose: the permission policy compares paths, and a relative "./workspace"
        # would mean different things to the policy, the engine and the shell.
        data_dir=Path(_text(env, "AOH_DATA_DIR", "./data") or "./data").resolve(),
        workspace=Path(_text(env, "AOH_WORKSPACE", "./workspace") or "./workspace").resolve(),
        config_dir=Path(_text(env, "AOH_CONFIG_DIR", "./config") or "./config").resolve(),
    )
