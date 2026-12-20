"""
Fake Meta Graph API server for tests (never talks to the network).

An aiohttp ``TestServer`` serving the routes the app uses. Route names:

====================  ==============================================
name                  request
====================  ==============================================
messages              POST /{v}/{phone}/messages
phone                 GET  /{v}/{phone}
waba                  GET  /{v}/{waba}
object                GET  /{v}/{other id} (for example a template id)
phone_numbers         GET  /{v}/{waba}/phone_numbers
subscribed_apps_get   GET  /{v}/{waba}/subscribed_apps
subscribed_apps_post  POST /{v}/{waba}/subscribed_apps
templates_get         GET  /{v}/{waba}/message_templates
templates_post        POST /{v}/{waba}/message_templates
templates_delete      DELETE /{v}/{waba}/message_templates
debug_token           GET  /{v}/debug_token
uploads               POST /{v}/{app}/uploads
upload_session        POST /{v}/upload:{id}
====================  ==============================================

Inject behavior per route with ``queue_response`` (one-shot, FIFO) or
``set_handler`` (permanent). Every request is recorded in ``requests``.
"""
import itertools
import json as jsonlib
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional

from aiohttp import web
from aiohttp.test_utils import TestServer

ROUTES = (
    "messages",
    "phone",
    "waba",
    "object",
    "phone_numbers",
    "subscribed_apps_get",
    "subscribed_apps_post",
    "templates_get",
    "templates_post",
    "templates_delete",
    "debug_token",
    "uploads",
    "upload_session",
)

REQUIRED_SCOPES = ["whatsapp_business_messaging", "whatsapp_business_management"]


@dataclass
class RecordedRequest:
    """One request seen by the fake server."""

    route: str
    method: str
    path: str
    query: Dict[str, str]
    headers: Dict[str, str]
    json: Any
    body: bytes


@dataclass
class _Queued:
    status: int
    json: Any = None
    text: Optional[str] = None
    headers: Dict[str, str] = field(default_factory=dict)


Handler = Callable[[web.Request], Awaitable[Any]]


class FakeMeta:
    """A fake Meta Graph API, configured with the ids the app uses."""

    def __init__(
        self,
        phone_number_id: str = "1234567890",
        waba_id: str = "9876543210",
        app_id: str = "555000111",
    ):
        self.phone_number_id = phone_number_id
        self.waba_id = waba_id
        self.app_id = app_id
        self.expected_token: Optional[str] = None
        self.requests: List[RecordedRequest] = []
        self.templates: List[dict] = []
        self.sent_messages: List[dict] = []
        self._queues: Dict[str, Deque[_Queued]] = defaultdict(deque)
        self._handlers: Dict[str, Handler] = {}
        self._counter = itertools.count(1)
        self._server: Optional[TestServer] = None

    # Lifecycle -------------------------------------------------------

    async def start(self) -> str:
        """Start the server and return its base URL (no trailing slash)."""
        app = web.Application()
        add = app.router.add_route
        add("GET", "/{v}/debug_token", self._route("debug_token"))
        add("POST", "/{v}/upload:{sid}", self._route("upload_session"))
        add("POST", "/{v}/{id}/messages", self._route("messages"))
        add("POST", "/{v}/{id}/uploads", self._route("uploads"))
        add("GET", "/{v}/{id}/phone_numbers", self._route("phone_numbers"))
        add("GET", "/{v}/{id}/subscribed_apps", self._route("subscribed_apps_get"))
        add("POST", "/{v}/{id}/subscribed_apps", self._route("subscribed_apps_post"))
        add("GET", "/{v}/{id}/message_templates", self._route("templates_get"))
        add("POST", "/{v}/{id}/message_templates", self._route("templates_post"))
        add("DELETE", "/{v}/{id}/message_templates", self._route("templates_delete"))
        add("GET", "/{v}/{id}", self._route_by_id)
        self._server = TestServer(app)
        await self._server.start_server()
        return str(self._server.make_url("")).rstrip("/")

    async def stop(self) -> None:
        if self._server is not None:
            await self._server.close()
            self._server = None

    # Test controls ---------------------------------------------------

    def queue_response(
        self,
        route: str,
        status: int,
        json: Any = None,
        *,
        text: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        """Answer the next request on ``route`` with this response."""
        self._check_route(route)
        self._queues[route].append(_Queued(status, json, text, headers or {}))

    def set_handler(self, route: str, handler: Handler) -> None:
        """
        Replace the default behavior of ``route``.

        The handler takes the aiohttp request and returns a ``web.Response``
        or a ``(status, json)`` tuple. Queued responses still win.
        """
        self._check_route(route)
        self._handlers[route] = handler

    def calls(self, route: str) -> List[RecordedRequest]:
        """Requests recorded for one route."""
        return [r for r in self.requests if r.route == route]

    def error_body(self, code: int, message: str = "error", **extra) -> dict:
        """A Meta style error body."""
        error = {
            "message": message,
            "type": "OAuthException",
            "code": code,
            "fbtrace_id": "fake-trace",
        }
        error.update(extra)
        return {"error": error}

    # Request handling ------------------------------------------------

    @staticmethod
    def _check_route(route: str) -> None:
        if route not in ROUTES:
            raise ValueError(f"Unknown fake Meta route: {route}")

    def _route(self, name: str) -> Handler:
        async def handle(request: web.Request) -> web.Response:
            return await self._dispatch(name, request)

        return handle

    async def _route_by_id(self, request: web.Request) -> web.Response:
        object_id = request.match_info["id"]
        if object_id == self.phone_number_id:
            name = "phone"
        elif object_id == self.waba_id:
            name = "waba"
        else:
            name = "object"
        return await self._dispatch(name, request)

    async def _dispatch(self, name: str, request: web.Request) -> web.Response:
        body = await request.read()
        parsed = None
        if body:
            try:
                parsed = jsonlib.loads(body)
            except ValueError:
                parsed = None
        self.requests.append(
            RecordedRequest(
                route=name,
                method=request.method,
                path=request.path,
                query=dict(request.query),
                headers=dict(request.headers),
                json=parsed,
                body=body,
            )
        )
        queue = self._queues[name]
        if queue:
            return self._queued_response(queue.popleft())
        if self._token_rejected(request):
            return web.json_response(
                self.error_body(190, "Invalid OAuth access token."), status=401
            )
        handler = self._handlers.get(name)
        if handler is not None:
            return self._as_response(await handler(request))
        return self._as_response(self._default(name, request, parsed))

    def _token_rejected(self, request: web.Request) -> bool:
        if self.expected_token is None:
            return False
        header = request.headers.get("Authorization", "")
        return header.split(" ", 1)[-1] != self.expected_token

    @staticmethod
    def _queued_response(item: _Queued) -> web.Response:
        if item.text is not None:
            return web.Response(
                status=item.status, text=item.text, headers=item.headers
            )
        return web.json_response(item.json, status=item.status, headers=item.headers)

    @staticmethod
    def _as_response(result: Any) -> web.Response:
        if isinstance(result, web.Response):
            return result
        status, body = result
        return web.json_response(body, status=status)

    # Default behavior ------------------------------------------------

    def _default(self, name: str, request: web.Request, body: Any):
        return getattr(self, f"_default_{name}")(request, body)

    def _default_messages(self, request, body):
        body = body if isinstance(body, dict) else {}
        number = next(self._counter)
        wamid = f"wamid.FAKE{number:06d}"
        self.sent_messages.append(body)
        to = body.get("to", "")
        return 200, {
            "messaging_product": "whatsapp",
            "contacts": [{"input": to, "wa_id": to}],
            "messages": [{"id": wamid}],
        }

    def _phone_body(self):
        return {
            "id": self.phone_number_id,
            "display_phone_number": "+1 555 000 0000",
            "verified_name": "Test Business",
            "quality_rating": "GREEN",
            "status": "CONNECTED",
            "code_verification_status": "VERIFIED",
            "whatsapp_business_manager_messaging_limit": "TIER_250",
        }

    def _default_phone(self, request, body):
        return 200, self._phone_body()

    def _default_waba(self, request, body):
        return 200, {
            "id": self.waba_id,
            "name": "Test WABA",
            "account_review_status": "APPROVED",
            "business_verification_status": "verified",
        }

    def _default_object(self, request, body):
        return 200, {"id": request.match_info["id"], "status": "APPROVED"}

    def _default_phone_numbers(self, request, body):
        return 200, {"data": [self._phone_body()]}

    def _default_subscribed_apps_get(self, request, body):
        return 200, {
            "data": [
                {
                    "whatsapp_business_api_data": {
                        "id": self.app_id,
                        "name": "Test App",
                    },
                    "subscribed_fields": ["messages"],
                }
            ]
        }

    def _default_subscribed_apps_post(self, request, body):
        return 200, {"success": True}

    def _default_templates_get(self, request, body):
        data = self.templates
        name = request.query.get("name")
        if name:
            data = [t for t in data if t.get("name") == name]
        return 200, {"data": list(data), "paging": {}}

    def _default_templates_post(self, request, body):
        body = body if isinstance(body, dict) else {}
        template_id = f"tmpl-{next(self._counter)}"
        stored = {
            "id": template_id,
            "status": "PENDING",
            "category": body.get("category", "UTILITY"),
            "name": body.get("name"),
            "language": body.get("language"),
            "components": body.get("components", []),
        }
        self.templates.append(stored)
        return 200, {
            "id": template_id,
            "status": "PENDING",
            "category": stored["category"],
        }

    def _default_templates_delete(self, request, body):
        name = request.query.get("name")
        self.templates = [t for t in self.templates if t.get("name") != name]
        return 200, {"success": True}

    def _default_debug_token(self, request, body):
        return 200, {
            "data": {
                "app_id": self.app_id,
                "type": "SYSTEM_USER",
                "is_valid": True,
                "expires_at": 0,
                "data_access_expires_at": 0,
                "scopes": list(REQUIRED_SCOPES),
            }
        }

    def _default_uploads(self, request, body):
        return 200, {"id": f"upload:FAKESESSION{next(self._counter)}"}

    def _default_upload_session(self, request, body):
        return 200, {"h": f"4:FAKEHANDLE{next(self._counter)}"}
