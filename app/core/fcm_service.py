"""
app/core/fcm_service.py
=======================
Firebase Cloud Messaging (FCM) helper for mobile push notifications.

Initializes `firebase_admin` lazily using either:
  - `settings.FIREBASE_CREDENTIALS_JSON` (raw JSON string — ideal for container env vars)
  - `settings.FIREBASE_CREDENTIALS_PATH` (path to service-account JSON file)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any, Optional

from app.core.config import settings
from app.db.db_client import prisma

log = logging.getLogger(__name__)

_firebase_app: Any = None
_firebase_init_attempted: bool = False


def _ensure_firebase_app() -> Optional[Any]:
    """Lazily initialize the default Firebase Admin app if credentials are configured."""
    global _firebase_app, _firebase_init_attempted
    if _firebase_app is not None:
        return _firebase_app
    if _firebase_init_attempted:
        return None

    _firebase_init_attempted = True

    try:
        import firebase_admin
        from firebase_admin import credentials

        if firebase_admin._apps:
            _firebase_app = firebase_admin.get_app()
            return _firebase_app

        cred = None
        raw_json = getattr(settings, "FIREBASE_CREDENTIALS_JSON", None)
        cred_path = getattr(settings, "FIREBASE_CREDENTIALS_PATH", None)

        if raw_json and raw_json.strip():
            cred_dict = json.loads(raw_json)
            cred = credentials.Certificate(cred_dict)
        elif cred_path and os.path.exists(cred_path):
            cred = credentials.Certificate(cred_path)

        if cred is None:
            log.info("FCM disabled: no FIREBASE_CREDENTIALS_JSON or valid FIREBASE_CREDENTIALS_PATH configured.")
            return None

        _firebase_app = firebase_admin.initialize_app(cred)
        log.info("Firebase Admin SDK initialized successfully for FCM.")
        return _firebase_app
    except Exception as exc:
        log.error("Failed to initialize Firebase Admin SDK: %s", exc)
        return None


def _send_multicast_sync(
    tokens: list[str],
    title: str,
    body: str,
    data: dict[str, str],
) -> list[str]:
    """
    Synchronous FCM send via firebase_admin.messaging.send_each_for_multicast.
    Returns a list of stale/unregistered tokens that should be deleted from DB.
    """
    from firebase_admin import messaging

    message = messaging.MulticastMessage(
        tokens=tokens,
        notification=messaging.Notification(
            title=title,
            body=body,
        ),
        data=data,
        android=messaging.AndroidConfig(
            priority="high",
            notification=messaging.AndroidNotification(
                channel_id="inara_high_importance_channel",
                sound="default",
            ),
        ),
        apns=messaging.APNSConfig(
            headers={"apns-priority": "10"},
            payload=messaging.APNSPayload(
                aps=messaging.Aps(
                    sound="default",
                    badge=1,
                ),
            ),
        ),
    )

    response = messaging.send_each_for_multicast(message)
    invalid_tokens: list[str] = []

    for idx, send_resp in enumerate(response.responses):
        if not send_resp.success and send_resp.exception is not None:
            exc_code = getattr(send_resp.exception, "code", "")
            exc_msg = str(send_resp.exception)
            if (
                "UNREGISTERED" in str(exc_code).upper()
                or "NOT_FOUND" in str(exc_code).upper()
                or "Requested entity was not found" in exc_msg
                or "not a valid FCM registration token" in exc_msg
            ):
                invalid_tokens.append(tokens[idx])
            else:
                log.warning("FCM send error for token %s...: %s", tokens[idx][:12], exc_msg)

    log.info(
        "FCM multicast sent=%d failed=%d invalid_cleaned=%d",
        response.success_count,
        response.failure_count,
        len(invalid_tokens),
    )
    return invalid_tokens


async def send_fcm_to_user(
    *,
    user_id: str,
    title: str,
    body: str,
    notification_type: str = "INFO",
    action_url: Optional[str] = None,
    notification_id: Optional[str] = None,
) -> None:
    """
    Send an FCM push notification to all registered devices of `user_id`.
    Gracefully no-ops if Firebase is not configured or user has no tokens.
    """
    app = _ensure_firebase_app()
    if app is None:
        return

    try:
        rows = await prisma.devicetoken.find_many(where={"userId": user_id})
        tokens = [r.token for r in rows if getattr(r, "token", None)]
        if not tokens:
            return

        payload_data: dict[str, str] = {
            "type": str(notification_type or "INFO"),
            "title": str(title or ""),
            "body": str(body or ""),
        }
        if action_url:
            payload_data["actionUrl"] = str(action_url)
        if notification_id:
            payload_data["notificationId"] = str(notification_id)

        # Run blocking firebase_admin HTTP call in worker thread
        invalid_tokens = await asyncio.to_thread(
            _send_multicast_sync,
            tokens,
            title,
            body,
            payload_data,
        )

        if invalid_tokens:
            await prisma.devicetoken.delete_many(
                where={"token": {"in": invalid_tokens}}
            )
    except Exception as exc:
        log.error("send_fcm_to_user failed for user %s: %s", user_id, exc)
