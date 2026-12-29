import socket
import subprocess
import sys
import textwrap

import pytest

from app.errors import DownloadError, ErrorCode
from app.urls import _check_connect, _wrap_getaddrinfo, is_allowed_address, normalize_url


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


@pytest.mark.parametrize(
    "raw",
    [
        "youtube.com/redirect?q=https://e.com/a",
        "youtube.com?u=a@b",
        "example.com:8080?x=1",
        "example.com:8080#t=5",
        "example.com/a@b",
    ],
)
def test_valid_pasted_links_are_accepted(raw):
    assert normalize_url(raw) == "https://" + raw


@pytest.mark.parametrize(
    "raw",
    ["javascript:alert(1)", "mailto:a@b.c", "user:pass@host", "user:pass@host/x?y=1"],
)
def test_bad_schemes_and_credentials_still_refused(raw):
    with pytest.raises(DownloadError) as exc:
        normalize_url(raw)
    assert exc.value.code is ErrorCode.UNSUPPORTED_SITE


@pytest.mark.parametrize(
    "raw", ["https://exa\nmple.com/a", "https://exa mple.com/a", "example.com/a\x00", "a.com/\tx"]
)
def test_control_characters_and_inner_whitespace_refused(raw):
    with pytest.raises(DownloadError) as exc:
        normalize_url(raw)
    assert exc.value.code is ErrorCode.UNSUPPORTED_SITE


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
        "::127.0.0.1",
        "::10.0.0.1",
        "::a9fe:a9fe",
        "::ffff:0:127.0.0.1",
        "fec0::1",
        "5f00::1",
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


def _answer(*ips):
    def fake(host, port, *args, **kwargs):
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))
            for ip in ips
        ]

    return fake


def test_resolver_blocks_localhost():
    with pytest.raises(DownloadError) as exc:
        _wrap_getaddrinfo(socket.getaddrinfo)("localhost", 80)
    assert exc.value.code is ErrorCode.ADDRESS_NOT_ALLOWED


def test_resolver_blocks_when_any_answer_is_private():
    with pytest.raises(DownloadError):
        _wrap_getaddrinfo(_answer("8.8.8.8", "10.0.0.5"))("mixed.example", 443)


def test_resolver_passes_all_public_answers():
    assert len(_wrap_getaddrinfo(_answer("8.8.8.8", "1.1.1.1"))("ok.example", 443)) == 2


def test_resolver_blocks_literal_private_address():
    with pytest.raises(DownloadError):
        _wrap_getaddrinfo(socket.getaddrinfo)("169.254.169.254", 80)


def test_connect_check_rules():
    s4, s6 = socket.socket(socket.AF_INET), socket.socket(socket.AF_INET6)
    try:
        with pytest.raises(DownloadError):
            _check_connect(s4, ("127.0.0.1", 80))
        with pytest.raises(DownloadError):
            _check_connect(s6, ("::1", 80, 0, 0))
        with pytest.raises(DownloadError):
            _check_connect(s4, ("localhost", 80))
        _check_connect(s4, ("8.8.8.8", 80))
        _check_connect(s6, ("2606:4700:4700::1111", 80, 0, 0))
    finally:
        s4.close()
        s6.close()
    unix = socket.socket(socket.AF_UNIX)
    try:
        _check_connect(unix, "/tmp/some.sock")
    finally:
        unix.close()


def _run_isolated(body: str) -> str:
    # Audit hooks cannot be removed, so the real guard only ever runs in a child process.
    code = (
        "import socket, asyncio\n"
        "from app.errors import DownloadError\n"
        "from app.urls import install_resolver_guard\n"
    )
    code += textwrap.dedent(body)
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=30, check=False
    )
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def test_installed_guard_refuses_loopback_every_way():
    out = _run_isolated(
        """
        srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen()
        port = srv.getsockname()[1]
        install_resolver_guard()
        results = []

        async def aio():
            await asyncio.open_connection("127.0.0.1", port)

        for name, fn in [
            ("asyncio", lambda: asyncio.run(aio())),
            ("create_connection", lambda: socket.create_connection(("127.0.0.1", port))),
            ("direct", lambda: socket.socket().connect(("127.0.0.1", port))),
            ("name", lambda: socket.create_connection(("localhost", port))),
        ]:
            try:
                fn()
                results.append(name + ":connected")
            except DownloadError as e:
                results.append(name + ":" + e.code.value)
        print(",".join(results))
        """
    )
    assert out == (
        "asyncio:address_not_allowed,create_connection:address_not_allowed,"
        "direct:address_not_allowed,name:address_not_allowed"
    )


def test_install_is_idempotent_and_leaves_unix_sockets_alone():
    out = _run_isolated(
        """
        original = socket.getaddrinfo
        install_resolver_guard()
        once = socket.getaddrinfo
        install_resolver_guard()
        assert socket.getaddrinfo is once and once is not original
        import os, tempfile
        path = os.path.join(tempfile.mkdtemp(), "s")
        srv = socket.socket(socket.AF_UNIX); srv.bind(path); srv.listen()
        c = socket.socket(socket.AF_UNIX); c.connect(path)
        print("ok")
        """
    )
    assert out == "ok"
