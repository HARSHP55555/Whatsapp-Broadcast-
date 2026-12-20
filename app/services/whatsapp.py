"""WhatsApp Cloud API client."""

import asyncio
import random
from typing import Dict, List, Optional

import aiohttp

from app.config import settings
from app.services import meta_errors
from app.services.alerts import send_alert
from app.utils.logger import logger

_MAX_RETRY_DELAY_SECONDS = 120.0


class WhatsAppAPIError(Exception):
    """A safe representation of a failed Meta API request."""

    def __init__(
        self,
        status: int,
        error: Dict,
        retry_after: Optional[float] = None,
    ):
        self.status = status
        self.error = error
        self.code = error.get("code")
        self.subcode = error.get("error_subcode")
        self.retry_after = retry_after
        super().__init__(
            f"Meta API request failed: HTTP {status}, "
            f"code={error.get('code')}, type={error.get('type')}, "
            f"message={error.get('message')}"
        )


async def _sleep(seconds: float) -> None:
    """Backoff sleep, kept separate so tests can replace it."""
    await asyncio.sleep(seconds)


class WhatsAppService:
    """Service for interacting with WhatsApp Cloud API."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        api_version: Optional[str] = None,
    ):
        self._base_url_override = base_url
        self._token_override = token
        self._api_version_override = api_version
        self._session: Optional[aiohttp.ClientSession] = None

    @property
    def base_url(self) -> str:
        return (self._base_url_override or settings.WHATSAPP_API_BASE_URL).rstrip("/")

    @property
    def api_version(self) -> str:
        return self._api_version_override or settings.WHATSAPP_API_VERSION

    @property
    def token(self) -> str:
        """The access token, read on every request so rotation needs no restart."""
        return self._token_override or settings.WHATSAPP_API_TOKEN

    @property
    def api_url(self) -> str:
        return (
            f"{self.base_url}/{self.api_version}/"
            f"{settings.WHATSAPP_PHONE_NUMBER_ID}"
        )

    @property
    def headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or getattr(self._session, "closed", False):
            timeout = aiohttp.ClientTimeout(total=settings.WHATSAPP_API_TIMEOUT_SECONDS)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def send_text_message(self, to: str, message: str, preview_url: bool = False) -> dict:
        payload = self._message_payload(
            to,
            "text",
            {"preview_url": preview_url, "body": message},
        )
        return await self._send_request(payload)

    async def send_image(
        self,
        to: str,
        image_url: Optional[str] = None,
        image_id: Optional[str] = None,
        caption: Optional[str] = None,
    ) -> dict:
        image_data = self._media_data(image_url, image_id, "image")
        if caption:
            image_data["caption"] = caption
        return await self._send_request(self._message_payload(to, "image", image_data))

    async def send_document(
        self,
        to: str,
        document_url: Optional[str] = None,
        document_id: Optional[str] = None,
        filename: Optional[str] = None,
        caption: Optional[str] = None,
    ) -> dict:
        document_data = self._media_data(document_url, document_id, "document")
        if filename:
            document_data["filename"] = filename
        if caption:
            document_data["caption"] = caption
        return await self._send_request(
            self._message_payload(to, "document", document_data)
        )

    async def send_buttons(
        self,
        to: str,
        body_text: str,
        buttons: List[Dict[str, str]],
        header_text: Optional[str] = None,
        footer_text: Optional[str] = None,
    ) -> dict:
        if not 1 <= len(buttons) <= 3:
            raise ValueError("Interactive button messages require 1 to 3 buttons")
        interactive = {
            "type": "button",
            "body": {"text": body_text},
            "action": {
                "buttons": [
                    {
                        "type": "reply",
                        "reply": {"id": button["id"], "title": button["title"]},
                    }
                    for button in buttons
                ]
            },
        }
        if header_text:
            interactive["header"] = {"type": "text", "text": header_text}
        if footer_text:
            interactive["footer"] = {"text": footer_text}
        return await self._send_request(
            self._message_payload(to, "interactive", interactive)
        )

    async def send_list(
        self,
        to: str,
        body_text: str,
        button_text: str,
        sections: List[Dict],
        header_text: Optional[str] = None,
        footer_text: Optional[str] = None,
    ) -> dict:
        interactive = {
            "type": "list",
            "body": {"text": body_text},
            "action": {"button": button_text, "sections": sections},
        }
        if header_text:
            interactive["header"] = {"type": "text", "text": header_text}
        if footer_text:
            interactive["footer"] = {"text": footer_text}
        return await self._send_request(
            self._message_payload(to, "interactive", interactive)
        )

    async def send_template(
        self,
        to: str,
        template_name: str,
        language_code: str = "en_US",
        components: Optional[List[Dict]] = None,
        biz_opaque_callback_data: Optional[str] = None,
    ) -> dict:
        template = {"name": template_name, "language": {"code": language_code}}
        if components:
            template["components"] = components
        payload = self._message_payload(to, "template", template)
        if biz_opaque_callback_data:
            payload["biz_opaque_callback_data"] = biz_opaque_callback_data
        return await self.post_message(payload)

    async def post_message(self, payload: dict) -> dict:
        """POST a ready-made payload to /{phone_number_id}/messages."""
        return await self._send_request(payload)

    async def mark_as_read(self, message_id: str) -> dict:
        payload = {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id,
        }
        return await self._send_request(payload)

    async def subscribe_waba(self) -> dict:
        """Subscribe this app to the configured WABA as an explicit admin action."""
        return await self.graph_post(
            f"{settings.WHATSAPP_BUSINESS_ACCOUNT_ID}/subscribed_apps", json={}
        )

    async def graph_get(self, path: str, params: Optional[dict] = None) -> dict:
        """GET a Graph API path such as ``{waba_id}/message_templates``."""
        return await self._request("get", self._graph_url(path), params=params)

    async def graph_post(
        self,
        path: str,
        json: Optional[dict] = None,
        data=None,
        headers: Optional[dict] = None,
    ) -> dict:
        """POST to a Graph API path with a JSON body or raw ``data``."""
        return await self._request(
            "post", self._graph_url(path), json=json, data=data, headers=headers
        )

    async def graph_delete(self, path: str, params: Optional[dict] = None) -> dict:
        """DELETE a Graph API path."""
        return await self._request("delete", self._graph_url(path), params=params)

    async def _send_request(self, payload: dict, url: Optional[str] = None) -> dict:
        request_url = url or f"{self.api_url}/messages"
        return await self._request("post", request_url, json=payload)

    def _graph_url(self, path: str) -> str:
        return f"{self.base_url}/{self.api_version}/{path.lstrip('/')}"

    async def _request(
        self,
        method: str,
        url: str,
        json: Optional[dict] = None,
        data=None,
        params: Optional[dict] = None,
        headers: Optional[dict] = None,
    ) -> dict:
        """
        Run one Meta API call.

        Only errors that ``classify_meta_error`` calls THROTTLE are retried.
        A 5xx or a timeout is raised to the caller, because retrying a send
        can deliver the message twice.
        """
        session = await self._get_session()
        kwargs: Dict = {}
        if json is not None:
            kwargs["json"] = json
        if data is not None:
            kwargs["data"] = data
        if params:
            kwargs["params"] = params
        for attempt in range(settings.WHATSAPP_API_MAX_RETRIES + 1):
            request_headers = {"Authorization": f"Bearer {self.token}"}
            if json is not None:
                request_headers["Content-Type"] = "application/json"
            request_headers.update(headers or {})
            try:
                async with getattr(session, method)(
                    url, headers=request_headers, **kwargs
                ) as response:
                    status = response.status
                    retry_after = self._parse_retry_after(response)
                    try:
                        response_data = await response.json(content_type=None)
                    except (ValueError, aiohttp.ContentTypeError):
                        # Not JSON (for example an HTML gateway page).
                        logger.error("Meta API returned a non-JSON response")
                        if status < 500 and status != 429:
                            status = 502
                        error: Dict = {}
                    else:
                        if 200 <= status < 300:
                            return response_data
                        error = (
                            response_data.get("error", {})
                            if isinstance(response_data, dict)
                            else {}
                        )
                        if not isinstance(error, dict):
                            error = {}
            except asyncio.TimeoutError:
                logger.error("Meta API request timed out")
                raise
            except aiohttp.ClientError as exc:
                logger.error("Meta API request failed: %s", type(exc).__name__)
                raise
            self._log_meta_error(status, error)
            outcome = meta_errors.classify_meta_error(
                error.get("code"), status, error.get("error_subcode")
            )
            if outcome.kind == meta_errors.AUTH:
                await send_alert(
                    "critical",
                    "WhatsApp API authentication failed",
                    f"HTTP {status} code={error.get('code')}. "
                    "The access token is expired or invalid.",
                )
            if (
                outcome.kind != meta_errors.THROTTLE
                or attempt >= settings.WHATSAPP_API_MAX_RETRIES
            ):
                raise WhatsAppAPIError(status, error, retry_after=retry_after)
            await _sleep(self._retry_delay(attempt, outcome, retry_after))
        raise RuntimeError("Meta API retry loop exited unexpectedly")

    @staticmethod
    def _retry_delay(
        attempt: int,
        outcome: meta_errors.MetaErrorClass,
        retry_after: Optional[float],
    ) -> float:
        """Exponential backoff with jitter. ``Retry-After`` is a lower bound."""
        base = max(outcome.defer_seconds, 1) * (2 ** attempt)
        delay = base * random.uniform(1.0, 1.5)
        if retry_after is not None:
            delay = max(delay, retry_after)
        return min(delay, _MAX_RETRY_DELAY_SECONDS)

    @staticmethod
    def _parse_retry_after(response) -> Optional[float]:
        headers = getattr(response, "headers", None)
        if not headers:
            return None
        try:
            value = float(headers.get("Retry-After"))
        except (TypeError, ValueError):
            return None
        return value if value >= 0 else None

    @staticmethod
    def _message_payload(to: str, message_type: str, content: dict) -> dict:
        return {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": message_type,
            message_type: content,
        }

    @staticmethod
    def _media_data(url: Optional[str], media_id: Optional[str], media_type: str) -> dict:
        if bool(url) == bool(media_id):
            raise ValueError(f"Provide exactly one {media_type} URL or media ID")
        return {"link": url} if url else {"id": media_id}

    @staticmethod
    def _log_meta_error(status: int, error: Dict) -> None:
        logger.error(
            "Meta API error: HTTP %s code=%s type=%s message=%s fbtrace_id=%s",
            status,
            error.get("code"),
            error.get("type"),
            error.get("message"),
            error.get("fbtrace_id"),
        )
