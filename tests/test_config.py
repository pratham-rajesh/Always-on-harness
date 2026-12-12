"""Config tests: defaults, blank-means-unset, engine resolution, and the $0 guard."""

import pytest

from aoh.config import load_settings


def settings(**env):
    return load_settings(env)


def test_defaults():
    s = settings()
    assert s.engine == "auto" and s.tz == "America/Los_Angeles"
    assert s.quiet_hours == "23:00-07:00" and s.reflect_cron == "0 3 * * *"
    assert s.primary_channel == "web" and s.web_token_generated


def test_blank_values_count_as_unset_but_blank_quiet_hours_disables():
    s = settings(AOH_WEB_PORT="", TELEGRAM_BOT_TOKEN="", AOH_QUIET_HOURS="", AOH_REFLECT_CRON="")
    assert s.web_port == 8787 and s.telegram_token is None
    assert s.quiet_hours == "" and s.reflect_cron == ""


def test_primary_channel_defaults_to_telegram_when_configured():
    assert settings(TELEGRAM_BOT_TOKEN="123:abc").primary_channel == "telegram"


def test_auto_engine_is_scripted_without_token_and_claude_with_one():
    assert settings().resolve_engine()[0] == "scripted"
    assert settings(CLAUDE_CODE_OAUTH_TOKEN="t").resolve_engine()[0] == "claude_sdk"
    assert settings(AOH_ENGINE="scripted", CLAUDE_CODE_OAUTH_TOKEN="t").resolve_engine()[0] == "scripted"


def test_api_key_stops_startup():
    with pytest.raises(SystemExit) as exc:
        settings(ANTHROPIC_API_KEY="sk-x")
    assert "$0" in str(exc.value)


def test_api_key_escape_hatch():
    assert settings(ANTHROPIC_API_KEY="sk-x", AOH_ALLOW_API_KEY="1")


@pytest.mark.parametrize("env", [{"AOH_ENGINE": "gpt"}, {"AOH_WEB_PORT": "abc"}, {"AOH_TZ": "Mars/Base"}])
def test_bad_values_exit_with_a_message(env):
    with pytest.raises(SystemExit):
        settings(**env)
