"""
Campaign worker.

Run it as its own process: ``python -m app.workers.campaign_worker``.

One worker is active at a time (a lease lock in ``worker_locks``; extra
workers stand by). Each step claims one recipient, applies the gates (circuit
breaker, eligibility, send window, per-recipient pacing, daily budget, global
rate), sends, and records the outcome. Nothing is sent while
``OUTBOUND_ENABLED`` is false or the circuit breaker is open.
"""
import asyncio
import signal
import uuid
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Dict, Optional

from pymongo.errors import DuplicateKeyError

from app.config import settings
from app.models.schemas import COL_CONTACTS, COL_WORKER_LOCKS
from app.services import account_events, campaigns, outbound
from app.services.database import Database
from app.services.rate_limiter import (
    RateLimiter,
    budget_allows,
    in_send_window,
    next_window_start,
    recipient_wait_seconds,
)
from app.services.whatsapp import WhatsAppService
from app.utils.clock import utcnow
from app.utils.logger import logger
from app.utils.phone import normalize_e164, to_wa_id

LOCK_NAME = "campaign_worker"
LOCK_TTL_SECONDS = 60
MAINTENANCE_INTERVAL_SECONDS = 30
ACCOUNT_SYNC_INTERVAL_SECONDS = 3600
TEMPLATE_RESYNC_INTERVAL_SECONDS = 600

# run_once results
DISABLED = "disabled"
STANDBY = "standby"
CIRCUIT_OPEN = "circuit_open"
IDLE = "idle"
PROCESSED = "processed"

Sleep = Callable[[float], Awaitable[None]]


async def acquire_lock(
    name: str, owner: str, ttl_seconds: float, now: datetime
) -> bool:
    """Take or renew a lease lock. Returns True if ``owner`` holds it."""
    locks = Database.collection(COL_WORKER_LOCKS)
    lease_until = now + timedelta(seconds=ttl_seconds)
    try:
        await locks.insert_one(
            {"_id": name, "owner": owner, "lease_until": lease_until,
             "updated_at": now}
        )
        return True
    except DuplicateKeyError:
        pass
    taken = await locks.find_one_and_update(
        {"_id": name, "$or": [{"owner": owner}, {"lease_until": {"$lte": now}}]},
        {"$set": {"owner": owner, "lease_until": lease_until, "updated_at": now}},
    )
    return taken is not None


async def release_lock(name: str, owner: str, now: datetime) -> None:
    """Give up the lock early so another worker can take over."""
    await Database.collection(COL_WORKER_LOCKS).update_one(
        {"_id": name, "owner": owner}, {"$set": {"lease_until": now}}
    )


class CampaignWorker:
    """Sends queued campaign recipients one at a time."""

    def __init__(
        self,
        whatsapp: Optional[WhatsAppService] = None,
        limiter: Optional[RateLimiter] = None,
        sleep: Sleep = asyncio.sleep,
        worker_id: Optional[str] = None,
    ):
        self.whatsapp = whatsapp or WhatsAppService()
        self.limiter = limiter or RateLimiter()
        self.worker_id = worker_id or uuid.uuid4().hex
        self._sleep = sleep
        self._stop = asyncio.Event()
        self._last_maintenance: Optional[datetime] = None
        self._last_account_sync: Optional[datetime] = None
        self._last_template_resync: Optional[datetime] = None

    def stop(self) -> None:
        """Ask the loop to finish the current recipient and exit."""
        self._stop.set()

    # Loop --------------------------------------------------------------

    async def run(self) -> None:
        """Run until ``stop()`` is called."""
        logger.info("Campaign worker started")
        try:
            while not self._stop.is_set():
                try:
                    result = await self.run_once()
                    if result == IDLE:
                        await self._sync_account()
                except Exception as exc:  # keep the worker alive
                    logger.error("Campaign worker step failed: %s", type(exc).__name__)
                    result = IDLE
                if result != PROCESSED:
                    await self._wait(settings.WORKER_POLL_INTERVAL_SECONDS)
        finally:
            await release_lock(LOCK_NAME, self.worker_id, utcnow())
            await self.whatsapp.close()
            logger.info("Campaign worker stopped")

    async def _wait(self, seconds: float) -> None:
        """Sleep, but wake early when stopping."""
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _sync_account(self) -> None:
        """Refresh the messaging limit and quality hourly. Never raises."""
        now = self.limiter.now()
        last = self._last_account_sync
        if last and (now - last).total_seconds() < ACCOUNT_SYNC_INTERVAL_SECONDS:
            return
        self._last_account_sync = now
        try:
            await account_events.sync_account_state(self.whatsapp)
        except Exception as exc:
            logger.warning("Account state sync failed: %s", type(exc).__name__)

    async def _maintenance(self, now: datetime) -> None:
        last = self._last_maintenance
        if last and (now - last).total_seconds() < MAINTENANCE_INTERVAL_SECONDS:
            return
        self._last_maintenance = now
        await campaigns.recover_stale_leases(now)
        await campaigns.sweep_stale_unknown(now)
        await campaigns.finalize_campaigns()

    async def _resync_templates(self, now: datetime) -> None:
        """Ask the template service to resync after a template error. Never raises."""
        last = self._last_template_resync
        if last and (now - last).total_seconds() < TEMPLATE_RESYNC_INTERVAL_SECONDS:
            return
        self._last_template_resync = now
        try:
            from app.services import templates

            sync = getattr(templates, "sync_templates", None)
            if sync is not None:
                await sync()
        except Exception as exc:
            logger.warning("Template resync failed: %s", type(exc).__name__)

    # One step ----------------------------------------------------------

    async def run_once(self) -> str:
        """
        Process at most one recipient.

        Returns ``disabled``, ``standby``, ``circuit_open``, ``idle`` or
        ``processed``.
        """
        if not settings.OUTBOUND_ENABLED:
            return DISABLED
        now = self.limiter.now()
        if not await acquire_lock(LOCK_NAME, self.worker_id, LOCK_TTL_SECONDS, now):
            return STANDBY
        if await account_events.is_circuit_open():
            return CIRCUIT_OPEN
        await self._maintenance(now)
        recipient = await campaigns.claim_next_recipient(now)
        if recipient is None:
            await campaigns.finalize_campaigns()
            return IDLE
        await self._process(recipient, now)
        return PROCESSED

    async def _process(self, recipient: Dict, now: datetime) -> None:
        campaign = await campaigns.get_campaign(recipient["campaign_id"])
        if campaign is None or campaign["status"] == campaigns.CAMPAIGN_CANCELLED:
            await campaigns.cancel_recipient(recipient)
            return
        if campaign["status"] != campaigns.CAMPAIGN_RUNNING:
            await campaigns.requeue_recipient(recipient)  # paused meanwhile
            return
        contact = await Database.collection(COL_CONTACTS).find_one(
            {"_id": recipient["contact_id"]}
        )
        if contact is None:
            await campaigns.skip_recipient(recipient, "contact_missing")
            return
        template = await campaigns.resolve_template(
            campaign["template_name"], contact.get("language"),
            campaign["default_language"],
        )
        params = recipient.get("params") or {}
        ok, reason = outbound.check_eligibility(contact, template, now, params)
        if ok and not await self._pass_rate_gates(recipient, contact, template, now):
            return
        if not ok:
            # The send call reports the same reason as a skip or a deferral.
            outcome = await outbound.send_template_message(
                contact, template or {}, params, campaign["_id"], recipient["_id"],
                whatsapp=self.whatsapp, now=now,
            )
            await self._apply(recipient, outcome, now)
            return
        wait = self.limiter.token_wait()
        if wait > 0:
            await self._sleep(wait)
            self.limiter.token_wait()
        outcome = await outbound.send_template_message(
            contact, template, params, campaign["_id"], recipient["_id"],
            whatsapp=self.whatsapp,
            before_send=lambda: campaigns.mark_send_started(recipient),
            attempt=int(recipient.get("attempts") or 0) + 1,
            now=now,
        )
        await self._apply(recipient, outcome, now)

    async def _pass_rate_gates(
        self, recipient: Dict, contact: Dict, template: Dict, now: datetime
    ) -> bool:
        """
        Window, pacing and daily budget. Defers the recipient and returns False
        when one of them blocks. Deferring does not use up an attempt.
        """
        if campaigns.is_marketing(template):
            tz = contact.get("timezone")
            if not in_send_window(now, tz):
                await campaigns.defer_recipient(
                    recipient, next_window_start(now, tz), "outside_send_window"
                )
                return False
        pacing = recipient_wait_seconds(contact, now)
        if pacing > 0:
            await campaigns.defer_recipient(
                recipient, now + timedelta(seconds=pacing), "recipient_pacing"
            )
            return False
        to = to_wa_id(normalize_e164(contact["phone_e164"]))
        allowed, budget = await budget_allows(now, to)
        if not allowed:
            retry_at = budget.retry_at or now + timedelta(minutes=15)
            await campaigns.defer_recipient(recipient, retry_at, "daily_limit")
            return False
        return True

    async def _apply(
        self, recipient: Dict, outcome: outbound.SendOutcome, now: datetime
    ) -> None:
        """Record a send outcome on the recipient row."""
        result = outcome.result
        if outcome.resync_templates:
            await self._resync_templates(now)
        if result == outbound.ACCEPTED:
            await campaigns.accept_recipient(recipient, outcome.wamid)
        elif result == outbound.SKIPPED:
            await campaigns.skip_recipient(recipient, outcome.reason or "skipped")
        elif result == outbound.UNKNOWN:
            await campaigns.mark_unknown(recipient, outcome.error)
        elif result == outbound.REQUEUE:
            await campaigns.requeue_recipient(recipient, outcome.retry_at, outcome.error)
        elif result == outbound.DEFERRED:
            attempts = int(recipient.get("attempts") or 0)
            if outcome.error and attempts >= outbound.MAX_ATTEMPTS:
                error = {**outcome.error, "details": "max attempts reached"}
                await campaigns.fail_recipient(recipient, error)
            else:
                await campaigns.defer_recipient(
                    recipient, outcome.retry_at or now, outcome.reason or "deferred",
                    outcome.error,
                )
        elif result == outbound.ABORTED:
            return  # the claim was lost; whoever holds it now owns the row
        else:
            await campaigns.fail_recipient(recipient, outcome.error)


def _install_signal_handlers(worker: CampaignWorker) -> None:
    loop = asyncio.get_running_loop()
    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, worker.stop)
        except NotImplementedError:  # Windows event loops
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(worker.stop))


async def _run() -> None:
    settings.validate_whatsapp_configuration()
    database = Database()
    await database.connect()
    worker = CampaignWorker()
    _install_signal_handlers(worker)
    if not settings.OUTBOUND_ENABLED:
        logger.warning("OUTBOUND_ENABLED is false: the worker will not send")
    try:
        await worker.run()
    finally:
        await database.close()


def main() -> None:
    """Entry point: ``python -m app.workers.campaign_worker``."""
    asyncio.run(_run())


if __name__ == "__main__":
    main()
