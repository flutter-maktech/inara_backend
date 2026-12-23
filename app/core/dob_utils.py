"""
app/core/dob_utils.py
=====================
Shared Date of Birth validation helpers.

Supports full `DD-MM-YYYY` dates (also normalizing ISO `YYYY-MM-DD` input)
and legacy `DD-MM` values when year is optional.
"""

from __future__ import annotations

from datetime import date
import re
from typing import Optional


def validate_dob(
    value: Optional[str],
    *,
    require_year: bool = False,
    min_age_years: Optional[int] = None,
) -> Optional[str]:
    """Validate and normalize a date-of-birth string."""
    if value is None:
        if require_year:
            raise ValueError("Date of birth is required (DD-MM-YYYY).")
        return None

    cleaned = value.strip()
    if not cleaned:
        if require_year:
            raise ValueError("Date of birth is required (DD-MM-YYYY).")
        return None

    day: int
    month: int
    year: Optional[int] = None

    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
        year, month, day = int(cleaned[:4]), int(cleaned[5:7]), int(cleaned[8:10])
    elif re.fullmatch(r"\d{2}-\d{2}-\d{4}", cleaned):
        day, month, year = int(cleaned[:2]), int(cleaned[3:5]), int(cleaned[6:10])
    elif re.fullmatch(r"\d{2}-\d{2}", cleaned):
        if require_year:
            raise ValueError("Full date of birth including year is required (DD-MM-YYYY).")
        day, month = int(cleaned[:2]), int(cleaned[3:5])
    else:
        fmt = "DD-MM-YYYY (e.g. '25-12-1995')" if require_year else "DD-MM-YYYY or DD-MM"
        raise ValueError(f"dateOfBirth must be in {fmt} format.")

    if year is None:
        try:
            date(2000, month, day)
        except ValueError as exc:
            raise ValueError("Invalid day or month in dateOfBirth.") from exc
        if min_age_years is not None:
            raise ValueError("Full date of birth including year is required.")
        return f"{day:02d}-{month:02d}"

    today = date.today()
    if year < 1900 or year > today.year:
        raise ValueError("Birth year must be between 1900 and the current year.")
    try:
        parsed = date(year, month, day)
    except ValueError as exc:
        raise ValueError("Invalid calendar date in dateOfBirth.") from exc

    if parsed > today:
        raise ValueError("Date of birth cannot be in the future.")

    if min_age_years is not None:
        age = today.year - parsed.year - ((today.month, today.day) < (parsed.month, parsed.day))
        if age < min_age_years:
            raise ValueError(f"You must be at least {min_age_years} years old to register.")

    return f"{day:02d}-{month:02d}-{year:04d}"
