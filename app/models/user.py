"""
app/models/user.py
==================
Pydantic schemas for user profile endpoints.
"""

from pydantic import BaseModel, EmailStr, field_validator, model_validator
from typing import Any, Optional
from datetime import datetime

from app.core.dob_utils import validate_dob


def _validate_dob(v: Optional[str]) -> Optional[str]:
    """Shared validator for DD-MM-YYYY (or legacy DD-MM) date-of-birth values."""
    return validate_dob(v, require_year=False)


class UserBase(BaseModel):
    email: Optional[EmailStr] = None
    name: Optional[str] = None
    bio: Optional[str] = None
    avatar: Optional[str] = None


class UserCreate(UserBase):
    password: str
    role: str = "USER"
    phone: Optional[str] = None
    gender: Optional[str] = None
    # Day and month of birth only — year intentionally excluded for privacy.
    # Format: "DD-MM" e.g. "25-12" for 25th December.
    dateOfBirth: Optional[str] = None

    @field_validator("dateOfBirth")
    @classmethod
    def validate_date_of_birth(cls, v: Optional[str]) -> Optional[str]:
        return _validate_dob(v)


class UserUpdate(BaseModel):
    name: Optional[str] = None
    bio: Optional[str] = None
    speciality: Optional[str] = None
    avatar: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = None
    gender: Optional[str] = None
    # Users may update their birthday (day + month only).
    dateOfBirth: Optional[str] = None

    @field_validator("dateOfBirth")
    @classmethod
    def validate_date_of_birth(cls, v: Optional[str]) -> Optional[str]:
        return _validate_dob(v)


class UserResponse(UserBase):
    id: str
    role: str
    instructorType: Optional[str] = None
    isActive: bool
    isVerified: bool
    phone: Optional[str] = None
    gender: Optional[str] = None
    avatar: Optional[str] = None
    bio: Optional[str] = None
    speciality: Optional[str] = None
    backgroundImage: Optional[str] = None
    # DD-MM string or None — returned as-is from the database.
    dateOfBirth: Optional[str] = None
    createdAt: datetime

    @model_validator(mode="before")
    @classmethod
    def map_background_image(cls, data: Any) -> Any:
        """Expose User.address as backgroundImage for Lead Instructor self-profiles."""
        if isinstance(data, dict):
            if not data.get("backgroundImage") and data.get("address"):
                return {**data, "backgroundImage": data.get("address")}
            return data
        bg = getattr(data, "backgroundImage", None)
        addr = getattr(data, "address", None)
        if not bg and addr:
            return {
                "id": getattr(data, "id", None),
                "email": getattr(data, "email", None),
                "name": getattr(data, "name", None),
                "bio": getattr(data, "bio", None),
                "avatar": getattr(data, "avatar", None),
                "phone": getattr(data, "phone", None),
                "gender": getattr(data, "gender", None),
                "dateOfBirth": getattr(data, "dateOfBirth", None),
                "role": getattr(data, "role", None),
                "instructorType": getattr(data, "instructorType", None),
                "isActive": getattr(data, "isActive", True),
                "isVerified": getattr(data, "isVerified", False),
                "speciality": getattr(data, "speciality", None),
                "backgroundImage": addr,
                "createdAt": getattr(data, "createdAt", None),
            }
        return data

    class Config:
        from_attributes = True