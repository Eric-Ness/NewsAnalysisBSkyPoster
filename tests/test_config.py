"""Tests for settings loading, startup validation and logging setup."""

import logging
import runpy

import pytest

from config import settings, validators
from utils import logger as logger_module


@pytest.fixture
def valid_settings(monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_BLUESKY", True)
    monkeypatch.setattr(settings, "ENABLE_TWITTER", False)
    return monkeypatch


def test_valid_configuration_passes(valid_settings):
    assert validators.validate_settings() is True


@pytest.mark.parametrize("name, value, message", [
    ("GOOGLE_AI_API_KEY", None, "GOOGLE_AI_API_KEY"),
    ("DB_PASSWORD", "", "DB_PASSWORD"),
    ("DB_CONNECTION_STRING", "", "connection string could not be built"),
    ("AT_PROTOCOL_PASSWORD", None, "BlueSky credentials are not configured"),
    ("ENABLE_TWITTER", True, "Twitter credentials are not configured"),
    ("MIN_ARTICLE_WORD_COUNT", 0, "MIN_ARTICLE_WORD_COUNT must be between"),
    ("TITLE_SIMILARITY_THRESHOLD", 1.5, "TITLE_SIMILARITY_THRESHOLD must be between"),
    ("DB_CAT1_ALLOCATION", 0.95, "allocations sum to"),
    ("BLUESKY_IMAGE_TIMEOUT", 0, "BLUESKY_IMAGE_TIMEOUT must be positive"),
])
def test_invalid_setting_is_reported(valid_settings, name, value, message):
    valid_settings.setattr(settings, name, value)
    with pytest.raises(validators.ConfigurationError, match=message):
        validators.validate_settings()


def test_all_problems_are_reported_together(valid_settings):
    valid_settings.setattr(settings, "GOOGLE_AI_API_KEY", None)
    valid_settings.setattr(settings, "AT_PROTOCOL_USERNAME", None)
    with pytest.raises(validators.ConfigurationError) as error:
        validators.validate_settings()
    assert "GOOGLE_AI_API_KEY" in str(error.value)
    assert "No social media platform authentication" in str(error.value)


def test_warns_when_every_platform_is_disabled(valid_settings, caplog):
    valid_settings.setattr(settings, "ENABLE_BLUESKY", False)
    assert validators.validate_settings() is True
    assert "Both ENABLE_BLUESKY and ENABLE_TWITTER are disabled" in caplog.text


def test_config_summary_omits_secrets(valid_settings):
    valid_settings.setattr(settings, "DB_SERVER", "a-very-long-database-hostname")
    summary = validators.get_config_summary()

    assert summary["platforms"]["bluesky"] == {"enabled": True, "configured": True}
    assert summary["database"]["server"] == "a-very-long-database..."
    for secret in (settings.DB_PASSWORD, settings.AT_PROTOCOL_PASSWORD, settings.GOOGLE_AI_API_KEY):
        assert secret not in str(summary)


@pytest.mark.parametrize("bluesky, twitter, expected", [
    ("true", "false", ["bluesky"]),
    ("true", "yes", ["bluesky", "twitter"]),
    ("false", "1", ["twitter"]),
    ("false", "false", ["bluesky"]),
])
def test_default_platforms_follow_environment(monkeypatch, bluesky, twitter, expected):
    monkeypatch.setenv("ENABLE_BLUESKY", bluesky)
    monkeypatch.setenv("ENABLE_TWITTER", twitter)
    assert runpy.run_path(settings.__file__)["DEFAULT_PLATFORMS"] == expected


def test_connection_string_is_empty_without_credentials(monkeypatch):
    monkeypatch.setenv("pwd", "")
    assert runpy.run_path(settings.__file__)["DB_CONNECTION_STRING"] == ""


def test_file_logging_writes_to_the_requested_file(tmp_path):
    root = logging.getLogger()
    before, level = list(root.handlers), root.level
    root.setLevel(logging.INFO)
    log_file = tmp_path / "app.log"
    try:
        logger_module.setup_file_logging(str(log_file), logging.WARNING)
        root.info("quiet")
        root.warning("caf\u00e9")
    finally:
        for handler in [h for h in root.handlers if h not in before]:
            root.removeHandler(handler)
            handler.close()
        root.setLevel(level)

    content = log_file.read_text(encoding="utf-8")
    assert "WARNING - caf\u00e9" in content
    assert "quiet" not in content


def test_get_logger_does_not_duplicate_handlers():
    first = logger_module.get_logger("tests.once")
    assert logger_module.get_logger("tests.once") is first
    assert len(first.handlers) == 1


def test_formatter_includes_level_and_message():
    record = logging.LogRecord("app", logging.ERROR, "", 0, "boom", None, None)
    output = logger_module.CustomFormatter().format(record)
    assert "[ERROR]" in output and "boom" in output
