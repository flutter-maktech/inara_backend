"""
app/core/notification_service.py
=================================
Production-grade multi-channel notification dispatcher.

The platform sends notifications through TWO concurrent channels:

  ┌────────────┬─────────────────────────────────────────────────────────────┐
  │ Channel    │ Transport                                                   │
  ├────────────┼─────────────────────────────────────────────────────────────┤
  │ APP        │ Persists a `Notification` row → drives the in-app inbox     │
  │            │ (delivered to the client via the /notifications API).       │
  │ WHATSAPP   │ WhatsApp Business Cloud API → text message to user.phone.   │
  └────────────┴─────────────────────────────────────────────────────────────┘

Design goals
────────────
* The two channels run **concurrently** (`asyncio.gather`). A slow vendor
  on WhatsApp never delays the in-app DB write, and vice versa.
* Per-channel failures are isolated — one bad recipient does NOT abort
  the batch. Every error is caught, logged, and rolled up into the
  returned summary so admins see exactly what happened.
* Per-user opt-out flags (`appNotificationsEnabled`, `whatsappNotificationsEnabled`)
  are read with `getattr(..., True)` so the dispatcher is schema-compatible —
  it works whether or not the User model exposes those columns. When the
  flags are absent (current schema), every user is treated as opted-in.
* Real WhatsApp integration via `httpx` behind a feature flag. When
  WhatsApp credentials are missing the WhatsApp send degrades to a
  no-op (logged) so dev environments never crash.

Public entry points
───────────────────
    dispatch_push_notification(...)     batch, multi-channel
    notify_user(...)                    convenience wrapper for one user
    resolve_channels(...)               normalises (app / whatsapp / both)
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Literal, Optional, Sequence

from app.db.db_client import prisma
from app.core.config import settings
from app.core.fcm_service import send_fcm_to_user

log = logging.getLogger(__name__)

# Must match the Prisma `NotificationType` enum
NotificationType = Literal["INFO", "SUCCESS", "WARNING", "ERROR", "REMINDER"]


def sanitize_phone_number(phone: str) -> str:
    """
    Sanitize phone number to international E.164 digits format (without '+').
    Qatar numbers:
      - 8 digits (starting with 3, 5, 6, 7) -> prepends 974.
      - 9 digits starting with 0 (e.g. 05... / 06...) -> strips 0 and prepends 974.
    Bangladesh numbers:
      - starting with 01 (10 to 12 digits, e.g. 01842236265) -> prepends 88.
      - already starting with 8801 -> kept as-is.
    Already formatted numbers with country codes are kept as-is.
    """
    if not phone:
        return ""
    digits = re.sub(r"\D", "", phone)
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 9 and digits.startswith("0") and digits[1] in ("3", "5", "6", "7"):
        digits = f"974{digits[1:]}"
    elif len(digits) == 8:
        digits = f"974{digits}"
    elif digits.startswith("01") and len(digits) in (10, 11, 12):
        digits = f"88{digits}"
    return digits


# ════════════════════════════════════════════════════════════════════════════
# CHANNEL RESOLVER (backward-compatible)
# ════════════════════════════════════════════════════════════════════════════

def resolve_channels(
    send_via_app: bool,
    send_via_whatsapp: bool,
    send_via_both: bool,
) -> tuple[bool, bool]:
    """
    Normalise the three-flag model used in request bodies into a clean
    (use_app, use_whatsapp) pair.

    Priority: ``send_via_both`` overrides the individual flags when True.

    Examples
    --------
        resolve_channels(True,  False, False)  -> (True,  False)
        resolve_channels(False, True,  False)  -> (False, True)
        resolve_channels(False, False, True)   -> (True,  True)
        resolve_channels(True,  True,  False)  -> (True,  True)
    """
    if send_via_both:
        return True, True
    return send_via_app, send_via_whatsapp


# ════════════════════════════════════════════════════════════════════════════
# MAIN DISPATCHER — batch, multi-channel, concurrent
# ════════════════════════════════════════════════════════════════════════════

async def dispatch_push_notification(
    *,
    users: Sequence[Any],
    title: str,
    message: str,
    notification_type: NotificationType = "INFO",
    send_via_app: bool = True,
    send_via_whatsapp: bool = False,
    action_url: Optional[str] = None,
    whatsapp_template: Optional[str] = None,
) -> dict:
    """
    Dispatch a notification to a batch of users across the requested
    channels. The two channels are scheduled as concurrent tasks — a slow
    vendor on one channel cannot delay the other.

    Parameters
    ----------
    users : list[User]
        Prisma User records. Must expose `.id` and `.phone`.
    title, message : str
        Headline + body of the notification.
    notification_type : enum
        One of INFO | SUCCESS | WARNING | ERROR | REMINDER.
    send_via_app, send_via_whatsapp : bool
        Per-channel toggles.
    action_url : str, optional
        Deep-link or URL stored on the in-app notification row.

    Returns
    -------
    dict
        Per-channel counters + a `failed` total. Safe to log / expose to
        admins. Shape::

            {
              "sentViaApp":      int,
              "sentViaWhatsApp": int,
              "skippedApp":      int,
              "skippedWhatsApp": int,
              "failed":          int,
            }
    """
    if not users:
        return _empty_summary()

    counters = _Counter()
    tasks: list[asyncio.Task] = []

    for user in users:
        if send_via_app:
            tasks.append(asyncio.create_task(
                _send_app(user, title, message, notification_type, action_url, counters)
            ))
        if send_via_whatsapp:
            tasks.append(asyncio.create_task(
                _send_whatsapp(
                    user,
                    title,
                    message,
                    counters,
                    template_override=whatsapp_template,
                )
            ))

    if tasks:
        # `return_exceptions=True` is belt-and-braces — each task already
        # catches its own errors, but this prevents a stray raise from
        # poisoning the gather call.
        await asyncio.gather(*tasks, return_exceptions=True)

    return counters.to_dict()


async def notify_user(
    *,
    user_id: str,
    title: str,
    message: str,
    notification_type: NotificationType = "INFO",
    send_via_app: bool = True,
    send_via_whatsapp: bool = False,
    action_url: Optional[str] = None,
) -> dict:
    """
    Convenience wrapper that notifies a single user — used by services
    on lifecycle events (booking confirmed, order paid, etc.).

    Fails silently (returns an empty summary) if the user does not exist,
    so a missing record never breaks the business operation.
    """
    user = await prisma.user.find_unique(where={"id": user_id})
    if not user:
        log.warning("notify_user: user %s not found — skipping notification", user_id)
        return _empty_summary()

    return await dispatch_push_notification(
        users=[user],
        title=title,
        message=message,
        notification_type=notification_type,
        send_via_app=send_via_app,
        send_via_whatsapp=send_via_whatsapp,
        action_url=action_url,
    )


# ════════════════════════════════════════════════════════════════════════════
# PRIVATE PER-CHANNEL SENDERS
# ════════════════════════════════════════════════════════════════════════════

async def _send_app(
    user: Any,
    title: str,
    message: str,
    notification_type: str,
    action_url: Optional[str],
    counters: "_Counter",
) -> None:
    """Persist the notification to the DB (drives the in-app inbox)."""
    # Respect the user's in-app preference. Schema may not define the
    # column today — getattr(..., True) treats absence as opted-in.
    enabled = getattr(user, "appNotificationsEnabled", True)
    if enabled is None:
        enabled = True
    if not enabled:
        counters.skipped_app += 1
        return

    try:
        payload: dict[str, Any] = {
            "userId":  user.id,
            "title":   title,
            "message": message,
            "type":    notification_type,
        }
        if action_url:
            payload["actionUrl"] = action_url
        created = await prisma.notification.create(data=payload)
        counters.sent_app += 1

        # Dispatch FCM mobile push notification (non-fatal if FCM is not configured or fails)
        await send_fcm_to_user(
            user_id=user.id,
            title=title,
            body=message,
            notification_type=notification_type,
            action_url=action_url,
            notification_id=getattr(created, "id", None),
        )
    except Exception as exc:
        log.error("In-app notification failed for user %s: %s", user.id, exc)
        counters.failed += 1


def clean_recipient_name(raw_name: Optional[str]) -> str:
    """
    Extract a clean first name suitable for WhatsApp template {{1}}.
    Strips titles (Md., Mr., Mrs., Dr.), splits dots, removes special chars,
    and returns a clean, capitalized single-word name.
    Falls back to 'Member' if name cannot be safely extracted.
    """
    if not raw_name:
        return "Member"
    cleaned = re.sub(r"^(md|mr|mrs|dr|ms)\.?\s*", "", raw_name.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\.(?=[a-zA-Z])", ". ", cleaned)
    cleaned = re.sub(r"[^\w\s]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    parts = [p for p in cleaned.split() if p.isalpha()]
    if parts:
        return parts[0].capitalize()
    return "Member"


def _extract_template_body(message: str, title: str = "") -> str:
    """
    Sanitize notification message body for WhatsApp template {{2}}.
    Meta rejects any parameter containing newlines (\\r, \\n), tabs (\\t),
    or 4+ consecutive spaces.
    Strips template greetings/closings if user pasted the full template text.
    Combines custom non-generic title with body using ': ' (never newlines).
    """
    text = (message or "").strip()
    if text:
        # Strip greeting if pasted (both inara_member_message and inara_yoga_utility)
        text = re.sub(r"^Hello\s+[^,]+,\s*a\s+message\s+from\s+Inara\s+Yoga\.?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(
            r"^Hi\s+[^,]+,\s*This\s+is\s+an\s+update\s+regarding\s+your\s+Inara\s+Yoga\s+account\s+and\s+bookings:?\s*",
            "",
            text,
            flags=re.IGNORECASE,
        )
        # Strip footer if pasted
        text = re.sub(r"If you have any questions.*$", "", text, flags=re.IGNORECASE | re.DOTALL)
        # Replace newlines, carriage returns, tabs with a single space
        text = re.sub(r"[\r\n\t]+", " ", text)
        # Collapse multi-spaces
        text = re.sub(r"\s{2,}", " ", text).strip()

    # Handle title if caller provided a specific custom title
    clean_title = ""
    if title:
        t = re.sub(r"[\r\n\t]+", " ", title).strip()
        t = re.sub(r"\s{2,}", " ", t)
        if t.lower() not in (
            "inara",
            "inara yoga",
            "notification from inara",
            "notification from inara yoga",
            "notification",
        ):
            clean_title = t

    if clean_title and text:
        final_body = f"{clean_title}: {text}"
    elif clean_title:
        final_body = clean_title
    elif text:
        final_body = text
    else:
        final_body = "Please check the Inara Yoga app for updates."

    # Final safeguard against any accidental newlines or excess spaces
    final_body = re.sub(r"[\r\n\t]+", " ", final_body)
    final_body = re.sub(r"\s{2,}", " ", final_body).strip()
    return final_body or "Please check the Inara Yoga app for updates."


async def _send_whatsapp(
    user: Any,
    title: str,
    message: str,
    counters: "_Counter",
    template_override: Optional[str] = None,
) -> None:
    """Send a WhatsApp Business Cloud API message (using approved template if configured)."""
    enabled = getattr(user, "whatsappNotificationsEnabled", True)
    if enabled is None:
        enabled = True
    if not enabled:
        counters.skipped_whatsapp += 1
        return

    phone: Optional[str] = getattr(user, "phone", None)
    if not phone:
        counters.skipped_whatsapp += 1
        return

    if not _whatsapp_ready():
        # Credentials missing — log and count as skipped so ops can see
        # the backlog at a glance, but don't crash dev environments.
        log.debug("WhatsApp credentials missing — would message %s | title=%r", phone, title)
        counters.skipped_whatsapp += 1
        return

    try:
        allowed_templates = {"inara_yoga_utility", "inara_member_message"}
        override = template_override.strip() if template_override and template_override.strip() else None
        if override and override not in allowed_templates:
            override = None
        default_template = override or getattr(settings, "WHATSAPP_DEFAULT_TEMPLATE_NAME", None)
        default_lang = getattr(settings, "WHATSAPP_DEFAULT_TEMPLATE_LANG", "en")

        if default_template:
            # 1. Recipient name for {{1}}
            name = getattr(user, "name", None) or getattr(user, "firstName", None) or ""
            recipient_name = clean_recipient_name(name)

            # 2. Notification content for {{2}}
            body_text = _extract_template_body(message, title=title)

            components = [
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": recipient_name},
                        {"type": "text", "text": body_text},
                    ],
                }
            ]
            await _whatsapp_send(
                phone=phone,
                template_name=default_template,
                template_language=default_lang,
                template_components=components,
            )
        else:
            await _whatsapp_send(phone=phone, title=title, message=message)

        counters.sent_whatsapp += 1
    except Exception as exc:
        err_str = str(exc)
        log.error("WhatsApp dispatch failed for %s: %s", phone, err_str)
        counters.failed += 1
        counters.errors.append(f"{phone}: {err_str}")


# ════════════════════════════════════════════════════════════════════════════
# VENDOR INTEGRATION — WhatsApp Business Cloud API
# ════════════════════════════════════════════════════════════════════════════

def _whatsapp_ready() -> bool:
    """True when WhatsApp credentials are configured in settings."""
    return bool(
        getattr(settings, "WHATSAPP_ACCESS_TOKEN", None)
        and getattr(settings, "WHATSAPP_PHONE_NUMBER_ID", None)
    )


async def _whatsapp_send(
    *,
    phone: str,
    title: str = "",
    message: str = "",
    template_name: Optional[str] = None,
    template_language: str = "en",
    template_components: Optional[list] = None,
) -> dict:
    """
    Real HTTP call to Meta's WhatsApp Cloud API.
    Supports both free-text messages and approved template messages.

    Required environment variables (read via Settings):
        WHATSAPP_PHONE_NUMBER_ID   – the business phone number ID
        WHATSAPP_ACCESS_TOKEN      – permanent system-user access token
        WHATSAPP_API_VERSION       – defaults to "v19.0"
    """
    import httpx  # local import keeps cold-start cheap when WhatsApp is unused

    access_token    = settings.WHATSAPP_ACCESS_TOKEN
    phone_number_id = settings.WHATSAPP_PHONE_NUMBER_ID
    api_version     = getattr(settings, "WHATSAPP_API_VERSION", "v19.0")

    clean_phone = sanitize_phone_number(phone)
    if not clean_phone:
        raise ValueError(f"Invalid phone number: {phone}")
    if clean_phone == "97452013171":
        raise ValueError(
            "Cannot send WhatsApp message to the studio's own sender number (+974 5201 3171). "
            "Please select a member with a personal mobile number."
        )

    url = f"https://graph.facebook.com/{api_version}/{phone_number_id}/messages"

    if template_name:
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "to": clean_phone,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": template_language},
            },
        }
        if template_components:
            # Defensive sanitization: ensure no text parameter ever contains \r, \n, \t or 4+ spaces
            for comp in template_components:
                for param in comp.get("parameters", []):
                    if param.get("type") == "text" and "text" in param:
                        val = re.sub(r"[\r\n\t]+", " ", str(param["text"]))
                        param["text"] = re.sub(r"\s{2,}", " ", val).strip()
            payload["template"]["components"] = template_components
    else:
        body = f"*{title}*\n\n{message}" if title else message
        payload = {
            "messaging_product": "whatsapp",
            "to": clean_phone,
            "type": "text",
            "text": {"body": body, "preview_url": False},
        }

    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            url,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type":  "application/json",
            },
            json=payload,
        )

    if resp.is_error:
        error_detail = resp.text
        try:
            err_data = resp.json().get("error", {})
            error_detail = (
                f"Code {err_data.get('code')}: {err_data.get('message')} "
                f"(subcode: {err_data.get('error_subcode')})"
            )
        except Exception:
            pass
        log.error("WhatsApp Graph API error for %s: %s", clean_phone, error_detail)
        raise RuntimeError(f"Meta WhatsApp API error: {error_detail}")

    return resp.json()


async def send_whatsapp_direct(
    *,
    phone: str,
    message: str = "",
    title: str = "",
    template_name: Optional[str] = None,
    template_language: Optional[str] = None,
    template_components: Optional[list] = None,
) -> dict:
    """
    Standalone helper to dispatch a WhatsApp notification to a single phone number.
    Returns a dict with success boolean and details or error message.
    """
    if not _whatsapp_ready():
        return {
            "success": False,
            "error": "WhatsApp credentials not configured.",
        }

    effective_template = template_name or getattr(settings, "WHATSAPP_DEFAULT_TEMPLATE_NAME", None)
    effective_lang = template_language or getattr(settings, "WHATSAPP_DEFAULT_TEMPLATE_LANG", "en")

    if effective_template and not template_components:
        recipient_name = clean_recipient_name(title)
        body_text = _extract_template_body(message)
        template_components = [
            {
                "type": "body",
                "parameters": [
                    {"type": "text", "text": recipient_name},
                    {"type": "text", "text": body_text},
                ],
            }
        ]

    try:
        data = await _whatsapp_send(
            phone=phone,
            title=title,
            message=message,
            template_name=effective_template,
            template_language=effective_lang,
            template_components=template_components,
        )
        return {
            "success": True,
            "data": data,
        }
    except Exception as exc:
        log.error("send_whatsapp_direct failed for %s: %s", phone, exc)
        return {
            "success": False,
            "error": str(exc),
        }


# ════════════════════════════════════════════════════════════════════════════
# INTERNAL: per-batch counter
# ════════════════════════════════════════════════════════════════════════════

class _Counter:
    """Mutable per-batch summary container."""

    __slots__ = (
        "sent_app", "sent_whatsapp",
        "skipped_app", "skipped_whatsapp",
        "failed", "errors",
    )

    def __init__(self) -> None:
        self.sent_app = 0
        self.sent_whatsapp = 0
        self.skipped_app = 0
        self.skipped_whatsapp = 0
        self.failed = 0
        self.errors: list[str] = []

    def to_dict(self) -> dict[str, Any]:
        return {
            "sentViaApp":      self.sent_app,
            "sentViaWhatsApp": self.sent_whatsapp,
            "skippedApp":      self.skipped_app,
            "skippedWhatsApp": self.skipped_whatsapp,
            "failed":          self.failed,
            "errors":          self.errors,
        }


def _empty_summary() -> dict[str, int]:
    return _Counter().to_dict()


__all__ = [
    "NotificationType",
    "resolve_channels",
    "dispatch_push_notification",
    "notify_user",
    "send_whatsapp_direct",
    "sanitize_phone_number",
    "clean_recipient_name",
]