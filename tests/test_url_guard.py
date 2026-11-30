"""Unit tests for src.url_guard (内网/保留地址黑名单)."""
import socket

import pytest

from src import url_guard
from src.url_guard import check_url


def _addr(ip: str):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return [(family, socket.SOCK_STREAM, 6, "", (ip, 80))]


@pytest.mark.parametrize(
    "url",
    [
        "",
        "file:///etc/passwd",
        "ftp://example.com/file",
        "gopher://example.com/",
        "//example.com/path",
        "http://127.0.0.1/",
        "http://localhost/",
        "http://localhost./",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://0.0.0.0/",
        "http://10.0.0.1/",
        "http://172.16.0.1/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.100.100.200/",
        "http://metadata.google.internal/",
        "http://printer.local/",
        "http://example.com:99999999/",
    ],
)
def test_blocks_non_http_and_internal_literals(url):
    assert check_url(url)


def test_allows_public_ip_literal():
    assert check_url("https://93.184.216.34/") == ""


def test_blocks_hostname_resolving_to_private(monkeypatch):
    monkeypatch.setattr(
        url_guard.socket, "getaddrinfo", lambda *a, **k: _addr("192.168.1.10")
    )

    error = check_url("https://evil.example/")

    assert "resolves to private/reserved address" in error


def test_blocks_when_any_dns_record_is_private(monkeypatch):
    monkeypatch.setattr(
        url_guard.socket,
        "getaddrinfo",
        lambda *a, **k: _addr("93.184.216.34") + _addr("10.0.0.5"),
    )

    assert check_url("https://mixed.example/") != ""


def test_allows_hostname_resolving_to_public(monkeypatch):
    monkeypatch.setattr(
        url_guard.socket, "getaddrinfo", lambda *a, **k: _addr("93.184.216.34")
    )

    assert check_url("https://example.com/") == ""


def test_allows_dns_failure_to_fail_at_request_time(monkeypatch):
    def boom(*args, **kwargs):
        raise socket.gaierror("temporary failure")

    monkeypatch.setattr(url_guard.socket, "getaddrinfo", boom)

    # DNS 临时故障不当作攻击，交给请求层报错
    assert check_url("https://example.com/") == ""


def test_blocks_backslash_in_netloc():
    assert check_url("http://example.com\\@127.0.0.1/") != ""
