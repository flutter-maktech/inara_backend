"""
app/core/user_lookup.py
=======================
Case-insensitive user lookup helpers so mixed-case emails (e.g. deleted
'George.karatzas@gmail.com' vs 'george.karatzas@gmail.com') are resolved
consistently across invitations and instructor creation.
"""

from __future__ import annotations

from typing import Any, Optional, Tuple


async def find_user_by_email_ci(
    prisma_client: Any, email: str
) -> Tuple[Optional[Any], Optional[Any]]:
    """
    Look up users matching `email` case-insensitively.

    Returns `(active_user, inactive_user)` preferring any active row if
    legacy mixed-case duplicates ever existed, otherwise the inactive row so
    deleted accounts can be cleanly reactivated.
    """
    clean_email = (email or "").strip().lower()
    if not clean_email:
        return None, None

    find_many = getattr(prisma_client.user, "find_many", None)
    if callable(find_many):
        matches = await find_many(
            where={"email": {"equals": clean_email, "mode": "insensitive"}}
        )
    else:
        single = await prisma_client.user.find_unique(where={"email": clean_email})
        matches = [single] if single is not None else []

    active_user = next((u for u in matches if getattr(u, "isActive", True)), None)
    inactive_user = next((u for u in matches if not getattr(u, "isActive", True)), None)
    return active_user, inactive_user
