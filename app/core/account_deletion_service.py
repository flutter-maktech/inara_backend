"""
app/core/account_deletion_service.py
=====================================
Shared, transaction-safe "delete a User and everything they own" helper.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
WHY THIS EXISTS
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Every table that references `users.id` does so with `ON DELETE RESTRICT`
(confirmed directly in prisma/migrations/20260506092616_inara_db/migration.sql):

    bookings, memberships, cart_items, orders, wallets, payment_logs,
    reviews, wishlists, notifications        → ALL "ON DELETE RESTRICT"

`ON DELETE RESTRICT` means Postgres refuses to delete the `users` row while
ANY of those child rows still exist. A plain `prisma.user.delete(...)` will
raise a foreign-key-violation for any account that has ever placed a
booking, held a wallet, written a review, etc. — i.e. almost any real user.

This mirrors the exact "Enterprise Standard" delete strategy already used
in app/services/product_service.py (purge RESTRICT-blocked children inside
a single atomic transaction, then delete the parent row). This module
generalises that pattern for `User` rows so it isn't duplicated three times
across self-delete (users.py), instructor-delete (instructor_service.py),
and manager-delete (manager_service.py).

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
SCOPE — what this does NOT handle
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
`courses.instructor_id` and `classes.instructor_id` are ALSO RESTRICT, but
those are deliberately NOT purged here — silently deleting an instructor's
taught classes/courses would destroy other members' booking/review history
(classId/courseId would SET NULL on their bookings, and their wishlists/
reviews for that class or course would CASCADE-delete). That is a decision
for the caller, not this helper. See InstructorService.delete_instructor,
which only calls this function once it has verified zero classes/courses
remain — i.e. this helper assumes that check already happened.

`invitations.invited_by` and `member_invitations.invited_by` ARE genuine
`ON DELETE CASCADE` in the schema, so nothing needs to be done for those —
Postgres handles them automatically.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from app.db.db_client import prisma


async def _count_and_purge_owned_rows(tx: Any, user_id: str, user_email: Optional[str], wallet: Any) -> None:
    """Delete all user-owned child rows and auth tokens inside an open transaction."""
    if wallet:
        await tx.wallettransaction.delete_many(where={"walletId": wallet.id})
        await tx.wallet.delete(where={"id": wallet.id})
    await tx.booking.delete_many(where={"userId": user_id})
    await tx.membership.delete_many(where={"userId": user_id})
    await tx.cartitem.delete_many(where={"userId": user_id})
    user_orders = await tx.order.find_many(where={"userId": user_id})
    if user_orders:
        await tx.orderitem.delete_many(where={"orderId": {"in": [o.id for o in user_orders]}})
    await tx.order.delete_many(where={"userId": user_id})
    await tx.paymentlog.delete_many(where={"userId": user_id})
    await tx.review.delete_many(where={"userId": user_id})
    await tx.wishlist.delete_many(where={"userId": user_id})
    await tx.notification.delete_many(where={"userId": user_id})
    await tx.devicetoken.delete_many(where={"userId": user_id})
    if user_email:
        await tx.otp.delete_many(where={"email": user_email})
        await tx.invitation.delete_many(where={"email": user_email})
        await tx.memberinvitation.delete_many(where={"email": user_email})


async def _snapshot_owned_counts(user_id: str, wallet: Any) -> Dict[str, Any]:
    return {
        "walletTransactionsRemoved": (
            await prisma.wallettransaction.count(where={"walletId": wallet.id})
            if wallet else 0
        ),
        "bookingsRemoved":      await prisma.booking.count(where={"userId": user_id}),
        "membershipsRemoved":   await prisma.membership.count(where={"userId": user_id}),
        "cartItemsRemoved":     await prisma.cartitem.count(where={"userId": user_id}),
        "ordersRemoved":        await prisma.order.count(where={"userId": user_id}),
        "paymentLogsRemoved":   await prisma.paymentlog.count(where={"userId": user_id}),
        "reviewsRemoved":       await prisma.review.count(where={"userId": user_id}),
        "wishlistsRemoved":     await prisma.wishlist.count(where={"userId": user_id}),
        "notificationsRemoved": await prisma.notification.count(where={"userId": user_id}),
    }


async def purge_and_delete_user(user_id: str) -> Dict[str, Any]:
    """
    Permanently delete a User row and every row that would otherwise block
    that delete via an ON DELETE RESTRICT foreign key, plus all OTP/refresh tokens.
    """
    user = await prisma.user.find_unique(where={"id": user_id})
    user_email = user.email if user else None
    wallet = await prisma.wallet.find_unique(where={"userId": user_id})
    counts = await _snapshot_owned_counts(user_id, wallet)

    async with prisma.tx() as tx:
        await _count_and_purge_owned_rows(tx, user_id, user_email, wallet)
        await tx.user.delete(where={"id": user_id})

    return counts


async def anonymize_and_wipe_user(user_id: str, placeholder_name: str = "Former Instructor") -> Dict[str, Any]:
    """
    Wipe all personal info, credentials, auth tokens, and user-owned records for an
    instructor with teaching history, freeing the email address for clean re-invites
    while preserving past class/course FKs intact.
    """
    user = await prisma.user.find_unique(where={"id": user_id})
    user_email = user.email if user else None
    wallet = await prisma.wallet.find_unique(where={"userId": user_id})
    counts = await _snapshot_owned_counts(user_id, wallet)

    async with prisma.tx() as tx:
        await _count_and_purge_owned_rows(tx, user_id, user_email, wallet)
        await tx.user.update(
            where={"id": user_id},
            data={
                "name": placeholder_name,
                "email": None,
                "phone": None,
                "bio": None,
                "speciality": None,
                "avatar": None,
                "address": None,
                "gender": None,
                "dateOfBirth": None,
                "passwordHash": None,
                "provider": None,
                "providerId": None,
                "lastLoginAt": None,
                "isActive": False,
                "isVerified": False,
            },
        )

    return counts