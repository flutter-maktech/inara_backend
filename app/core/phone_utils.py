"""
app/core/phone_utils.py
=======================
Centralized international phone number validation and E.164 standardization
shared across standard registration, social sign-in, profile updates, and
booking/purchase guards.
"""

from __future__ import annotations

import re
from typing import Any

from fastapi import HTTPException, status


def normalize_and_validate_phone(raw_phone: str) -> str:
    """
    Validate and standardize a phone number into E.164 format (`+<country><number>`).

    Raises ValueError with a user-friendly message if the number is invalid.
    """
    if not raw_phone or not raw_phone.strip():
        raise ValueError("Phone number is required.")

    cleaned = raw_phone.strip()
    # Keep leading '+' if present, strip spaces, hyphens, parentheses, dots
    has_plus = cleaned.startswith("+")
    digits = re.sub(r"\D", "", cleaned)

    if not digits:
        raise ValueError("Please enter a valid phone number.")

    if not has_plus and digits.startswith("00"):
        digits = digits[2:]
        has_plus = True

    # Handle local shorthand numbers when no explicit '+' country code was provided
    if not has_plus:
        if len(digits) == 9 and digits.startswith("0") and digits[1] in ("3", "5", "6", "7"):
            digits = f"974{digits[1:]}"
        elif len(digits) == 8:
            digits = f"974{digits}"
        elif digits.startswith("01") and len(digits) == 11:
            digits = f"88{digits}"
        elif digits.startswith("974") and len(digits) == 11:
            pass
        elif digits.startswith("880") and len(digits) == 13:
            pass
        else:
            raise ValueError("Please include a valid international country code (e.g. +974).")

    # Country-specific sanity checks
    if digits.startswith("974"):
        local = digits[3:]
        # Strip accidental leading 0 after +974
        if len(local) == 9 and local.startswith("0"):
            local = local[1:]
            digits = f"974{local}"
        if len(local) != 8:
            raise ValueError("Qatar phone numbers must be 8 digits after +974.")
    elif digits.startswith("880"):
        local = digits[3:]
        # Strip accidental leading 0 after +880 (e.g., +880 01842236265 -> +8801842236265)
        if len(local) == 11 and local.startswith("01"):
            local = local[1:]
            digits = f"880{local}"
        if not (len(local) == 10 and local.startswith("1")):
            raise ValueError("Bangladesh phone numbers must be 10 digits starting with 1 after +880.")

    # General E.164 bounds: 8 to 15 digits total, cannot start with 0
    if digits.startswith("0") or not (8 <= len(digits) <= 15):
        raise ValueError("Please enter a valid international phone number (8 to 15 digits).")

    return f"+{digits}"


def require_valid_user_phone(user: Any) -> str:
    """
    Ensure the authenticated user has a phone number on file before
    proceeding with any booking or purchase.
    """
    phone = getattr(user, "phone", None)
    if not phone or not str(phone).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please add a valid phone number to your profile before making a booking or purchase.",
        )
    return str(phone).strip()
