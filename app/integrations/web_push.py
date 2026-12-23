"""Best-effort Web Push delivery for durable in-app notifications."""

from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

from app import db
from app.config import settings
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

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


def ensure_web_push_configuration() -> bool:
    configured = (
        settings.web_push_vapid_public_key,
        settings.web_push_vapid_private_key,
        settings.web_push_vapid_subject,
    )
    if all(configured):
        return True
    if any(configured):
        logger.error(
            "Web Push is disabled because only some VAPID settings are configured."
        )
        return False

    key_path = Path(settings.data_dir) / "webpush-vapid-private.pem"
    try:
        descriptor = os.open(
            key_path,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o600,
        )
    except FileExistsError:
        pass
    else:
        private_key = ec.generate_private_key(ec.SECP256R1())
        pem = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        with os.fdopen(descriptor, "wb") as key_file:
            key_file.write(pem)

    try:
        key_path.chmod(0o600)
        private_key = serialization.load_pem_private_key(
            key_path.read_bytes(),
            password=None,
        )
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeError(
            f"Could not load the persisted Web Push key at {key_path}."
        ) from exc
    if (
        not isinstance(private_key, ec.EllipticCurvePrivateKey)
        or not isinstance(private_key.curve, ec.SECP256R1)
    ):
        raise RuntimeError(f"The persisted Web Push key at {key_path} is not P-256.")

    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    settings.web_push_vapid_private_key = str(key_path)
    settings.web_push_vapid_public_key = (
        base64.urlsafe_b64encode(public_key).decode("ascii").rstrip("=")
    )
    settings.web_push_vapid_subject = (
        settings.public_base_url.rstrip("/") or "mailto:webpush@localhost"
    )
    logger.info("Web Push VAPID key is ready from the persistent data directory.")
    return True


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
        body = str(item["body"] or "").strip()
        context = [
            f"From {item['actor_name']}" if item["actor_name"] else "",
            f"Task: {item['task_title']}" if item["task_title"] else "",
        ]
        context_text = " · ".join(value for value in context if value)
        if context_text:
            body = f"{body}\n{context_text}" if body else context_text
        payload = {
            "notification_id": str(item["notification_id"]),
            "title": str(item["title"])[:160],
            "body": body[:320],
            "created_at": str(item["created_at"]),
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
