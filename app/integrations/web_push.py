"""Best-effort Web Push delivery for durable in-app notifications."""

from __future__ import annotations

import json
import logging
from urllib.parse import urlsplit

from app import db
from app.config import settings

logger = logging.getLogger(__name__)

_ALLOWED_PUSH_HOST_SUFFIXES = (
    "fcm.googleapis.com",
    "push.services.mozilla.com",
    "push.apple.com",
    "notify.windows.com",
)


class ExpiredSubscription(Exception):
    pass


class PushDeliveryError(Exception):
    def __init__(self, status_code: int | None) -> None:
        self.status_code = status_code
        super().__init__(f"Push service returned {status_code or 'no status'}")


def valid_push_endpoint(endpoint: str) -> bool:
    if not endpoint or len(endpoint) > 4096:
        return False
    try:
        parsed = urlsplit(endpoint)
        host = (parsed.hostname or "").rstrip(".").lower()
        port = parsed.port
    except ValueError:
        return False
    return bool(
        parsed.scheme == "https"
        and host
        and parsed.username is None
        and parsed.password is None
        and port in (None, 443)
        and any(
            host == suffix or host.endswith(f".{suffix}")
            for suffix in _ALLOWED_PUSH_HOST_SUFFIXES
        )
    )


def _local_target_url(target_url: str) -> str:
    target = urlsplit(target_url or "/#notifications")
    if target.scheme or target.netloc or not target.path.startswith("/"):
        return "/#notifications"
    return target.geturl()


def _send_web_push(subscription: dict[str, str], payload: dict[str, str]) -> None:
    from pywebpush import WebPushException, webpush

    try:
        webpush(
            subscription_info={
                "endpoint": subscription["endpoint"],
                "keys": {
                    "p256dh": subscription["p256dh"],
                    "auth": subscription["auth"],
                },
            },
            data=json.dumps(payload, ensure_ascii=False),
            vapid_private_key=settings.web_push_vapid_private_key,
            vapid_claims={"sub": settings.web_push_vapid_subject},
            ttl=86400,
            timeout=5,
        )
    except WebPushException as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status in (404, 410):
            raise ExpiredSubscription from exc
        raise PushDeliveryError(status) from exc


def process_web_push_outbox() -> int:
    if not (
        settings.web_push_vapid_public_key
        and settings.web_push_vapid_private_key
        and settings.web_push_vapid_subject
    ):
        return 0

    delivered = 0
    for item in db.claim_web_push_outbox(limit=5):
        payload = {
            "notification_id": str(item["notification_id"]),
            "title": str(item["title"])[:160],
            "body": str(item["body"])[:320],
            "target_url": _local_target_url(str(item["target_url"] or "")),
        }
        try:
            _send_web_push(item, payload)
        except ExpiredSubscription:
            db.delete_web_push_subscription_by_id(str(item["subscription_id"]))
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            error_code = f"{type(exc).__name__}:{status or ''}"
            logger.warning(
                "Web Push delivery failed notification_id=%s exception_type=%s status=%s",
                item["notification_id"],
                type(exc).__name__,
                status,
            )
            db.retry_web_push(str(item["outbox_id"]), error_code)
        else:
            db.mark_web_push_sent(str(item["outbox_id"]))
            delivered += 1
    return delivered
