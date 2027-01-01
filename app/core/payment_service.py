"""
app/core/payment_service.py
============================
MyFatoorah Payment Gateway — core integration layer.

All five payment modules (Wallet, Booking, Membership, Package, Order)
call this single service to interact with the MyFatoorah API.

Architecture:
  - PaymentService  → Gateway sessions, payment verification, refunds, webhook HMAC
  - Each module-specific service calls PaymentService and handles its own DB logic

Reference: https://docs.myfatoorah.com/docs/

─────────────────────────────────────────────────────────────────────────────
MyFatoorah ID Types — do not confuse these
─────────────────────────────────────────────────────────────────────────────
MyFatoorah uses two completely different numeric identifiers:

  PaymentId  (~20 digit long number)
             Appears in the browser callback redirect URL:
               ?paymentId=07076740103349125372&Id=07076740103349125372
             Use KeyType="PaymentId" with GetPaymentStatus.

  InvoiceId  (short number, e.g. 2026000003)
             Returned by SendPayment response ("InvoiceId" field).
             Also sent in the server-to-server webhook body.
             Use KeyType="InvoiceId" with GetPaymentStatus.

verify_payment() accepts a key_type parameter so every caller can pass
the correct key type. The browser callback MUST use "PaymentId".
The webhook handler uses "InvoiceId".

─────────────────────────────────────────────────────────────────────────────
MyFatoorah Portal — Wallet Topups appear under "Orders", not "Deposits"
─────────────────────────────────────────────────────────────────────────────
This is expected MF portal behaviour.

The SendPayment API always creates an Invoice, which the MF portal classifies
under "Orders". There is no separate "Create Deposit" API in MF v2.
The MF "Deposits" section is for bank wire transfers, not API payments.

Our system's Wallet table is the source of truth for user balances.
The MF portal "Orders" list simply means the payment was processed via MF.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import string
from typing import Any, Optional

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────────────────────

MYFATOORAH_BASE_URL: str = settings.MYFATOORAH_BASE_URL.rstrip("/")
MYFATOORAH_API_KEY: str = settings.MYFATOORAH_API_KEY

_HEADERS = {
    "Authorization": f"Bearer {MYFATOORAH_API_KEY}",
    "Content-Type": "application/json",
    "Accept": "application/json",
}

DEFAULT_CURRENCY: str = "QAR"

# Timeout for outbound API calls (seconds)
_TIMEOUT = httpx.Timeout(30.0)


# ─────────────────────────────────────────────────────────────────────────────
# Reference ID helpers
# ─────────────────────────────────────────────────────────────────────────────

def _make_reference_id(prefix: str) -> str:
    """
    Generate a prefixed, URL-safe random reference ID.

    Format: PREFIX-XXXXXXXXXX  (10 alphanumeric chars)
    Examples: WALLET-A3F9C2XK11, BOOKING-Z7TM3QWP4R

    The prefix is what WebhookService uses to route a payment to the
    correct module — do not change the prefixes without updating routing.
    """
    alphabet = string.ascii_uppercase + string.digits
    suffix = "".join(secrets.choice(alphabet) for _ in range(10))
    return f"{prefix}-{suffix}"


def make_wallet_ref() -> str:
    return _make_reference_id("WALLET")


def make_booking_ref() -> str:
    return _make_reference_id("BOOKING")


def make_membership_ref() -> str:
    return _make_reference_id("MEMBERSHIP")


def make_package_ref() -> str:
    return _make_reference_id("PACKAGE")


def make_order_ref() -> str:
    return _make_reference_id("ORDER")


# ─────────────────────────────────────────────────────────────────────────────
# PaymentService
# ─────────────────────────────────────────────────────────────────────────────

class PaymentService:
    """
    Thin wrapper around the MyFatoorah v2 REST API.
    All methods are static — no instance state required.
    """

    # ── Session / Checkout ────────────────────────────────────────────────────

    @staticmethod
    async def create_payment_session(
        amount: float,
        customer_name: str,
        customer_email: str,
        customer_reference: str,
        description: str,
        currency: str = DEFAULT_CURRENCY,
    ) -> dict[str, Any]:
        """
        Call MyFatoorah SendPayment (v2) to create a hosted payment session.

        Returns:
          - payment_url   : str  — redirect user here
          - invoice_id    : str  — MyFatoorah short InvoiceId (e.g. "2026000003")
          - reference_id  : str  — echo of customer_reference

        NOTE: The invoice created here will appear as an "Order" in the
        MyFatoorah dashboard. This is expected — SendPayment always creates
        Invoices. Our Wallet table is the source of truth for user balances.

        Raises ValueError on gateway failure.
        """
        payload = {
            "NotificationOption": "LNK",
            "InvoiceValue": round(amount, 2),
            "CustomerName": customer_name,
            "CustomerEmail": customer_email,
            "CustomerReference": customer_reference,
            "InvoiceItemsDesc": description,
            "CallBackUrl": settings.PAYMENT_SUCCESS_URL,
            "ErrorUrl": settings.PAYMENT_ERROR_URL,
            "Language": "en",
            "DisplayCurrencyIso": currency,
        }

        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.post(
                f"{MYFATOORAH_BASE_URL}/v2/SendPayment",
                json=payload,
                headers=_HEADERS,
            )

        data = resp.json()

        if not data.get("IsSuccess"):
            message = data.get("Message", "MyFatoorah: payment session creation failed")
            logger.error("MyFatoorah SendPayment failed: %s | ref=%s", message, customer_reference)
            raise ValueError(f"Payment gateway error: {message}")

        invoice_data = data.get("Data", {})
        return {
            "payment_url": invoice_data.get("InvoiceURL"),
            "invoice_id": str(invoice_data.get("InvoiceId", "")),
            "reference_id": customer_reference,
        }

    # ── Payment Verification ──────────────────────────────────────────────────

    @staticmethod
    async def verify_payment(
        key: str,
        key_type: str = "PaymentId",
    ) -> dict[str, Any]:
        """
        Call MyFatoorah GetPaymentStatus to retrieve payment result.

        Parameters
        ----------
        key       : The identifier value to query.

        key_type  : "PaymentId" or "InvoiceId" — MUST match the key you pass.

                    Use "PaymentId" (default) when the value comes from the
                    browser redirect URL (?paymentId=XXXXX).
                    This is the long ~20-digit PaymentId.

                    Use "InvoiceId" when you have the short InvoiceId returned
                    by SendPayment or received in a server webhook body.

        Returns normalised dict:
          - is_paid        : bool
          - invoice_id     : str   (short InvoiceId, e.g. "2026000003")
          - payment_id     : str   (long PaymentId for MakeRefund calls)
          - invoice_status : str   ("Paid", "Unpaid", "Failed", …)
          - amount         : float
          - currency       : str
          - reference_id   : str   (our CustomerReference, e.g. "WALLET-A3F9C2")
          - raw            : dict  (full gateway Data object)
        """
        payload = {"Key": key, "KeyType": key_type}

        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.post(
                f"{MYFATOORAH_BASE_URL}/v2/GetPaymentStatus",
                json=payload,
                headers=_HEADERS,
            )

        data = resp.json()

        if not data.get("IsSuccess"):
            message = data.get("Message", "MyFatoorah: payment status check failed")
            logger.error(
                "MyFatoorah GetPaymentStatus failed: %s | key=%s keyType=%s",
                message, key, key_type,
            )
            raise ValueError(f"Payment verification error: {message}")

        invoice_data = data.get("Data", {})
        invoice_status: str = invoice_data.get("InvoiceStatus", "")
        is_paid = invoice_status.lower() == "paid"

        payment_id = PaymentService._extract_payment_id(
            invoice_data=invoice_data,
            key=key,
            key_type=key_type,
            is_paid=is_paid,
        )

        return {
            "is_paid": is_paid,
            "invoice_id": str(invoice_data.get("InvoiceId", "")),
            "payment_id": payment_id,
            "invoice_status": invoice_status,
            "amount": float(invoice_data.get("InvoiceValue", 0)),
            "currency": invoice_data.get("InvoiceCurrencyIso", DEFAULT_CURRENCY),
            "reference_id": invoice_data.get("CustomerReference", ""),
            "raw": invoice_data,
        }

    @staticmethod
    def _extract_payment_id(
        invoice_data: dict[str, Any],
        key: str,
        key_type: str,
        *,
        is_paid: bool = False,
    ) -> str:
        """
        Extract the successful transaction's PaymentId from InvoiceTransactions.

        MyFatoorah V2 returns "Success" or the legacy typo "Succss" in
        TransactionStatus depending on the channel. Prefer explicit success
        statuses, then fall back to an error-free transaction when paid, or
        the lookup key itself when queried by PaymentId.
        """
        success_statuses = {"success", "succss", "paid", "captured"}
        transactions = invoice_data.get("InvoiceTransactions") or []
        for txn in transactions:
            txn_status = str(txn.get("TransactionStatus") or "").strip().lower()
            pid = str(txn.get("PaymentId") or "").strip()
            if pid and txn_status in success_statuses:
                return pid

        if is_paid:
            for txn in transactions:
                pid = str(txn.get("PaymentId") or "").strip()
                if pid and not txn.get("Error"):
                    return pid

        if key_type == "PaymentId":
            return str(key or "").strip()
        return ""

    # ── Refund ────────────────────────────────────────────────────────────────

    @staticmethod
    async def make_refund(
        payment_id: str,
        amount: float,
        reason: str = "Customer request",
        comment: str = "",
        key_type: str = "PaymentId",
    ) -> dict[str, Any]:
        """
        Call MyFatoorah MakeRefund for the given PaymentId or InvoiceId.

        payment_id  : Typically the long PaymentId from InvoiceTransactions,
                      or an InvoiceId when key_type="InvoiceId".
        amount      : Amount to refund (partial refund supported).
        key_type    : "PaymentId" (default) or "InvoiceId".

        Returns:
          - success      : bool
          - refund_status: str
          - raw          : dict
        """
        safe_comment = (comment or reason or "Customer request").strip()[:200]
        payload = {
            "Key": str(payment_id).strip(),
            "KeyType": key_type,
            "RefundChargeOnCustomer": False,
            "ServiceChargeOnCustomer": False,
            "Amount": round(float(amount), 2),
            "Comment": safe_comment,
        }

        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.post(
                f"{MYFATOORAH_BASE_URL}/v2/MakeRefund",
                json=payload,
                headers=_HEADERS,
            )

        try:
            data = resp.json()
        except ValueError:
            logger.error(
                "MyFatoorah MakeRefund non-JSON response: status=%s keyType=%s key=%s body=%s",
                resp.status_code, key_type, payment_id, resp.text[:300],
            )
            raise ValueError(f"Refund HTTP {resp.status_code}: {resp.text[:200]}")

        if not data.get("IsSuccess"):
            message = data.get("Message", "Refund failed")
            validation_errors = data.get("ValidationErrors") or []
            detail = f"{message} ({validation_errors})" if validation_errors else message
            logger.error(
                "MyFatoorah MakeRefund failed: status=%s keyType=%s key=%s msg=%s validationErrors=%s raw=%s",
                resp.status_code, key_type, payment_id, message, validation_errors,
                json.dumps(data, ensure_ascii=False),
            )
            raise ValueError(f"Refund error: {detail}")

        refund_data = data.get("Data", {})
        logger.info(
            "MyFatoorah MakeRefund succeeded: status=%s keyType=%s key=%s refundId=%s refundStatus=%s",
            resp.status_code, key_type, payment_id,
            refund_data.get("RefundId"), refund_data.get("RefundStatus", "Refunded"),
        )
        return {
            "success": True,
            "refund_status": refund_data.get("RefundStatus", "Refunded"),
            "raw": refund_data,
        }

    # ── Webhook HMAC verification ─────────────────────────────────────────────

    @staticmethod
    def verify_webhook_signature(body: bytes, signature: str) -> bool:
        """
        Validate a MyFatoorah webhook HMAC-SHA256 signature.

        MyFatoorah sends:
          Header: signature: <HMAC-SHA256-hex>
          Body:   raw JSON bytes

        The secret is MYFATOORAH_WEBHOOK_SECRET from .env.
        Returns True if valid (or if secret is not configured — lock this down in prod).
        """
        secret = getattr(settings, "MYFATOORAH_WEBHOOK_SECRET", "")
        if not secret:
            logger.warning("MYFATOORAH_WEBHOOK_SECRET not configured — skipping HMAC check")
            return True

        expected = hmac.new(
            secret.encode(),
            body,
            hashlib.sha256,
        ).hexdigest()

        return hmac.compare_digest(expected, signature)
