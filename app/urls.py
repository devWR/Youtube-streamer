import ipaddress
import re
import socket
import sys
import threading
from urllib.parse import urlsplit

from app.errors import DownloadError, ErrorCode

# Azure's platform endpoint is a public-looking address that must still be unreachable.
_AZURE_PLATFORM = ipaddress.ip_address("168.63.129.16")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_EXPLICIT_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)
# "name:" at the start that is not "host:port"
_ODD_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:(?!\d+(?:[/?#]|$))", re.IGNORECASE)
_GLOBAL_V6 = ipaddress.ip_network("2000::/3")

_lock = threading.Lock()
_guard_installed = False


def _is_allowed(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address):
        # Forms that carry an IPv4 address inside must be judged by that address.
        if addr.ipv4_mapped is not None:
            return _is_allowed(addr.ipv4_mapped)
        if addr in _NAT64:
            return _is_allowed(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF))
        if addr.sixtofour is not None:
            return _is_allowed(addr.sixtofour)
        # Everything outside 2000::/3 is reserved, deprecated or an old embedding form.
        if addr not in _GLOBAL_V6:
            return False
    if addr == _AZURE_PLATFORM:
        return False
    return addr.is_global and not addr.is_multicast


def is_allowed_address(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip.strip())
    except ValueError:
        return False
    return _is_allowed(addr)


def normalize_url(raw: str) -> str:
    text = raw.strip()
    if not text:
        raise DownloadError(ErrorCode.UNSUPPORTED_SITE)

    if any(c.isspace() or c.isprintable() is False for c in text):
        raise DownloadError(ErrorCode.UNSUPPORTED_SITE)

    if not _EXPLICIT_SCHEME.match(text):
        authority = re.split(r"[/?#]", text, maxsplit=1)[0]
        if "@" in authority or _ODD_SCHEME.match(text):
            raise DownloadError(ErrorCode.UNSUPPORTED_SITE)
        text = "https://" + text

    try:
        parts = urlsplit(text)
        host = parts.hostname
        parts.port  # noqa: B018 - raises on a malformed port
    except ValueError:
        raise DownloadError(ErrorCode.UNSUPPORTED_SITE) from None

    if parts.scheme.lower() not in ("http", "https"):
        raise DownloadError(ErrorCode.UNSUPPORTED_SITE)
    if not host or parts.username is not None or parts.password is not None:
        raise DownloadError(ErrorCode.UNSUPPORTED_SITE)

    if host == "localhost" or host.endswith(".localhost"):
        raise DownloadError(ErrorCode.ADDRESS_NOT_ALLOWED)
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        return text
    if not _is_allowed(literal):
        raise DownloadError(ErrorCode.ADDRESS_NOT_ALLOWED)
    return text


def _wrap_getaddrinfo(original):
    def guarded(host, port, *args, **kwargs):
        results = original(host, port, *args, **kwargs)
        for _family, _type, _proto, _canon, sockaddr in results:
            if not is_allowed_address(str(sockaddr[0]).split("%", 1)[0]):
                raise DownloadError(ErrorCode.ADDRESS_NOT_ALLOWED)
        return results

    return guarded


def _check_connect(sock: socket.socket, address) -> None:
    if sock.family not in (socket.AF_INET, socket.AF_INET6):
        return
    # A host name here means the caller skipped Python's resolver (the C-level lookup inside
    # connect), so the resolver guard did not see it. Name-based connects through
    # socket.create_connection and asyncio always arrive here as resolved IPs.
    host = address[0] if isinstance(address, tuple) and address else None
    if not isinstance(host, str) or not is_allowed_address(host.split("%", 1)[0]):
        raise DownloadError(ErrorCode.ADDRESS_NOT_ALLOWED)


def _audit(event: str, args: tuple) -> None:
    if event == "socket.connect":
        _check_connect(args[0], args[1])


def install_resolver_guard() -> None:
    """Refuse connections to non-public addresses, redirects and literal IPs included.

    Two layers, both process-wide because yt-dlp opens its own connections: name resolution
    (socket.getaddrinfo) and the connect call itself, which also catches asyncio and direct
    connects to a literal IP that never resolve a name. Only the worker process calls this.
    There is deliberately no off switch, and the audit hook cannot be removed once added.
    """
    global _guard_installed
    with _lock:
        if _guard_installed:
            return
        socket.getaddrinfo = _wrap_getaddrinfo(socket.getaddrinfo)
        sys.addaudithook(_audit)
        _guard_installed = True
