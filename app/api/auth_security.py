"""Browser JSON mutation boundary; runs before FastAPI parses sensitive bodies."""

from fastapi import Request
from starlette._utils import get_route_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.exception_handlers import error_response
from app.core.config import Settings
from app.services.errors import ServiceError

BODYLESS_AUTH_MUTATIONS = frozenset(("/api/v1/auth/logout", "/api/v1/me/sessions/revoke-others"))
REGISTRATION_MUTATIONS = frozenset(("/api/v1/auth/register", "/api/v1/auth/verify-email"))
AUTH_MUTATIONS = BODYLESS_AUTH_MUTATIONS | REGISTRATION_MUTATIONS | {"/api/v1/auth/login"}
MAX_AUTH_BODY_BYTES = 16_384


class AuthSecurityMiddleware:
    def __init__(self, app: ASGIApp, settings: Settings):
        self.app = app
        self.settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = get_route_path(scope) if scope["type"] == "http" else ""
        private_mutation = (
            path.startswith("/api/v1/workspace/items")
            or path.startswith("/api/v1/watchlists")
            or path.startswith("/api/v1/practice")
        ) and scope.get("method") in {
            "POST",
            "PUT",
            "DELETE",
        }
        public_research = (
            path
            in {
                "/api/v1/research/factors",
                "/api/v1/research/backtest",
                "/api/v1/research/market-screen",
                "/api/v1/research/portfolio-backtest",
            }
            and scope.get("method") == "POST"
        )
        auth_mutation = path in AUTH_MUTATIONS and scope.get("method") == "POST"
        if scope["type"] != "http" or not (private_mutation or public_research or auth_mutation):
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        origins = request.headers.getlist("origin")
        csrf_headers = request.headers.getlist("x-csrf-protection")
        if not public_research and (
            len(origins) != 1
            or origins[0] not in self.settings.auth_allowed_origins
            or csrf_headers != ["1"]
        ):
            await error_response(request, 403, "CSRF_REJECTED", "請求來源或 CSRF header 不正確。")(
                scope, receive, send
            )
            return
        content_types = request.headers.getlist("content-type")
        if (
            len(content_types) != 1
            or content_types[0].split(";", 1)[0].strip().lower() != "application/json"
        ):
            await error_response(request, 415, "JSON_REQUIRED", "請使用 application/json。")(
                scope, receive, send
            )
            return

        if path == "/api/v1/auth/login" or path in REGISTRATION_MUTATIONS:
            # Trust only the ASGI peer, already normalized by a configured trusted proxy.
            peer = request.client.host if request.client else "unknown"
            try:
                limiter = (
                    request.app.state.registration_limiter
                    if path in REGISTRATION_MUTATIONS
                    else request.app.state.login_limiter
                )
                limiter.check_ip(peer)
            except ServiceError as error:
                response = error_response(request, error.status_code, error.code, error.message)
                if error.status_code == 429:
                    response.headers["Retry-After"] = "60"
                await response(scope, receive, send)
                return

        # Bound actual bytes, including chunked bodies and deceptive Content-Length.
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > (
                131_072 if path.startswith("/api/v1/workspace/items") else MAX_AUTH_BODY_BYTES
            ):
                await error_response(request, 413, "BODY_TOO_LARGE", "請求內容超過大小限制。")(
                    scope, receive, send
                )
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break
        if auth_mutation and path in BODYLESS_AUTH_MUTATIONS and body:
            await error_response(request, 422, "BODY_NOT_ALLOWED", "此操作不接受 request body。")(
                scope, receive, send
            )
            return
        body_sent = False

        async def replay() -> Message:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)
