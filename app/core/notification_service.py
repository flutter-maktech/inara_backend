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

log = logging.getLogger(__name__)

# Must match the Prisma `NotificationType` enum
NotificationType = Literal["INFO", "SUCCESS", "WARNING", "ERROR", "REMINDER"]


def sanitize_phone_number(phone: str) -> str:
    """
    Sanitize phone number to international E.164 digits format (without '+').
    Qatar numbers are 8 digits (starting with 3, 5, 6, 7) -> prepends 974.
    Bangladesh numbers starting with 01 (10 to 12 digits) -> prepends 88 (e.g. 8801...).
    Already formatted numbers with country codes are kept as-is.
    """
    if not phone:
        return ""
    digits = re.sub(r"\D", "", phone)
    if digits.startswith("00"):
        digits = digits[2:]
    # Qatar local mobile numbers (8 digits starting with 3, 5, 6, 7).
    # If user typed a single leading 0 (e.g. 055501234), strip it.
    if len(digits) == 9 and digits.startswith("0") and digits[1] in "3567":
        digits = digits[1:]
    if len(digits) == 8:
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
                _send_whatsapp(user, title, message, counters)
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
        await prisma.notification.create(data=payload)
        counters.sent_app += 1
    except Exception as exc:
        log.error("In-app notification failed for user %s: %s", user.id, exc)
        counters.failed += 1


def _extract_template_body(message: str) -> str:
    """
    Extract clean notification content if caller pasted the approved template text:
    'Hello {{1}}, a message from Inara Yoga.\n\n<content>\n\nIf you have any questions...'
    """
    if not message:
        return ""
    text = message.strip()
    if "Hello " in text and "a message from Inara Yoga" in text:
        parts = [p.strip() for p in text.split("\n\n") if p.strip()]
        if parts and "Hello " in parts[0] and "Inara Yoga" in parts[0]:
            parts = parts[1:]
        if parts and ("If you have any questions" in parts[-1] or "seeing you at the studio" in parts[-1]):
            parts = parts[:-1]
        if parts:
            text = "\n\n".join(parts).strip()
    return text


def sanitize_template_param(text: str) -> str:
    """
    Meta WhatsApp Cloud API rule for positional template parameters:
    'Param text cannot have new-line/tab characters or more than 4 consecutive spaces'.
    Replaces newlines and tabs with clean spacing/punctuation
    and collapses multiple spaces so Meta never rejects the message with error 132018.
    """
    if not text:
        return ""
    clean = text.replace("\r", "")
    lines = [line.strip() for line in clean.split("\n") if line.strip()]
    formatted_lines = []
    for l in lines:
        if l and l[-1] not in (".", "!", "?", ":", ",", ";", "-"):
            formatted_lines.append(l + ".")
        else:
            formatted_lines.append(l)
    clean = " ".join(formatted_lines)
    clean = re.sub(r"\t+", " ", clean)
    clean = re.sub(r" {2,}", " ", clean)
    return clean.strip()


def clean_recipient_name(raw_name: str) -> str:
    """
    Format recipient name for WhatsApp templates (e.g. {{1}}).
    Strips titles (Md., Mr., Dr.) and resolves dot-separated words so Meta's
    anti-phishing filter never misidentifies names like 'Md.Tayob' as URLs/domains.
    Extracts the clean first name (e.g. 'Tayob').
    """
    if not raw_name:
        return "Member"
    cleaned = re.sub(r"^(md|mr|mrs|dr|ms)\.?\s*", "", raw_name.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\.(?=[a-zA-Z])", ". ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    parts = cleaned.split()
    if parts:
        return parts[0].capitalize()
    return "Member"


async def _send_whatsapp(
    user: Any,
    title: str,
    message: str,
    counters: "_Counter",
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
        default_template = getattr(settings, "WHATSAPP_DEFAULT_TEMPLATE_NAME", None)
        default_lang = getattr(settings, "WHATSAPP_DEFAULT_TEMPLATE_LANG", "en")

        if default_template:
            # 1. Recipient name for {{1}}
            name = getattr(user, "name", None) or getattr(user, "firstName", None) or ""
            recipient_name = clean_recipient_name(name)

            # 2. Notification content for {{2}}
            # Meta Error 132018: Positional params CANNOT have newlines, tabs, or 4+ spaces
            body_text = _extract_template_body(message)
            generic_titles = ("inara", "inara yoga", "notification from inara", "notification from inara yoga")
            if title and title.strip() and title.strip().lower() not in generic_titles:
                body_text = f"{title.strip()}: {body_text}" if body_text else title.strip()
            body_text = sanitize_template_param(body_text) or "Please check the Inara Yoga app for updates."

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
        body_text = sanitize_template_param(_extract_template_body(message)) or "Please check the Inara Yoga app for updates."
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
]