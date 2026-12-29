import hmac
import logging

from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger(__name__)

_LOGIN_HEADER = b"x-ms-client-principal-id"
_ERRORS = {
    403: ("forbidden", "This login may not use this app. Reload the page to sign in again."),
    404: ("not_found", "This download or address does not exist."),
    405: ("method_not_allowed", "This request is not supported."),
    500: ("server_error", "Something went wrong on the server. Please try again."),
}
_OTHER_ERROR = ("invalid_request", "The server could not use this request.")


def error_response(status: int, headers: dict[str, str] | None = None) -> JSONResponse:
    code, message = _ERRORS.get(status, _OTHER_ERROR)
    return JSONResponse({"code": code, "message": message}, status, headers)


class GuardMiddleware:
    """Checks the login, sets the security headers and keeps every error in the same form.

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

        if scope["path"] != "/healthz" and not self._is_allowed(scope):
            await error_response(403)(scope, receive, send_with_headers)
            return
        try:
            await self._app(scope, receive, send_with_headers)
        except Exception as exc:
            log.error("request failed: type=%s", type(exc).__name__)
            if not started:
                await error_response(500)(scope, receive, send_with_headers)

    def _is_allowed(self, scope: Scope) -> bool:
        if self._allowed is None:
            return True
        sent = [value for name, value in scope["headers"] if name == _LOGIN_HEADER]
        return len(sent) == 1 and hmac.compare_digest(sent[0].lower(), self._allowed)
