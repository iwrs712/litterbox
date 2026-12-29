from __future__ import annotations

from functools import lru_cache
import logging
import uuid

import redis

from orchestrator.celery_app import celery_app
from orchestrator.config import get_settings
from orchestrator.container import Container, build_container
from orchestrator.telemetry import annotate_current_span

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def get_worker_container() -> Container:
    return build_container()


@celery_app.task(
    name="orchestrator.tasks.deliver_webhook_event",
    bind=True,
)
def deliver_webhook_event(self, webhook_id: str, payload_data: dict) -> None:
    """Deliver a single webhook attempt.

    Retry scheduling is handled here (via Celery ``self.retry``) rather than
    with a blocking ``time.sleep`` loop inside WebhookService, so worker
    threads are freed between attempts.

    Retry budget is read from the webhook's own ``retry`` config:
      - ``max_attempts`` — total attempts including the first one
      - ``interval_ms``  — fixed delay between attempts (countdown)
    """
    container = get_worker_container()
    annotate_current_span(
        **{
            "litterbox.webhook.id": webhook_id,
            "litterbox.event.type": payload_data.get("event_type", ""),
            "litterbox.attempt": self.request.retries + 1,
        }
    )
    try:
        container.webhook_service.deliver(webhook_id, payload_data)
    except Exception as exc:  # noqa: BLE001
        annotate_current_span(**{"litterbox.outcome": "retry"})
        # Fetch the webhook config to honour per-webhook retry settings.
        # If the webhook no longer exists, just log and stop.
        try:
            webhook = container.webhook_service.get_webhook(webhook_id)
        except Exception:
            logger.exception(
                "webhook not found, aborting delivery webhook_id=%s event_type=%s",
                webhook_id,
                payload_data.get("event_type", ""),
            )
            return

        max_attempts = max(webhook.retry.max_attempts, 1)
        countdown_s = webhook.retry.interval_ms / 1000

        if self.request.retries < max_attempts - 1:
            logger.warning(
                "webhook delivery failed, will retry in %.1fs "
                "webhook_id=%s attempt=%s/%s event_type=%s error=%s",
                countdown_s,
                webhook_id,
                self.request.retries + 1,
                max_attempts,
                payload_data.get("event_type", ""),
                exc,
            )
            raise self.retry(exc=exc, countdown=countdown_s, max_retries=max_attempts - 1)

        logger.error(
            "webhook delivery exhausted all %s attempts "
            "webhook_id=%s event_type=%s last_error=%s",
            max_attempts,
            webhook_id,
            payload_data.get("event_type", ""),
            exc,
            exc_info=True,
        )


_TTL_SWEEP_LOCK_KEY = "litterbox:ttl-sweep:lock"
_TTL_SWEEP_LOCK_TTL_SECONDS = 15

# Release the lock only if we still own it (the previous holder may have
# crashed and let it expire).
_RELEASE_LOCK_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""


def _acquire_lock(client: redis.Redis, key: str, token: str, ttl_seconds: int) -> bool:
    return bool(client.set(key, token, nx=True, ex=ttl_seconds))


def _release_lock(client: redis.Redis, key: str, token: str) -> None:
    try:
        client.eval(_RELEASE_LOCK_SCRIPT, 1, key, token)
    except Exception:  # noqa: BLE001
        logger.warning("failed to release ttl sweep lock key=%s", key, exc_info=True)


def run_ttl_sweep(client: redis.Redis, container: Container, token: str) -> tuple[int, int]:
    """Run one TTL sweep under a Redis lock; returns (suspended, reaped)."""
    if not _acquire_lock(client, _TTL_SWEEP_LOCK_KEY, token, _TTL_SWEEP_LOCK_TTL_SECONDS):
        logger.debug("ttl sweep skipped: another sweep holds the lock")
        return 0, 0
    try:
        suspended = container.sandbox_service.suspend_expired()
        if suspended:
            logger.info("paused %s expired sandbox(es)", suspended)
        reaped = container.sandbox_service.reap_suspended()
        if reaped:
            logger.info("deleted %s sandbox(es) past TTL retention", reaped)
        return suspended, reaped
    finally:
        _release_lock(client, _TTL_SWEEP_LOCK_KEY, token)


@celery_app.task(name="orchestrator.tasks.ttl_sweep", bind=True)
def ttl_sweep(self) -> None:
    """Periodic TTL sweep scheduled by Celery Beat.

    Runs on the worker so TTL expiry/suspension keeps working even when the
    API process is down. A Redis lock prevents overlapping sweeps when the
    schedule ticks faster than a sweep or when multiple workers are running.
    """
    settings = get_settings()
    client = redis.Redis.from_url(settings.celery.broker_url)
    token = self.request.id or uuid.uuid4().hex
    try:
        run_ttl_sweep(client, get_worker_container(), token)
    finally:
        client.close()
