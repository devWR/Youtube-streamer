import ipaddress
import re
import socket
import threading
from urllib.parse import urlsplit

from app.errors import DownloadError, ErrorCode

# Azure's platform endpoint is a public-looking address that must still be unreachable.
_AZURE_PLATFORM = ipaddress.ip_address("168.63.129.16")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_SCHEME_WITHOUT_SLASHES = re.compile(r"^[a-z][a-z0-9+.-]*:(?!\d+(?:/|$))", re.IGNORECASE)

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

    if "://" not in text:
        authority = text.split("/", 1)[0]
        if "@" in authority or _SCHEME_WITHOUT_SLASHES.match(text):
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


def install_resolver_guard() -> None:
    """Refuse any name that resolves to a non-public address, redirects included.

    Process-wide on purpose: yt-dlp opens its own connections, so the check has to sit at
    name resolution. Only the worker process calls this; there is deliberately no off switch.
    """
    global _guard_installed
    with _lock:
        if _guard_installed:
            return
        original = socket.getaddrinfo

        def guarded(host, port, *args, **kwargs):
            results = original(host, port, *args, **kwargs)
            for _family, _type, _proto, _canon, sockaddr in results:
                if not is_allowed_address(str(sockaddr[0]).split("%", 1)[0]):
                    raise DownloadError(ErrorCode.ADDRESS_NOT_ALLOWED)
            return results

        socket.getaddrinfo = guarded
        _guard_installed = True
