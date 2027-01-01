"""
app/services/booking_payment_service.py
=========================================
MODULE 2 — BOOKING PAYMENTS

Handles both CLASS and COURSE bookings polymorphically.
The Booking model supports both via optional classId / courseId FKs
(only one is set per row; the other is NULL).

────────────────────────────────────────────────────────────────────────────
CLASS bookings — payment flow
────────────────────────────────────────────────────────────────────────────
  WALLET  → deduct immediately → confirm booking
  GATEWAY → initiate MyFatoorah session → booking confirmed via webhook
  PACKAGE → spend one session from a caller-CHOSEN owned package instance →
            confirm booking at 0 QAR (requires membership_id)

Membership coverage (a plan purchased from the Membership catalogue, NOT a
Package) still auto-confirms at 0 QAR with no explicit choice required — this
mirrors the "Membership" price-tag already shown in the class list.

Package coverage is intentionally NOT auto-applied. A user may hold a package
that covers this class yet prefer to keep that session for a different class
and pay this one with Wallet/Gateway instead. So when one or more of the
caller's package instances cover the class, they are surfaced on the response
as `availablePackages` and the caller must explicitly send
`payment_method="PACKAGE"` + `membership_id` to spend a session. WALLET and
GATEWAY remain available at the class's full original price regardless.

────────────────────────────────────────────────────────────────────────────
COURSE bookings — payment flow
────────────────────────────────────────────────────────────────────────────
Courses are a fully independent domain. They carry NO relationship to
Packages or Memberships whatsoever — every course booking (free courses
excepted) MUST pass through the standard payment system (WALLET or GATEWAY).
There is no 0-QAR coverage path for courses, ever.

────────────────────────────────────────────────────────────────────────────
Cancellation policy (per design)
────────────────────────────────────────────────────────────────────────────
  < 3 hours before start  → NO refund
  ≥ 3 hours before start  → full refund:
      - Paid in QAR (Wallet/Gateway)  → full amount refunded to WALLET
        (never back to the original card)
      - Paid via PACKAGE              → the spent session is restored to the
        same package instance (there is no QAR to refund)
      - Paid via MEMBERSHIP coverage  → nothing to do, the price was 0 QAR
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional, Tuple

from fastapi import HTTPException, status

from app.core.payment_service import PaymentService, make_booking_ref
from app.core.notification_service import notify_user
from app.db.db_client import prisma
from app.services.wallet_service import WalletService

logger = logging.getLogger(__name__)

CANCELLATION_WINDOW_HOURS = 3  # Refund only if cancelled >= 3h before start


class BookingPaymentService:

    # ── POST /payments/bookings/pay ───────────────────────────────────────────

    @staticmethod
    async def initiate_booking_payment(
        user_id: str,
        class_id: str,
        payment_method: str,
        membership_id: Optional[str] = None,
    ) -> dict:
        """
        Step A — Book a CLASS and pay.

        MEMBERSHIP COVERAGE (auto-applies):
        If the user holds an active membership that covers this class, the
        effective price is 0 QAR and the class is booked directly — no
        payment method needed, exactly like a free class.

        PACKAGE COVERAGE (caller must opt in):
        Owning a covering package does NOT change the price shown, and does
        NOT auto-book. If one or more owned package instances cover this
        class, they are listed under `available_packages` on every response
        from this method so the frontend can offer them as a payment choice
        alongside Wallet/Gateway. To actually spend a session, the caller
        must send payment_method="PACKAGE" together with membership_id (the
        id of the chosen package instance, taken from `available_packages`).

        WALLET  → immediate confirmation at the class's full price.
        GATEWAY → returns payment_url; booking confirmed by webhook.
        PACKAGE → confirms immediately at 0 QAR, spends one session from the
                  chosen package instance. Requires membership_id.

        0 QAR UNIVERSAL RULE:
        If the class is free or membership-covered, the booking is confirmed
        directly without routing to any payment method.
        """
        # Import here to avoid circular imports (PackageService ↔ BookingPaymentService)
        from app.services.package_service import PackageService

        payment_method = payment_method.upper()
        if payment_method not in ("WALLET", "GATEWAY", "PACKAGE"):
            raise HTTPException(
                status_code=400,
                detail="payment_method must be 'WALLET', 'GATEWAY', or 'PACKAGE'",
            )
        if payment_method == "PACKAGE" and not membership_id:
            raise HTTPException(
                status_code=400,
                detail="membership_id is required when payment_method='PACKAGE'",
            )

        # Fetch class
        cls = await prisma.classes.find_unique(where={"id": class_id})
        if not cls:
            raise HTTPException(status_code=404, detail="Class not found")
        if cls.status != "SCHEDULED":
            raise HTTPException(status_code=400, detail="Class is not available for booking")

        cls = await _release_pending_and_validate_booking(
            user_id=user_id,
            target_field="classId",
            target_id=class_id,
            entity=cls,
            entity_model=prisma.classes,
            entity_label="class",
        )

        user = await prisma.user.find_unique(where={"id": user_id})
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        # ── DETERMINE EFFECTIVE PRICE ─────────────────────────────────────────
        # NOTE: package coverage no longer zeroes this — only free / membership
        # coverage does. Package instances are listed separately below.
        base_amount = cls.price if not cls.isFree else 0.0
        effective_amount, is_covered, coverage_type = await PackageService.get_effective_class_price(
            user_id=user_id,
            class_id=class_id,
            original_price=base_amount,
        )

        # Always resolve available package options — surfaced on every branch
        # below so a paid-via-WALLET/GATEWAY response still tells the caller
        # "you could have used Package XXX instead" for next time.
        available_packages = []
        if base_amount > 0:
            available_packages = await PackageService.get_covering_packages_for_class(
                user_id=user_id, class_id=class_id,
            )

        reference_id = make_booking_ref()

        # ── PACKAGE PAYMENT (explicit caller choice — spends one session) ────
        if payment_method == "PACKAGE":
            if base_amount <= 0:
                raise HTTPException(
                    status_code=400,
                    detail="This class is already free or membership-covered — no package needed.",
                )
            chosen = next(
                (p for p in available_packages if p["membershipId"] == membership_id),
                None,
            )
            if not chosen:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "The selected package does not cover this class, has no sessions "
                        "remaining, or is no longer active."
                    ),
                )

            log = await prisma.paymentlog.create(
                data={
                    "userId": user_id,
                    "module": "BOOKING",
                    "referenceId": reference_id,
                    "idempotencyKey": reference_id,
                    "amount": 0.0,
                    "currency": "QAR",
                    "paymentMethod": "WALLET",
                    "status": "INITIATED",
                    # Record which package instance funded this booking so
                    # cancel_booking can restore the session later. Json? field
                    # requires json.dumps() before persisting via prisma-client-py.
                    "gatewayResponse": json.dumps({"fundedByMembershipId": membership_id}),
                }
            )

            booking = await _confirm_booking(user_id, class_id, 0.0, "WALLET", log.id)

            await prisma.paymentlog.update(
                where={"id": log.id},
                data={"status": "SUCCESS", "referenceId": reference_id},
            )

            try:
                await PackageService.decrement_session_for_user(
                    user_id,
                    class_id,
                    membership_id=membership_id,
                )
            except Exception as exc:
                logger.warning(
                    "Session decrement failed (non-fatal): user=%s class=%s err=%s",
                    user_id, class_id, exc
                )

            coverage_msg = f"Class paid using your '{chosen['packageName']}' package — one session spent."

            try:
                await notify_user(
                    user_id=user_id,
                    title="Booking Confirmed",
                    message=f"Your booking for '{cls.title}' is confirmed. {coverage_msg}",
                    notification_type="SUCCESS",
                    send_via_app=True,
                    send_via_whatsapp=True,
                )
            except Exception as exc:
                logger.warning("Booking confirmation notification failed (non-fatal): %s", exc)

            return {
                "status": "CONFIRMED",
                "booking_id": booking.id,
                "class_id": class_id,
                "class_title": cls.title,
                "amount_paid": 0.0,
                "payment_method": "PACKAGE",
                "covered_by": "package",
                "used_package_membership_id": membership_id,
                "available_packages": available_packages,
                "message": f"Booking confirmed. {coverage_msg}",
            }

        # ── ZERO PRICE PATH (free class, or auto-applied MEMBERSHIP coverage) ─
        # Package coverage never lands here any more — base_amount stays > 0
        # for it, so it falls through to WALLET/GATEWAY below where it is
        # surfaced via available_packages instead of silently consuming a
        # session on the caller's behalf.
        if effective_amount == 0.0 or cls.isFree or (is_covered and coverage_type == "membership"):
            log = await prisma.paymentlog.create(
                data={
                    "userId": user_id,
                    "module": "BOOKING",
                    "referenceId": reference_id,
                    "idempotencyKey": reference_id,
                    "amount": 0.0,
                    "currency": "QAR",
                    "paymentMethod": "WALLET",
                    "status": "INITIATED",
                }
            )

            # Confirm booking immediately (0 QAR — no wallet deduction)
            booking = await _confirm_booking(user_id, class_id, 0.0, "WALLET", log.id)

            # Mark log SUCCESS
            await prisma.paymentlog.update(
                where={"id": log.id},
                data={"status": "SUCCESS", "referenceId": reference_id},
            )

            # Coverage message for response
            if coverage_type == "membership":
                coverage_msg = "Class covered by your active membership — no payment required."
            else:
                coverage_msg = "Class is free — no payment required."

            # ── Notify user ──
            try:
                await notify_user(
                    user_id=user_id,
                    title="Booking Confirmed",
                    message=(
                        f"Your booking for '{cls.title}' is confirmed. "
                        f"{coverage_msg}"
                    ),
                    notification_type="SUCCESS",
                    send_via_app=True,
                    send_via_whatsapp=True,
                )
            except Exception as exc:
                logger.warning("Booking confirmation notification failed (non-fatal): %s", exc)

            return {
                "status": "CONFIRMED",
                "booking_id": booking.id,
                "class_id": class_id,
                "class_title": cls.title,
                "amount_paid": 0.0,
                "payment_method": "WALLET",
                "covered_by": coverage_type,
                "available_packages": [],
                "message": f"Booking confirmed. {coverage_msg}",
            }

        # ── WALLET payment (paid class, not covered) ──────────────────────────
        if payment_method == "WALLET":
            log = await prisma.paymentlog.create(
                data={
                    "userId": user_id,
                    "module": "BOOKING",
                    "referenceId": reference_id,
                    "idempotencyKey": reference_id,
                    "amount": effective_amount,
                    "currency": "QAR",
                    "paymentMethod": "WALLET",
                    "status": "INITIATED",
                }
            )

            await WalletService.debit_wallet(
                user_id=user_id,
                amount=effective_amount,
                description=f"Class booking: {cls.title}",
                reference_id=reference_id,
                payment_log_id=log.id,
            )

            # Confirm booking
            booking = await _confirm_booking(user_id, class_id, effective_amount, "WALLET", log.id)

            # Mark log SUCCESS
            await prisma.paymentlog.update(
                where={"id": log.id},
                data={"status": "SUCCESS", "referenceId": reference_id},
            )

            try:
                await notify_user(
                    user_id=user_id,
                    title="Booking Confirmed",
                    message=(
                        f"Your booking for '{cls.title}' is confirmed. "
                        f"Amount paid: QAR {effective_amount:.2f}."
                    ),
                    notification_type="SUCCESS",
                    send_via_app=True,
                    send_via_whatsapp=True,
                )
            except Exception as exc:
                logger.warning("Booking confirmation notification failed (non-fatal): %s", exc)

            return {
                "status": "CONFIRMED",
                "booking_id": booking.id,
                "class_id": class_id,
                "class_title": cls.title,
                "amount_paid": effective_amount,
                "payment_method": "WALLET",
                "covered_by": "none",
                "available_packages": available_packages,
                "message": "Booking confirmed. Enjoy your class!",
            }

        # ── GATEWAY payment ───────────────────────────────────────────────────
        try:
            session = await PaymentService.create_payment_session(
                amount=effective_amount,
                customer_name=user.name,
                customer_email=user.email,
                customer_reference=reference_id,
                description=f"Class booking: {cls.title}",
            )
        except ValueError as exc:
            raise HTTPException(status_code=502, detail=str(exc))

        # Reserve seat optimistically
        if cls.availableSeat is not None:
            await prisma.classes.update(
                where={"id": class_id},
                data={"availableSeat": cls.availableSeat - 1},
            )

        # Create or reuse PENDING booking (Booking enforces unique [userId, classId])
        booking = await _upsert_pending_gateway_booking(
            user_id=user_id,
            target_field="classId",
            target_id=class_id,
            amount=effective_amount,
        )

        log = await prisma.paymentlog.create(
            data={
                "userId": user_id,
                "module": "BOOKING",
                "referenceId": reference_id,
                "idempotencyKey": reference_id,
                "amount": effective_amount,
                "currency": "QAR",
                "paymentMethod": "GATEWAY",
                "status": "INITIATED",
                "gatewayInvoiceId": session["invoice_id"],
            }
        )

        logger.info("Booking gateway payment initiated: user=%s class=%s ref=%s", user_id, class_id, reference_id)

        return {
            "status": "PENDING",
            "booking_id": booking.id,
            "payment_url": session["payment_url"],
            "invoice_id": session["invoice_id"],
            "reference_id": reference_id,
            "amount": effective_amount,
            "currency": "QAR",
            "covered_by": "none",
            "available_packages": available_packages,
            "message": "Redirect user to payment_url to complete payment. Booking will be confirmed automatically.",
        }

    # ── POST /payments/bookings/cancel ────────────────────────────────────────

    @staticmethod
    async def cancel_booking(user_id: str, booking_id: str, reason: Optional[str] = None) -> dict:
        """
        Cancel a booking (class or course) with refund policy enforcement.

        The 3-hour window is the ONLY thing that decides eligibility — it is
        measured purely against how far in advance of the class/course start
        time the cancellation happens, nothing else:

          < 3h before start  → NO refund, regardless of how it was paid.
          ≥ 3h before start  → the booking is made whole again, using
                                whichever of these three outcomes matches how
                                it was originally paid for:

            1. Paid in QAR (Wallet or Gateway) → full amount refunded to the
               user's WALLET (never back to the original card/gateway as
               cash — wallet credit is the platform's standard refund path).
            2. Paid by spending a PACKAGE session → there is no QAR to
               refund; instead the spent session is restored to that exact
               package instance so the user can use it again.
            3. Covered by a MEMBERSHIP (auto 0 QAR) → nothing to restore,
               the price was always 0.
        """
        booking = await prisma.booking.find_unique(where={"id": booking_id})
        if not booking:
            raise HTTPException(status_code=404, detail="Booking not found")
        if booking.userId != user_id:
            raise HTTPException(status_code=403, detail="You can only cancel your own bookings")
        if booking.status in ("CANCELLED",):
            raise HTTPException(status_code=400, detail="Booking is already cancelled")

        # Resolve the booked entity (class or course) for timing + seat logic
        title = "your session"
        scheduled_at = None

        if booking.classId:
            cls = await prisma.classes.find_unique(where={"id": booking.classId})
            if not cls:
                raise HTTPException(status_code=404, detail="Class not found")
            title = cls.title
            scheduled_at = cls.scheduledAt
        elif booking.courseId:
            course = await prisma.course.find_unique(where={"id": booking.courseId})
            if not course:
                raise HTTPException(status_code=404, detail="Course not found")
            title = course.title
            scheduled_at = course.scheduledAt
        else:
            raise HTTPException(status_code=400, detail="Booking has no associated class or course")

        now = datetime.now(timezone.utc)
        start_time = scheduled_at
        if start_time.tzinfo is None:
            start_time = start_time.replace(tzinfo=timezone.utc)

        hours_until_start = (start_time - now).total_seconds() / 3600

        # Apply cancellation policy — purely a function of time-until-start.
        refund_eligible = hours_until_start >= CANCELLATION_WINDOW_HOURS
        refund_amount = booking.amountPaid if refund_eligible and booking.amountPaid else 0.0

        # Cancel the booking
        await prisma.booking.update(
            where={"id": booking_id},
            data={
                "status": "CANCELLED",
                "cancelledAt": now,
                "notes": reason,
            },
        )

        # Release seat on the appropriate entity (clamped to maxParticipants)
        if booking.classId:
            cls = await prisma.classes.find_unique(where={"id": booking.classId})
            if cls and cls.availableSeat is not None:
                restored_avail = cls.availableSeat + 1
                max_participants = getattr(cls, "maxParticipants", None)
                if max_participants is not None:
                    restored_avail = min(restored_avail, max_participants)
                await prisma.classes.update(
                    where={"id": cls.id},
                    data={"availableSeat": restored_avail},
                )
        elif booking.courseId:
            course = await prisma.course.find_unique(where={"id": booking.courseId})
            if course and course.availableSeat is not None:
                restored_avail = course.availableSeat + 1
                max_participants = getattr(course, "maxParticipants", None)
                if max_participants is not None:
                    restored_avail = min(restored_avail, max_participants)
                await prisma.course.update(
                    where={"id": course.id},
                    data={"availableSeat": restored_avail},
                )

        session_restored = False
        if not refund_eligible:
            refund_message = (
                f"No refund applies — '{title}' was cancelled within "
                f"{CANCELLATION_WINDOW_HOURS} hours of its start time."
            )
        else:
            refund_message, session_restored, _ = await BookingPaymentService.refund_booking(
                booking=booking,
                title=title,
                reason=reason or "Booking cancellation",
            )

        logger.info(
            "Booking cancelled: user=%s booking=%s refund_eligible=%s amount=%.2f session_restored=%s",
            user_id, booking_id, refund_eligible, refund_amount, session_restored,
        )

        # ── Notify user (in-app + WhatsApp, concurrent, best-effort) ──
        try:
            await notify_user(
                user_id=user_id,
                title="Booking Cancelled",
                message=(
                    f"Your booking for '{title}' has been cancelled. {refund_message}"
                ),
                notification_type="WARNING",
                send_via_app=True,
                send_via_whatsapp=True,
            )
        except Exception as exc:
            logger.warning("Booking cancellation notification failed (non-fatal): %s", exc)

        return {
            "booking_id": booking_id,
            "status": "CANCELLED",
            "refund_eligible": refund_eligible,
            "refund_amount": refund_amount,
            "session_restored": session_restored,
            "refund_message": refund_message,
            "cancellation_rule": (
                f"Cancellations made within {CANCELLATION_WINDOW_HOURS} hours of the start time "
                "are non-refundable. Cancellations made earlier receive a full refund to your "
                "original payment method (card or wallet), or — if paid using a package — the "
                "session is returned to that package."
            ),
        }

    @staticmethod
    async def refund_booking(
        *,
        booking: object,
        title: str,
        reason: str = "Booking cancellation",
    ) -> Tuple[str, bool, Optional[str]]:
        """
        Process a full refund/session restoration for an eligible cancelled booking.

        Shared across member cancellations (>= 3h before start) and admin/studio
        class or course cancellations (unconditional). Uses `booking.paymentLogId`
        first so package metadata and MyFatoorah PaymentIds always match the exact
        transaction that funded this booking.
        """
        user_id = getattr(booking, "userId", None)
        booking_id = getattr(booking, "id", "")
        payment_log_id = getattr(booking, "paymentLogId", None)
        refund_amount = float(getattr(booking, "amountPaid", 0.0) or 0.0)

        funding_log = None
        funded_membership_id: Optional[str] = None
        if payment_log_id:
            funding_log = await prisma.paymentlog.find_unique(where={"id": payment_log_id})
            if funding_log and getattr(funding_log, "gatewayResponse", None):
                raw_meta = funding_log.gatewayResponse
                if isinstance(raw_meta, str):
                    try:
                        raw_meta = json.loads(raw_meta)
                    except (json.JSONDecodeError, ValueError):
                        raw_meta = {}
                if isinstance(raw_meta, dict):
                    funded_membership_id = raw_meta.get("fundedByMembershipId")

        if funded_membership_id:
            try:
                restored = await _restore_package_session(funded_membership_id)
            except Exception as exc:
                logger.error(
                    "Package session restoration failed for booking=%s membership=%s err=%s",
                    booking_id, funded_membership_id, exc,
                )
                restored = False

            if restored:
                return (
                    f"Your session for '{title}' has been returned to your package.",
                    True,
                    "package",
                )
            return (
                f"'{title}' was cancelled, but we couldn't automatically restore your "
                f"package session — please contact support.",
                False,
                None,
            )

        if refund_amount > 0 and user_id:
            original_method = str(getattr(booking, "paymentMethod", None) or "WALLET").upper()

            if original_method == "WALLET":
                await WalletService.refund_to_wallet(
                    user_id=user_id,
                    amount=refund_amount,
                    description=f"Refund: cancelled '{title}'",
                    reference_id=booking_id,
                )
                return f"QAR {refund_amount:.2f} refunded to your wallet.", False, "wallet"

            # GATEWAY refund — prefer exact paymentLogId linked to this booking
            gateway_log = funding_log
            if gateway_log is None or (
                not getattr(gateway_log, "gatewayPaymentId", None)
                and not getattr(gateway_log, "gatewayInvoiceId", None)
            ):
                gateway_log = await prisma.paymentlog.find_first(
                    where={"module": "BOOKING", "userId": user_id, "status": "SUCCESS"},
                    order={"createdAt": "desc"},
                )

            gateway_payment_id = getattr(gateway_log, "gatewayPaymentId", None) if gateway_log else None
            gateway_invoice_id = getattr(gateway_log, "gatewayInvoiceId", None) if gateway_log else None

            target_key = str(gateway_payment_id).strip() if gateway_payment_id else ""
            target_key_type = "PaymentId"

            # Legacy/webhook-first logs may have stored the short InvoiceId (<= 12 digits)
            # in gatewayPaymentId when TransactionStatus was "Succss" or missing.
            looks_like_invoice = (
                (not target_key and bool(gateway_invoice_id))
                or (bool(target_key) and bool(gateway_invoice_id) and target_key == str(gateway_invoice_id).strip())
                or (bool(target_key) and target_key.isdigit() and len(target_key) <= 12)
            )
            if looks_like_invoice:
                lookup_invoice = str(gateway_invoice_id or target_key).strip()
                resolved_pid = ""
                try:
                    verified = await PaymentService.verify_payment(
                        key=lookup_invoice,
                        key_type="InvoiceId",
                    )
                    candidate = str(verified.get("payment_id") or "").strip()
                    if candidate and candidate != lookup_invoice:
                        resolved_pid = candidate
                except Exception as verify_exc:
                    logger.warning(
                        "Failed resolving PaymentId from InvoiceId=%s for booking=%s: %s",
                        lookup_invoice, booking_id, verify_exc,
                    )

                if resolved_pid:
                    target_key = resolved_pid
                    target_key_type = "PaymentId"
                    if gateway_log and getattr(gateway_log, "id", None):
                        try:
                            await prisma.paymentlog.update(
                                where={"id": gateway_log.id},
                                data={"gatewayPaymentId": resolved_pid},
                            )
                        except Exception:
                            pass
                else:
                    target_key = lookup_invoice
                    target_key_type = "InvoiceId"

            if target_key:
                try:
                    try:
                        if target_key_type == "PaymentId":
                            await PaymentService.make_refund(
                                payment_id=target_key,
                                amount=refund_amount,
                                reason=reason,
                            )
                        else:
                            await PaymentService.make_refund(
                                payment_id=target_key,
                                amount=refund_amount,
                                reason=reason,
                                key_type="InvoiceId",
                            )
                    except ValueError as first_exc:
                        if (
                            target_key_type == "PaymentId"
                            and gateway_invoice_id
                            and "invalid data" in str(first_exc).lower()
                        ):
                            await PaymentService.make_refund(
                                payment_id=str(gateway_invoice_id).strip(),
                                amount=refund_amount,
                                reason=reason,
                                key_type="InvoiceId",
                            )
                        else:
                            raise

                    if gateway_log and getattr(gateway_log, "id", None):
                        try:
                            await prisma.paymentlog.update(
                                where={"id": gateway_log.id},
                                data={"status": "REFUNDED"},
                            )
                        except Exception as log_exc:
                            logger.warning("Failed updating paymentlog %s status: %s", gateway_log.id, log_exc)
                    return (
                        f"QAR {refund_amount:.2f} refund initiated to your original payment method.",
                        False,
                        "gateway",
                    )
                except ValueError as exc:
                    logger.error("Gateway refund failed for booking %s: %s", booking_id, exc)
                    if gateway_log and getattr(gateway_log, "id", None):
                        try:
                            await prisma.paymentlog.update(
                                where={"id": gateway_log.id},
                                data={"errorMessage": str(exc)[:500]},
                            )
                        except Exception:
                            pass
                    return (
                        f"Automatic card refund of QAR {refund_amount:.2f} could not be completed by the payment gateway. Please contact the studio team for a manual card refund.",
                        False,
                        None,
                    )

            logger.error(
                "Gateway refund missing gateway reference for booking %s (user=%s); refusing automatic wallet credit",
                booking_id, user_id,
            )
            return (
                f"Automatic card refund of QAR {refund_amount:.2f} could not be initiated because the gateway payment reference was unavailable. Please contact the studio team for a manual card refund.",
                False,
                None,
            )

        return (
            f"'{title}' was cancelled. No payment was made for this booking, so there is nothing to refund.",
            False,
            None,
        )

    # ── POST /payments/courses/pay ────────────────────────────────────────────

    @staticmethod
    async def initiate_course_booking_payment(
        user_id: str,
        course_id: str,
        payment_method: str,
    ) -> dict:
        """
        Step A — Book a COURSE and pay.

        COURSES ARE FULLY INDEPENDENT FROM PACKAGES AND MEMBERSHIPS.
        Course booking policy is entirely separate from class booking policy.
        There is NO package or membership coverage path for courses — every
        course booking (truly free courses excepted) MUST go through the
        standard payment system. A user can never "spend a package session"
        or "use a membership" to skip paying for a course.

        WALLET  → immediate confirmation.
        GATEWAY → returns payment_url; booking confirmed by webhook.

        FREE COURSE RULE:
        If the course itself is marked free (course.isFree or price == 0),
        the booking is confirmed directly without routing to any payment
        method — this is a property of the course, not of any package or
        membership the user might own.
        """
        payment_method = payment_method.upper()
        if payment_method not in ("WALLET", "GATEWAY"):
            raise HTTPException(status_code=400, detail="payment_method must be 'WALLET' or 'GATEWAY'")

        # Fetch course
        course = await prisma.course.find_unique(where={"id": course_id})
        if not course:
            raise HTTPException(status_code=404, detail="Course not found")
        if course.status != "SCHEDULED":
            raise HTTPException(status_code=400, detail="Course is not available for booking")

        course = await _release_pending_and_validate_booking(
            user_id=user_id,
            target_field="courseId",
            target_id=course_id,
            entity=course,
            entity_model=prisma.course,
            entity_label="course",
        )

        user = await prisma.user.find_unique(where={"id": user_id})
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        amount = course.price if not course.isFree else 0.0
        reference_id = make_booking_ref()

        # ── WALLET payment (also handles the truly-free-course path) ─────────
        if payment_method == "WALLET" or course.isFree:
            log = await prisma.paymentlog.create(
                data={
                    "userId": user_id,
                    "module": "BOOKING",
                    "referenceId": reference_id,
                    "idempotencyKey": reference_id,
                    "amount": amount,
                    "currency": "QAR",
                    "paymentMethod": "WALLET",
                    "status": "INITIATED",
                }
            )

            if amount > 0:
                await WalletService.debit_wallet(
                    user_id=user_id,
                    amount=amount,
                    description=f"Course booking: {course.title}",
                    reference_id=reference_id,
                    payment_log_id=log.id,
                )

            booking = await _confirm_course_booking(user_id, course_id, amount, "WALLET", log.id)

            await prisma.paymentlog.update(
                where={"id": log.id},
                data={"status": "SUCCESS", "referenceId": reference_id},
            )

            coverage_msg = "Course is free — no payment required." if amount == 0 else f"Amount paid: QAR {amount:.2f}."

            try:
                await notify_user(
                    user_id=user_id,
                    title="Course Booking Confirmed",
                    message=(
                        f"Your booking for '{course.title}' is confirmed. "
                        f"{coverage_msg}"
                    ),
                    notification_type="SUCCESS",
                    send_via_app=True,
                    send_via_whatsapp=True,
                )
            except Exception as exc:
                logger.warning("Course booking confirmation notification failed (non-fatal): %s", exc)

            return {
                "status": "CONFIRMED",
                "booking_id": booking.id,
                "course_id": course_id,
                "course_title": course.title,
                "amount_paid": amount,
                "payment_method": "WALLET",
                "covered_by": "free" if amount == 0 else "none",
                "message": f"Course booking confirmed. {coverage_msg}" if amount == 0 else "Course booking confirmed. Enjoy your course!",
            }

        # ── GATEWAY payment ───────────────────────────────────────────────────
        try:
            session = await PaymentService.create_payment_session(
                amount=amount,
                customer_name=user.name,
                customer_email=user.email,
                customer_reference=reference_id,
                description=f"Course booking: {course.title}",
            )
        except ValueError as exc:
            raise HTTPException(status_code=502, detail=str(exc))

        # Reserve seat optimistically
        if course.availableSeat is not None:
            await prisma.course.update(
                where={"id": course_id},
                data={"availableSeat": course.availableSeat - 1},
            )

        # Create or reuse PENDING booking (Booking enforces unique [userId, courseId])
        booking = await _upsert_pending_gateway_booking(
            user_id=user_id,
            target_field="courseId",
            target_id=course_id,
            amount=amount,
        )

        log = await prisma.paymentlog.create(
            data={
                "userId": user_id,
                "module": "BOOKING",
                "referenceId": reference_id,
                "idempotencyKey": reference_id,
                "amount": amount,
                "currency": "QAR",
                "paymentMethod": "GATEWAY",
                "status": "INITIATED",
                "gatewayInvoiceId": session["invoice_id"],
            }
        )

        logger.info("Course booking gateway initiated: user=%s course=%s ref=%s", user_id, course_id, reference_id)

        return {
            "status": "PENDING",
            "booking_id": booking.id,
            "payment_url": session["payment_url"],
            "invoice_id": session["invoice_id"],
            "reference_id": reference_id,
            "amount": amount,
            "currency": "QAR",
            "covered_by": "none",
            "message": "Redirect user to payment_url to complete payment. Course booking will be confirmed automatically.",
        }

    # ── Internal: called by WebhookService ───────────────────────────────────

    @staticmethod
    async def confirm_gateway_booking(
        user_id: str,
        reference_id: str,
        invoice_id: str,
        amount: float,
    ) -> None:
        """
        Confirm a PENDING gateway booking (class or course) after payment.
        Idempotent — safe to call from both callback and webhook.
        """
        from app.core.payment_guards import claim_gateway_payment_log

        log = await claim_gateway_payment_log(
            module="BOOKING",
            reference_id=reference_id,
            invoice_id=invoice_id,
        )
        if not log:
            return

        # Find pending booking for this user (most recent)
        booking = await prisma.booking.find_first(
            where={"userId": user_id, "status": "PENDING"},
            order={"bookedAt": "desc"},
        )
        if not booking:
            await prisma.paymentlog.update(where={"id": log.id}, data={"status": "PENDING"})
            logger.error("No pending booking found for user=%s ref=%s", user_id, reference_id)
            return

        try:
            await prisma.booking.update(
                where={"id": booking.id},
                data={"status": "CONFIRMED", "paymentLogId": log.id},
            )
        except Exception:
            await prisma.paymentlog.update(where={"id": log.id}, data={"status": "PENDING"})
            raise

        logger.info("Booking gateway confirmed: user=%s booking=%s ref=%s", user_id, booking.id, reference_id)

        # ── Notify user (in-app + WhatsApp, concurrent, best-effort) ──
        try:
            title = "your session"
            if booking.classId:
                cls = await prisma.classes.find_unique(where={"id": booking.classId})
                title = cls.title if cls else "your class"
            elif booking.courseId:
                course = await prisma.course.find_unique(where={"id": booking.courseId})
                title = course.title if course else "your course"

            await notify_user(
                user_id=user_id,
                title="Booking Confirmed",
                message=(
                    f"Your booking for '{title}' is confirmed. "
                    f"Amount paid: QAR {amount:.2f}."
                ),
                notification_type="SUCCESS",
                send_via_app=True,
                send_via_whatsapp=True,
            )
        except Exception as exc:
            logger.warning("Booking gateway confirmation notification failed (non-fatal): %s", exc)


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

async def _confirm_booking(
    user_id: str,
    class_id: str,
    amount: float,
    payment_method: str,
    log_id: str,
) -> object:
    """Create or update a CLASS booking to CONFIRMED and decrement seat."""
    cls = await prisma.classes.find_unique(where={"id": class_id})

    # Check if a cancelled booking exists to re-use
    existing = await prisma.booking.find_first(
        where={"userId": user_id, "classId": class_id}
    )

    if existing:
        booking = await prisma.booking.update(
            where={"id": existing.id},
            data={
                "status": "CONFIRMED",
                "paymentMethod": payment_method,
                "amountPaid": amount,
                "paymentLogId": log_id,
                "cancelledAt": None,
            },
        )
    else:
        booking = await prisma.booking.create(
            data={
                "userId": user_id,
                "classId": class_id,
                "status": "CONFIRMED",
                "paymentMethod": payment_method,
                "amountPaid": amount,
                "paymentLogId": log_id,
            }
        )

    # Decrement seat
    if cls and cls.availableSeat is not None and cls.availableSeat > 0:
        await prisma.classes.update(
            where={"id": class_id},
            data={"availableSeat": cls.availableSeat - 1},
        )

    return booking


async def _confirm_course_booking(
    user_id: str,
    course_id: str,
    amount: float,
    payment_method: str,
    log_id: str,
) -> object:
    """Create or update a COURSE booking to CONFIRMED and decrement seat."""
    course = await prisma.course.find_unique(where={"id": course_id})

    # Check if a cancelled booking exists to re-use
    existing = await prisma.booking.find_first(
        where={"userId": user_id, "courseId": course_id}
    )

    if existing:
        booking = await prisma.booking.update(
            where={"id": existing.id},
            data={
                "status": "CONFIRMED",
                "paymentMethod": payment_method,
                "amountPaid": amount,
                "paymentLogId": log_id,
                "cancelledAt": None,
            },
        )
    else:
        booking = await prisma.booking.create(
            data={
                "userId": user_id,
                "courseId": course_id,
                "status": "CONFIRMED",
                "paymentMethod": payment_method,
                "amountPaid": amount,
                "paymentLogId": log_id,
            }
        )

    # Decrement seat
    if course and course.availableSeat is not None and course.availableSeat > 0:
        await prisma.course.update(
            where={"id": course_id},
            data={"availableSeat": course.availableSeat - 1},
        )

    return booking


async def _restore_package_session(membership_id: str) -> bool:
    """
    Restore one session to the package instance identified by membership_id.

    Called by cancel_booking when a class booking that was paid for using a
    package session (payment_method="PACKAGE") is cancelled ≥ 3h before start.

    Uses Membership.progress as the sessions-used counter (same convention as
    PackageService.decrement_session_for_user — this is the exact inverse):
      progress  is decremented by 1, but never below 0.

    If the package has unlimited sessions (no numberOfSessions set on the
    template) there is nothing to restore counter-wise, but we still return
    True so the cancellation flow treats the operation as successful.

    Returns True on success, False if the membership is no longer resolvable.
    """
    from app.services.package_service import _decode_time_restriction

    membership = await prisma.membership.find_unique(where={"id": membership_id})
    if not membership:
        logger.warning("_restore_package_session: membership %s not found", membership_id)
        return False

    # Resolve the Package template to check whether it has finite sessions
    package = await prisma.package.find_first(where={"name": membership.name})
    if package:
        _, total_sessions = _decode_time_restriction(package.timeRestriction)
        if total_sessions is None:
            # Unlimited sessions — counter is not tracked, nothing to restore
            return True
    elif (membership.progress or 0) <= 0:
        logger.info(
            "_restore_package_session: package template for '%s' not found; treating as unlimited",
            membership.name,
        )
        return True

    current_used = int(membership.progress or 0)
    restored_used = max(0, current_used - 1)

    await prisma.membership.update(
        where={"id": membership_id},
        data={"progress": float(restored_used)},
    )

    logger.info(
        "_restore_package_session: membership=%s sessions_used %d→%d",
        membership_id, current_used, restored_used,
    )
    return True


async def _release_pending_and_validate_booking(
    *,
    user_id: str,
    target_field: str,
    target_id: str,
    entity: object,
    entity_model: object,
    entity_label: str,
) -> object:
    """Reject duplicate CONFIRMED bookings, release abandoned PENDING checkouts, and validate seats."""
    active_bookings = await prisma.booking.find_many(
        where={
            "userId": user_id,
            target_field: target_id,
            "status": {"in": ["CONFIRMED", "PENDING"]},
        }
    )

    if any(b.status == "CONFIRMED" for b in active_bookings):
        raise HTTPException(
            status_code=409,
            detail=f"You already have an active booking for this {entity_label}",
        )

    pending_bookings = [b for b in active_bookings if b.status == "PENDING"]
    if pending_bookings:
        for pending in pending_bookings:
            await prisma.booking.update(
                where={"id": pending.id},
                data={
                    "status": "CANCELLED",
                    "notes": "Cancelled due to abandoned gateway checkout retry",
                },
            )
        if getattr(entity, "availableSeat", None) is not None:
            restored_seats = entity.availableSeat + len(pending_bookings)
            max_participants = getattr(entity, "maxParticipants", None)
            if max_participants is not None:
                restored_seats = min(restored_seats, max_participants)
            entity = await entity_model.update(
                where={"id": target_id},
                data={"availableSeat": restored_seats},
            )

    if getattr(entity, "availableSeat", None) is not None and entity.availableSeat <= 0:
        raise HTTPException(
            status_code=400,
            detail=f"No available seats in this {entity_label}",
        )

    return entity


async def _upsert_pending_gateway_booking(
    *,
    user_id: str,
    target_field: str,
    target_id: str,
    amount: float,
) -> object:
    """Create or reuse a booking row as PENDING for a gateway payment attempt."""
    existing = await prisma.booking.find_first(
        where={"userId": user_id, target_field: target_id}
    )
    if existing:
        return await prisma.booking.update(
            where={"id": existing.id},
            data={
                "status": "PENDING",
                "paymentMethod": "GATEWAY",
                "amountPaid": amount,
                "paymentLogId": None,
                "bookedAt": datetime.now(timezone.utc),
                "cancelledAt": None,
                "notes": None,
            },
        )
    return await prisma.booking.create(
        data={
            "userId": user_id,
            target_field: target_id,
            "status": "PENDING",
            "paymentMethod": "GATEWAY",
            "amountPaid": amount,
        }
    )
