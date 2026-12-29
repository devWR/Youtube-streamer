import hmac
import logging
import re

from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger(__name__)

_LOGIN_HEADER = b"x-ms-client-principal-id"
_LOCAL_HOST = re.compile(rb"(localhost|127\.0\.0\.1|\[::1\])(:[0-9]{1,5})?", re.IGNORECASE)
_MAX_BODY_BYTES = 16 * 1024  # room for the longest link, also in letters of three bytes
_ERRORS = {
    403: ("forbidden", "This login may not use this app. Reload the page to sign in again."),
    404: ("not_found", "This download or address does not exist."),
    405: ("method_not_allowed", "This request is not supported."),
    413: ("request_too_large", "This request is too large."),
    421: ("wrong_host", "Without a login this app only answers at localhost or 127.0.0.1."),
    500: ("server_error", "Something went wrong on the server. Please try again."),
}
_OTHER_ERROR = ("invalid_request", "The server could not use this request.")


def error_response(status: int, headers: dict[str, str] | None = None) -> JSONResponse:
    code, message = _ERRORS.get(status, _OTHER_ERROR)
    return JSONResponse({"code": code, "message": message}, status, headers)


class GuardMiddleware:
    """Checks login, host name and body size, sets the security headers and keeps every error in
    the same form.

    The framework's own error handling sits outside of this: it would answer without the headers
    and log a traceback, which can contain a URL.
    """

    def __init__(self, app: ASGIApp, allowed_principal_id: str | None, content_policy: str):
        self._app = app
        self._allowed = allowed_principal_id and allowed_principal_id.lower().encode()
        self._headers = {
            "Content-Security-Policy": content_policy,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
        }

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        started = False

        async def send_with_headers(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                MutableHeaders(scope=message).update(self._headers)
            await send(message)

        if refused := self._refuse(scope):
            await error_response(refused)(scope, receive, send_with_headers)
            return
        body = await _read_body(receive)
        if body is None:
            return
        if len(body) > _MAX_BODY_BYTES:
            await error_response(413)(scope, receive, send_with_headers)
            return
        try:
            await self._app(scope, _replay(body, receive), send_with_headers)
        except Exception as exc:
            log.error("request failed: type=%s", type(exc).__name__)
            if not started:
                await error_response(500)(scope, receive, send_with_headers)

    def _refuse(self, scope: Scope) -> int | None:
        """The error status, when the headers alone are reason enough."""
        if scope["path"] != "/healthz":
            if self._allowed is None:
                # A website can point its own name to this computer (DNS rebinding). For the
                # browser this app would then be a part of that website.
                hosts = _header(scope, b"host")
                if len(hosts) != 1 or not _LOCAL_HOST.fullmatch(hosts[0]):
                    return 421
            elif not self._is_owner(scope):
                return 403
        return 413 if _announced_size(scope) > _MAX_BODY_BYTES else None

    def _is_owner(self, scope: Scope) -> bool:
        sent = _header(scope, _LOGIN_HEADER)
        return len(sent) == 1 and hmac.compare_digest(sent[0].lower(), self._allowed)


def _header(scope: Scope, wanted: bytes) -> list[bytes]:
    return [value for name, value in scope["headers"] if name == wanted]


def _announced_size(scope: Scope) -> int:
    try:
        return max(map(int, _header(scope, b"content-length")), default=0)
    except ValueError:
        return 0  # the bytes are counted anyway


async def _read_body(receive: Receive) -> bytes | None:
    """Stops soon after the limit. None means that the client is gone.

    Read here and not in the routes, because the framework collects a body of any size before a
    route can look at it.
    """
    body = b""
    more = True
    while more and len(body) <= _MAX_BODY_BYTES:
        message = await receive()
        if message["type"] == "http.disconnect":
            return None
        body += message.get("body", b"")
        more = message.get("more_body", False)
    return body


def _replay(body: bytes, receive: Receive) -> Receive:
    pending: Message | None = {"type": "http.request", "body": body, "more_body": False}

    async def replay() -> Message:
        nonlocal pending
        message, pending = pending, None
        # Afterwards the original still tells when the client leaves.
        return message or await receive()

    return replay
