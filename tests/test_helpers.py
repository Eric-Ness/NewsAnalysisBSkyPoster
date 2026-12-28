"""Tests for utils.helpers, focused on the URL checks that guard against SSRF."""

import socket
from datetime import timedelta
from unittest.mock import MagicMock

import pytest

from utils import helpers


@pytest.mark.parametrize("url", [
    "https://example.com/story",
    "http://example.com:8080/story?id=1",
    "https://8.8.8.8/",
])
def test_validate_url_accepts_public_urls(url):
    assert helpers.validate_url(url) == (True, None)


@pytest.mark.parametrize("url, reason", [
    ("", "empty"),
    (None, "empty"),
    (123, "not a string"),
    ("https://example.com/" + "a" * helpers.MAX_URL_LENGTH, "maximum length"),
    ("http://[broken/", "Failed to parse"),
    ("example.com/story", "no scheme"),
    ("javascript:alert(1)", "not allowed"),
    ("file:///etc/passwd", "not allowed"),
    ("https:///story", "no domain"),
    ("https://:443/story", "empty hostname"),
])
def test_validate_url_rejects_malformed_urls(url, reason):
    valid, error = helpers.validate_url(url)
    assert valid is False
    assert reason in error


@pytest.mark.parametrize("url", [
    "http://localhost/",
    "http://LOCALHOST:8000/",
    "http://127.0.0.1/",
    "http://10.0.0.5/",
    "http://192.168.1.1:8080/",
    "http://169.254.169.254/latest/meta-data",
    # Credentials and IPv6 brackets previously hid the host from the check
    "http://user@127.0.0.1/",
    "http://user:pass@169.254.169.254/latest",
    "http://[::1]/",
    "http://[::1]:8080/",
    "http://[fe80::1]/",
])
def test_validate_url_blocks_internal_addresses(url):
    valid, error = helpers.validate_url(url)
    assert valid is False
    assert "private/internal" in error


def _resolve_to(monkeypatch, *addresses):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0)) for address in addresses
    ])


def test_public_hostname_resolving_to_private_ip_is_blocked(monkeypatch):
    _resolve_to(monkeypatch, "93.184.216.34", "10.0.0.1")
    assert helpers.is_private_ip("rebind.example.com") is True


def test_unparseable_dns_answers_are_ignored(monkeypatch):
    _resolve_to(monkeypatch, "not-an-ip", "93.184.216.34")
    assert helpers.is_private_ip("example.com") is False


def test_dns_failure_is_not_treated_as_private(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", MagicMock(side_effect=socket.gaierror))
    assert helpers.is_private_ip("missing.example.com") is False


@pytest.mark.parametrize("url, expected", [
    ("https://www.example.com/path", "example.com"),
    ("https://a.b.EXAMPLE.com:443/", "example.com"),
    ("https://news.example.co.uk/", "example.co.uk"),
    ("https://192.168.1.1:80/", "192.168.1.1"),
    ("http://intranet/", "intranet"),
    ("not a url", None),
    (None, None),
    ("http://[broken/", None),
])
def test_extract_base_domain(url, expected):
    assert (helpers.extract_base_domain(url) or None) == expected


@pytest.mark.parametrize("url, expected", [
    ("https://www.wsj.com/article", True),
    ("https://wsj.com.attacker.com/", False),
    ("https://notreally-wsj.com/", False),
    ("", False),
])
def test_is_domain_match_resists_lookalike_domains(url, expected):
    assert helpers.is_domain_match(url, [" WSJ.com "]) is expected


@pytest.mark.parametrize("url, expected", [
    ("https://example.com", True), ("example.com", False), ("http://[broken", False),
])
def test_is_valid_url(url, expected):
    assert helpers.is_valid_url(url) is expected


def test_retry_backs_off_then_succeeds(monkeypatch):
    sleep = MagicMock()
    monkeypatch.setattr(helpers.time, "sleep", sleep)
    func = MagicMock(side_effect=[OSError, OSError, "ok"])

    assert helpers.retry(func, max_attempts=3, delay=2, backoff=3) == "ok"
    assert [call.args[0] for call in sleep.call_args_list] == [2, 6]


def test_retry_raises_the_last_error(monkeypatch):
    monkeypatch.setattr(helpers.time, "sleep", MagicMock())
    func = MagicMock(side_effect=[OSError("first"), OSError("last")])
    with pytest.raises(OSError, match="last"):
        helpers.retry(func, max_attempts=2)


def test_retry_does_not_catch_unlisted_exceptions():
    func = MagicMock(side_effect=KeyError)
    with pytest.raises(KeyError):
        helpers.retry(func, exceptions=(OSError,))
    func.assert_called_once()


def test_strip_html_tags():
    assert helpers.strip_html_tags("<p>Hi <b>there</b></p>") == "Hi there"


@pytest.mark.parametrize("text, kwargs, expected", [
    ("", {}, ""),
    ("short", {"max_length": 5}, "short"),
    ("hello world", {"max_length": 6}, "hello..."),
    ("hello world", {"max_length": 6, "add_ellipsis": False}, "hello"),
])
def test_truncate_text(text, kwargs, expected):
    assert helpers.truncate_text(text, **kwargs) == expected


def test_get_date_range():
    start, end = helpers.get_date_range(3)
    assert end - start == timedelta(days=3)


def test_safe_get():
    data = {"a": [{"b": 1}]}
    assert helpers.safe_get(data, "a", 0, "b") == 1
    assert helpers.safe_get(data, "a", 5, default="none") == "none"
    assert helpers.safe_get(data, "a", 0, "b", "c") is None


def test_ensure_dir_exists_is_idempotent(tmp_path):
    target = tmp_path / "a" / "b"
    helpers.ensure_dir_exists(str(target))
    helpers.ensure_dir_exists(str(target))
    assert target.is_dir()
