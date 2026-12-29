import socket

import pytest

import app.urls as urls
from app.errors import DownloadError, ErrorCode
from app.urls import install_resolver_guard, is_allowed_address, normalize_url


def test_adds_https_and_trims():
    assert normalize_url("  youtube.com/watch?v=x ") == "https://youtube.com/watch?v=x"


def test_keeps_http_and_https():
    assert normalize_url("http://example.com/a") == "http://example.com/a"
    assert normalize_url("https://example.com/a") == "https://example.com/a"


@pytest.mark.parametrize(
    "raw",
    [
        "file:///etc/passwd",
        "ftp://example.com/x",
        "javascript:alert(1)",
        "user:pass@example.com",
        "https://user:pass@example.com/x",
        "https://user@example.com/x",
        "",
        "   ",
        "https://",
    ],
)
def test_refused_input_is_unsupported_site(raw):
    with pytest.raises(DownloadError) as exc:
        normalize_url(raw)
    assert exc.value.code is ErrorCode.UNSUPPORTED_SITE


@pytest.mark.parametrize(
    "raw",
    [
        "http://127.0.0.1/x",
        "https://10.0.0.1/",
        "http://169.254.169.254/latest",
        "http://[::1]/",
        "http://localhost/x",
        "http://LOCALHOST:8000/x",
        "localhost:8000",
        "http://[::ffff:127.0.0.1]/",
    ],
)
def test_literal_internal_hosts_are_address_not_allowed(raw):
    with pytest.raises(DownloadError) as exc:
        normalize_url(raw)
    assert exc.value.code is ErrorCode.ADDRESS_NOT_ALLOWED


def test_error_text_does_not_leak_the_url():
    with pytest.raises(DownloadError) as exc:
        normalize_url("http://10.9.8.7/secret-path")
    assert "10.9.8.7" not in str(exc.value)
    assert "secret-path" not in str(exc.value)


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
        "168.63.129.16",
        "100.64.0.1",
        "::1",
        "fd00::1",
        "::ffff:127.0.0.1",
        "::ffff:168.63.129.16",
        "224.0.0.1",
        "ff02::1",
        "0.0.0.0",
        "::",
        "64:ff9b::7f00:1",
        "64:ff9b::a9fe:a9fe",
        "2002:7f00:1::",
        "2002:a9fe:a9fe::1",
        "not-an-ip",
        "",
        "999.1.1.1",
    ],
)
def test_refused_addresses(ip):
    assert is_allowed_address(ip) is False


@pytest.mark.parametrize(
    "ip", ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "64:ff9b::808:808", "2002:808:808::"]
)
def test_allowed_addresses(ip):
    assert is_allowed_address(ip) is True


@pytest.fixture
def restore_getaddrinfo():
    original = socket.getaddrinfo
    yield original
    socket.getaddrinfo = original
    urls._guard_installed = False


def _answer(*ips):
    def fake(host, port, *args, **kwargs):
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))
            for ip in ips
        ]

    return fake


def test_guard_blocks_localhost(restore_getaddrinfo):
    install_resolver_guard()
    with pytest.raises(DownloadError) as exc:
        socket.getaddrinfo("localhost", 80)
    assert exc.value.code is ErrorCode.ADDRESS_NOT_ALLOWED


def test_guard_blocks_when_any_answer_is_private(restore_getaddrinfo):
    socket.getaddrinfo = _answer("8.8.8.8", "10.0.0.5")
    install_resolver_guard()
    with pytest.raises(DownloadError):
        socket.getaddrinfo("mixed.example", 443)


def test_guard_passes_all_public_answers(restore_getaddrinfo):
    socket.getaddrinfo = _answer("8.8.8.8", "1.1.1.1")
    install_resolver_guard()
    assert len(socket.getaddrinfo("ok.example", 443)) == 2


def test_guard_blocks_literal_private_address(restore_getaddrinfo):
    install_resolver_guard()
    with pytest.raises(DownloadError):
        socket.getaddrinfo("169.254.169.254", 80)


def test_guard_installs_only_once(restore_getaddrinfo):
    install_resolver_guard()
    wrapped = socket.getaddrinfo
    install_resolver_guard()
    assert socket.getaddrinfo is wrapped
    assert wrapped is not restore_getaddrinfo
