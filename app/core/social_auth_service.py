"""
app/core/social_auth_service.py
==============================
Token verification and user provisioning/linking for Google and Apple Sign-In.
Supports both native provider ID tokens (Google ID Token / Apple Identity Token)
and Firebase Auth ID tokens.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import HTTPException, status

from app.core.fcm_service import _ensure_firebase_app
from app.core.service_keys import is_service_account_email
from app.db.db_client import prisma
from prisma.enums import UserRole

log = logging.getLogger(__name__)

_APPLE_JWKS_URL = "https://appleid.apple.com/auth/keys"
_APPLE_ISSUER = "https://appleid.apple.com"
_apple_jwk_client: Any = None


def _get_apple_jwk_client() -> Any:
    global _apple_jwk_client
    if _apple_jwk_client is None:
        import jwt
        _apple_jwk_client = jwt.PyJWKClient(_APPLE_JWKS_URL)
    return _apple_jwk_client


def _verify_firebase_id_token_sync(id_token: str) -> Optional[dict]:
    """Attempt verification via Firebase Admin Auth if Firebase is initialized."""
    app = _ensure_firebase_app()
    if app is None:
        return None
    try:
        from firebase_admin import auth as fb_auth
        return fb_auth.verify_id_token(id_token, app=app)
    except Exception:
        return None


def _verify_google_token_sync(id_token: str) -> dict:
    """Verify either a Google OAuth2 ID token or a Firebase ID token."""
    from google.auth.transport import requests as google_requests
    from google.oauth2 import id_token as google_id_token

    # 1. Try native Google ID token verification first
    try:
        info = google_id_token.verify_oauth2_token(
            id_token,
            google_requests.Request(),
        )
        if info and info.get("sub"):
            return {
                "sub": str(info["sub"]),
                "email": info.get("email"),
                "name": info.get("name"),
                "avatar": info.get("picture"),
            }
    except Exception:
        pass

    # 2. Fallback: Firebase Auth ID token
    fb_claims = _verify_firebase_id_token_sync(id_token)
    if fb_claims and fb_claims.get("sub"):
        return {
            "sub": str(fb_claims["sub"]),
            "email": fb_claims.get("email"),
            "name": fb_claims.get("name"),
            "avatar": fb_claims.get("picture"),
        }

    raise ValueError("Invalid or expired Google ID token")


def _verify_apple_token_sync(identity_token: str) -> dict:
    """Verify either an Apple Sign-In identity token or a Firebase ID token."""
    import jwt

    # 1. Try Apple JWKS verification
    try:
        jwk_client = _get_apple_jwk_client()
        signing_key = jwk_client.get_signing_key_from_jwt(identity_token)
        claims = jwt.decode(
            identity_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=["com.inara.georgeapp", "com.inara.georgeapp.signin"],
            issuer=_APPLE_ISSUER,
        )
        if claims and claims.get("sub"):
            return {
                "sub": str(claims["sub"]),
                "email": claims.get("email"),
                "name": None,
                "avatar": None,
            }
    except Exception:
        pass

    # 2. Fallback: Firebase Auth ID token
    fb_claims = _verify_firebase_id_token_sync(identity_token)
    if fb_claims and fb_claims.get("sub"):
        return {
            "sub": str(fb_claims["sub"]),
            "email": fb_claims.get("email"),
            "name": fb_claims.get("name"),
            "avatar": fb_claims.get("picture"),
        }

    raise ValueError("Invalid or expired Apple identity token")


async def authenticate_social_user(
    *,
    provider: str,
    id_token: str,
    fallback_name: Optional[str] = None,
    fallback_email: Optional[str] = None,
    phone: Optional[str] = None,
) -> tuple[Any, bool]:
    """
    Verify social provider token, find or create User, and return (user, is_new_user).
    """
    if not id_token or not id_token.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Identity token is required.",
        )

    try:
        if provider == "google":
            claims = await asyncio.to_thread(_verify_google_token_sync, id_token.strip())
        elif provider == "apple":
            claims = await asyncio.to_thread(_verify_apple_token_sync, id_token.strip())
        else:
            raise ValueError(f"Unsupported social provider: {provider}")
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        )

    provider_id = claims["sub"]
    email = (claims.get("email") or fallback_email or "").strip().lower() or None
    display_name = (
        (fallback_name or "").strip()
        or (claims.get("name") or "").strip()
        or (email.split("@")[0] if email else "Inara Member")
    )
    avatar = claims.get("avatar")

    # 1. Find existing user by (provider, providerId)
    user = await prisma.user.find_first(
        where={"provider": provider, "providerId": provider_id}
    )

    # 2. If not linked yet, look up by email
    if not user and email:
        user = await prisma.user.find_unique(where={"email": email})

    is_new_user = False

    if user:
        if not user.isActive:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Account is deactivated.",
            )
        if is_service_account_email(user.email):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Service accounts cannot sign in via social providers.",
            )
        if str(getattr(user, "instructorType", "LEAD") or "LEAD") == "DROP_IN":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Drop-in instructors do not have portal login access.",
            )

        update_data: dict[str, Any] = {
            "isVerified": True,
            "lastLoginAt": datetime.now(timezone.utc),
        }
        if not getattr(user, "provider", None):
            update_data["provider"] = provider
            update_data["providerId"] = provider_id
        if not user.avatar and avatar:
            update_data["avatar"] = avatar
        if phone and not user.phone:
            update_data["phone"] = phone

        user = await prisma.user.update(where={"id": user.id}, data=update_data)
    else:
        if not email:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email address could not be retrieved from social provider.",
            )

        is_new_user = True
        user = await prisma.user.create(
            data={
                "email": email,
                "passwordHash": None,
                "name": display_name,
                "phone": phone,
                "avatar": avatar,
                "role": UserRole.USER,
                "provider": provider,
                "providerId": provider_id,
                "isActive": True,
                "isVerified": True,
                "lastLoginAt": datetime.now(timezone.utc),
            }
        )

    return user, is_new_user
