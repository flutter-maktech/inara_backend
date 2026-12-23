"""
app/models/auth.py
==================
Pydantic schemas for authentication endpoints.
"""

import re
from pydantic import BaseModel, EmailStr, field_validator
from typing import Optional
from app.core.dob_utils import validate_dob
from app.core.phone_utils import normalize_and_validate_phone


# ── Token Responses ───────────────────────────────────────────────────────────

class Token(BaseModel):
    """Response returned on successful login."""
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class SocialAuthToken(Token):
    """Response returned on Google / Apple social sign-in."""
    requiresPhone: bool = False
    isNewUser: bool = False


class AccessToken(BaseModel):
    """Response returned on successful token refresh."""
    access_token: str
    token_type: str = "bearer"


# ── Token Internals ───────────────────────────────────────────────────────────

class TokenData(BaseModel):
    email: Optional[str] = None


# ── Request Bodies ────────────────────────────────────────────────────────────

class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str
    name: Optional[str] = None
    phone: Optional[str] = None
    gender: Optional[str] = None
    # Format: "DD-MM-YYYY" (e.g. "25-12-1995") or legacy "DD-MM".
    dateOfBirth: Optional[str] = None

    @field_validator("dateOfBirth")
    @classmethod
    def validate_date_of_birth(cls, v: Optional[str]) -> Optional[str]:
        """Validate dateOfBirth in DD-MM-YYYY or DD-MM format."""
        return validate_dob(v, require_year=False)

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        return normalize_and_validate_phone(v)


class SocialAuthRequest(BaseModel):
    """Payload for POST /auth/google or POST /auth/apple."""
    idToken: str
    name: Optional[str] = None
    email: Optional[EmailStr] = None
    phone: Optional[str] = None

    @field_validator("phone")
    @classmethod
    def validate_social_phone(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        return normalize_and_validate_phone(v)


class OTPVerifyRequest(BaseModel):
    email: EmailStr
    code: str


class PasswordResetRequest(BaseModel):
    email: EmailStr


class PasswordResetConfirm(BaseModel):
    """
    Payload for POST /auth/reset-password.

    Fields:
      - email        : the account email address
      - otp_code     : the 6-digit code received via email (from forgot-password)
      - new_password : the new password to set (min 8 characters enforced at service layer)
    """
    email: EmailStr
    otp_code: str
    new_password: str


class RefreshTokenRequest(BaseModel):
    """Request body for POST /auth/refresh."""
    refresh_token: str


class LogoutRequest(BaseModel):
    """Request body for POST /auth/logout."""
    refresh_token: str