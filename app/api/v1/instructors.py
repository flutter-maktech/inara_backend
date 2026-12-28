"""
Instructors API Router
======================
Instructors = Users with role == INSTRUCTOR.

Endpoints:
  GET    /instructors                         → Paginated instructor list + search
  GET    /instructors/export/excel            → Export instructor list to Excel
  GET    /instructors/{instructor_id}         → Instructor profile + upcoming classes
  PATCH  /instructors/{instructor_id}         → Edit instructor details
  DELETE /instructors/{instructor_id}         → Deactivate (default) or permanently
                                                 delete (force=true) an instructor
"""

from fastapi import APIRouter, Depends, Query, Response, Form, UploadFile, File
from typing import Optional
from pydantic import EmailStr
from app.core.cloudinary_service import upload_image

from app.models.instructor_model import (
    DropInInstructorCreate,
    InstructorListResponse,
    InstructorProfile,
    InstructorUpdate,
)
from app.services.instructor_service import InstructorService
from app.api.v1.dependencies import get_current_active_user

router = APIRouter()


# ─────────────────────────────────────────────────────────────────
# EXPORT — must be defined BEFORE
# ─────────────────────────────────────────────────────────────────

@router.get("/export/excel")
async def export_instructors_to_excel(
    search: Optional[str] = None,
    instructorType: Optional[str] = Query(None, description="Filter by LEAD or DROP_IN"),
    current_user=Depends(get_current_active_user)
):
    """
    Export full instructor list to Excel (.xlsx).

    **UI Reference:** Download button on Instructors page (Image 5)
    **Access:** Admin / Manager only
    """
    excel_file = await InstructorService.export_instructors_to_excel(
        caller_id=current_user.id,
        search=search,
        instructor_type=instructorType,
    )
    return Response(
        content=excel_file.read(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=instructors_export.xlsx"}
    )


# ─────────────────────────────────────────────────────────────────
# GET ALL INSTRUCTORS
# ─────────────────────────────────────────────────────────────────

@router.get("", response_model=InstructorListResponse)
async def get_all_instructors(
    search: Optional[str] = None,
    instructorType: Optional[str] = Query(None, description="Filter by LEAD or DROP_IN"),
    page: int = 1,
    pageSize: int = 10,
    current_user=Depends(get_current_active_user)
):
    """
    Returns paginated instructor list.

    **Columns:** Name/Speciality, Total Classes, Favoured By, Total Students, Joined
    **Features:** Search by instructor name, optional filter by LEAD / DROP_IN
    **Access:** Admin / Manager only
    """
    return await InstructorService.get_all_instructors(
        caller_id=current_user.id,
        search=search,
        page=page,
        page_size=pageSize,
        instructor_type=instructorType,
    )


# ─────────────────────────────────────────────────────────────────
# CREATE DROP-IN INSTRUCTOR (NO PORTAL ACCESS / NO LOGIN)
# ─────────────────────────────────────────────────────────────────

async def _handle_create_drop_in(
    name: str,
    phone: Optional[str],
    email: Optional[str],
    speciality: Optional[str],
    bio: Optional[str],
    dateOfBirth: Optional[str],
    avatar: Optional[UploadFile],
    backgroundImage: Optional[UploadFile],
    caller_id: str,
) -> InstructorProfile:
    avatar_url = None
    if avatar and avatar.filename:
        avatar_url = await upload_image(avatar, folder="instructors/avatars")

    background_url = None
    if backgroundImage and backgroundImage.filename:
        background_url = await upload_image(backgroundImage, folder="instructors/backgrounds")

    clean_email = email.strip() if email and email.strip() else None

    create_obj = DropInInstructorCreate(
        name=name,
        phone=phone,
        email=clean_email,
        speciality=speciality,
        bio=bio,
        dateOfBirth=dateOfBirth,
        avatar=avatar_url,
        backgroundImage=background_url,
    )
    return await InstructorService.create_drop_in_instructor(
        caller_id=caller_id,
        data=create_obj,
    )


@router.post("/drop-in", response_model=InstructorProfile, status_code=201)
@router.post("", response_model=InstructorProfile, status_code=201)
async def create_drop_in_instructor(
    name: str = Form(...),
    phone: Optional[str] = Form(None),
    email: Optional[str] = Form(None),
    speciality: Optional[str] = Form(None),
    bio: Optional[str] = Form(None),
    dateOfBirth: Optional[str] = Form(None),
    avatar: UploadFile = File(default=None),
    backgroundImage: UploadFile = File(default=None),
    current_user=Depends(get_current_active_user),
):
    """
    Create a Drop-in Instructor profile directly from the Admin Dashboard.
    No login credentials, invitation email, or portal access is created.
    """
    return await _handle_create_drop_in(
        name=name,
        phone=phone,
        email=email,
        speciality=speciality,
        bio=bio,
        dateOfBirth=dateOfBirth,
        avatar=avatar,
        backgroundImage=backgroundImage,
        caller_id=current_user.id,
    )


# ─────────────────────────────────────────────────────────────────
# GET INSTRUCTOR PROFILE BY ID
# ─────────────────────────────────────────────────────────────────

@router.get("/{instructor_id}", response_model=InstructorProfile)
async def get_instructor_profile(
    instructor_id: str,
    current_user=Depends(get_current_active_user)
):
    """
    Full instructor profile (eye icon on instructor row).

    **Returns:**
    - Name, phone, email, speciality, bio
    - Profile image + background image
    - Upcoming classes (next 10, ordered by date)

    **UI Reference:** Instructor Details side panel (Image 7)
    **Access:** Any authenticated user
    """
    return await InstructorService.get_instructor_profile(
        instructor_id,
        caller_id=current_user.id,
    )


# ─────────────────────────────────────────────────────────────────
# UPDATE INSTRUCTOR
# ─────────────────────────────────────────────────────────────────

@router.patch("/{instructor_id}", response_model=InstructorProfile)
async def update_instructor(
    instructor_id: str,
    
    # ── Text fields ──────────────────────────────────────
    name: Optional[str] = Form(None),
    phone: Optional[str] = Form(None),
    email: Optional[EmailStr] = Form(None),
    speciality: Optional[str] = Form(None),
    bio: Optional[str] = Form(None),
    dateOfBirth: Optional[str] = Form(None),
    
    # ── Image files ──────────────────────────────────────
    avatar: UploadFile = File(default=None),
    backgroundImage: UploadFile = File(default=None),
    
    current_user=Depends(get_current_active_user)
):
    # Avatar upload
    avatar_url = None
    if avatar and avatar.filename:
        avatar_url = await upload_image(avatar, folder="instructors/avatars")
    
    # Background image upload
    background_url = None
    if backgroundImage and backgroundImage.filename:
        background_url = await upload_image(backgroundImage, folder="instructors/backgrounds")
    
    update_obj = InstructorUpdate(
        name=name,
        phone=phone,
        email=email,
        speciality=speciality,
        bio=bio,
        dateOfBirth=dateOfBirth,
        avatar=avatar_url,
        backgroundImage=background_url,
    )
    
    return await InstructorService.update_instructor(
        caller_id=current_user.id,
        instructor_id=instructor_id,
        data=update_obj
    )


# ─────────────────────────────────────────────────────────────────
# DELETE INSTRUCTOR (Admin and Manager)
# ─────────────────────────────────────────────────────────────────

@router.delete("/{instructor_id}")
async def delete_instructor(
    instructor_id: str,
    force: bool = Query(
        False,
        description=(
            "false (default) = permanently delete when the instructor has zero "
            "classes/courses, or anonymize and wipe all personal data while "
            "preserving historical class/course records. "
            "true = permanently delete only when zero classes/courses exist; "
            "returns 409 otherwise."
        ),
    ),
    keep_member: bool = Query(
        False,
        description=(
            "true = remove from Instructors list (convert role INSTRUCTOR -> USER) "
            "while keeping their Member mobile account, bookings, packages, and "
            "wallet intact."
        ),
    ),
    current_user=Depends(get_current_active_user)
):
    """
    Remove an instructor from the Instructor list:
      • `keep_member=true` → demotes INSTRUCTOR → USER, wipes instructor-only
        fields (speciality, background image), and keeps their Member account active.
      • `keep_member=false` + 0 classes/courses → permanently deletes the account
        and all user-owned data.
      • `keep_member=false` + teaching history → anonymizes the instructor row and
        wipes all personal info, auth tokens, and member-owned records while keeping
        past class/course history valid (`force=true` raises 409 instead).

    **UI Reference:** Delete action on Instructors page
    **Access:** Admin and Manager
    """
    return await InstructorService.delete_instructor(
        caller_id=current_user.id,
        instructor_id=instructor_id,
        force=force,
        keep_member=keep_member,
    )