"""
Alerting
Writes a log line and optionally posts to a Slack-compatible webhook.
"""
import logging

import aiohttp

from app.config import settings
from app.utils.logger import logger

_LEVELS = {
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
}
_MAX_DETAIL_LENGTH = 1000
_POST_TIMEOUT_SECONDS = 5


async def send_alert(severity: str, title: str, detail: str = "") -> None:
    """
    Raise an operational alert. Never raises.

    Callers must not put phone numbers or message text in title or detail.
    """
    try:
        detail = (detail or "")[:_MAX_DETAIL_LENGTH]
        level = _LEVELS.get((severity or "").lower(), logging.WARNING)
        logger.log(level, "ALERT [%s] %s %s", severity, title, detail)

        url = settings.ALERT_WEBHOOK_URL
        if not url:
            return
        text = f"[{severity}] {title}"
        if detail:
            text += f"\n{detail}"
        timeout = aiohttp.ClientTimeout(total=_POST_TIMEOUT_SECONDS)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json={"text": text}) as response:
                if response.status >= 400:
                    logger.warning("Alert webhook returned HTTP %s", response.status)
    except Exception as e:  # alerting must never break the caller
        try:
            logger.warning("Alert delivery failed: %s", type(e).__name__)
        except Exception:
            pass