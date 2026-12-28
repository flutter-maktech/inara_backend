"""
app/services/instructor_service.py
====================================
Business logic for the Instructors section.
"""

from datetime import datetime, timezone
from typing import Optional, Dict, Any
from io import BytesIO

import pandas as pd
from fastapi import HTTPException, status

from app.db.db_client import prisma
from app.models.instructor_model import (
    DropInInstructorCreate,
    InstructorBrief,
    InstructorListResponse,
    InstructorProfile,
    InstructorUpdate,
    UpcomingClassBrief,
    UpcomingCourseBrief,
)
from prisma.enums import UserRole, InstructorType, ClassStatus, CourseStatus, BookingStatus
from app.core.permissions import is_owner_or_allowed as _is_owner_or_allowed, Resource as _Resource
from app.core.account_deletion_service import anonymize_and_wipe_user, purge_and_delete_user
from app.core.dob_utils import validate_dob
from app.core.user_lookup import find_user_by_email_ci


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


class InstructorService:

    # ─────────────────────────────────────────
    # GUARD: admin / manager only
    # ─────────────────────────────────────────

    @staticmethod
    async def _require_admin_or_manager(user_id: str) -> None:
        user = await prisma.user.find_unique(where={"id": user_id})
        if not user or user.role not in [UserRole.ADMIN, UserRole.MANAGER]:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin or Manager access required",
            )

    @staticmethod
    async def _require_admin(user_id: str) -> None:
        user = await prisma.user.find_unique(where={"id": user_id})
        if not user or user.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin access required",
            )

    # ─────────────────────────────────────────
    # HELPER: compute all stats for one instructor
    # Single source of truth — shared by list, profile, and export.
    # ─────────────────────────────────────────

    @staticmethod
    async def _compute_instructor_stats(instructor_id: str) -> Dict[str, Any]:
        """
        Returns:
          total_classes, total_courses,
          favoured_by (union of class + course wishlist users),
          total_students (union of class + course booking users)
        """
        active_booking_statuses = {BookingStatus.CONFIRMED, BookingStatus.ATTENDED}

        # ── Classes ─────────────────────────────────────────────────
        total_classes = await prisma.classes.count(
            where={
                "instructorId": instructor_id,
                "status": {"not": ClassStatus.CANCELLED},
            }
        )
        instructor_classes = await prisma.classes.find_many(
            where={"instructorId": instructor_id},
            include={"bookings": True, "wishlists": True},
        )
        class_student_ids: set = set()
        class_wishlist_ids: set = set()
        for cls in instructor_classes:
            for b in cls.bookings:
                if b.status in active_booking_statuses:
                    class_student_ids.add(b.userId)
            for w in cls.wishlists:
                class_wishlist_ids.add(w.userId)

        # ── Courses ──────────────────────────────────────────────────
        total_courses = await prisma.course.count(
            where={
                "instructorId": instructor_id,
                "status": {"not": CourseStatus.CANCELLED},
            }
        )
        instructor_courses = await prisma.course.find_many(
            where={"instructorId": instructor_id},
            include={"bookings": True, "wishlists": True},
        )
        course_student_ids: set = set()
        course_wishlist_ids: set = set()
        for course in instructor_courses:
            for b in course.bookings:
                if b.status in active_booking_statuses:
                    course_student_ids.add(b.userId)
            for w in course.wishlists:
                course_wishlist_ids.add(w.userId)

        return {
            "total_classes":  total_classes,
            "total_courses":  total_courses,
            "favoured_by":    len(class_wishlist_ids | course_wishlist_ids),
            "total_students": len(class_student_ids  | course_student_ids),
        }

    @staticmethod
    def _can_manage_dob(caller: Any, target_user: Any) -> bool:
        """
        Strict privacy gate for Instructor date of birth:
          • Admin may view/edit DOB for both Lead and Drop-in instructors.
          • A Lead Instructor may view/edit ONLY their own DOB.
          • Everyone else (Managers, other Instructors, Members) gets None / 403.
        """
        if not caller or not target_user:
            return False
        if getattr(caller, "role", None) == UserRole.ADMIN:
            return True
        inst_type = str(getattr(target_user, "instructorType", "LEAD") or "LEAD").upper()
        return inst_type == "LEAD" and getattr(caller, "id", None) == getattr(target_user, "id", None)

    # ─────────────────────────────────────────
    # HELPER: build one InstructorBrief row
    # ─────────────────────────────────────────

    @staticmethod
    async def _build_instructor_brief(user, can_view_dob: bool = False) -> InstructorBrief:
        stats = await InstructorService._compute_instructor_stats(user.id)
        return InstructorBrief(
            id=user.id,
            name=user.name,
            email=user.email,
            phone=user.phone,
            avatar=user.avatar,
            backgroundImage=user.address,   
            speciality=user.speciality,     
            bio=user.bio,
            dateOfBirth=getattr(user, "dateOfBirth", None) if can_view_dob else None,
            instructorType=str(getattr(user, "instructorType", "LEAD") or "LEAD"),
            totalClasses=stats["total_classes"],
            totalCourses=stats["total_courses"],
            favouredBy=stats["favoured_by"],
            totalStudents=stats["total_students"],
            joinedAt=user.createdAt,
        )

    # ─────────────────────────────────────────
    # 1. GET ALL INSTRUCTORS
    # ─────────────────────────────────────────

    @staticmethod
    async def get_all_instructors(
        caller_id: str,
        search: Optional[str],
        page: int,
        page_size: int,
        instructor_type: Optional[str] = None,
    ) -> InstructorListResponse:
        """
        Paginated instructor list.
        Every field — including totalClasses, totalCourses,
        favouredBy, totalStudents — is returned for every row.
        """
        await InstructorService._require_admin_or_manager(caller_id)

        where: Dict[str, Any] = {"role": UserRole.INSTRUCTOR, "isActive": True}
        if instructor_type:
            normalized = instructor_type.strip().upper()
            if normalized in ("LEAD", "DROP_IN"):
                where["instructorType"] = (
                    InstructorType.DROP_IN if normalized == "DROP_IN" else InstructorType.LEAD
                )
        if search:
            where["OR"] = [
                {"name":  {"contains": search, "mode": "insensitive"}},
                {"email": {"contains": search, "mode": "insensitive"}},
            ]

        total       = await prisma.user.count(where=where)
        skip        = (page - 1) * page_size
        total_pages = max(1, (total + page_size - 1) // page_size)

        users = await prisma.user.find_many(
            where=where,
            skip=skip,
            take=page_size,
            order={"createdAt": "desc"},
        )

        caller = await prisma.user.find_unique(where={"id": caller_id})
        instructors = [
            await InstructorService._build_instructor_brief(
                u,
                can_view_dob=InstructorService._can_manage_dob(caller, u),
            )
            for u in users
        ]

        return InstructorListResponse(
            instructors=instructors,
            total=total,
            page=page,
            pageSize=page_size,
            totalPages=total_pages,
        )

    # ─────────────────────────────────────────
    # 2. GET INSTRUCTOR PROFILE BY ID
    # ─────────────────────────────────────────

    @staticmethod
    async def get_instructor_profile(
        instructor_id: str,
        caller_id: Optional[str] = None,
    ) -> InstructorProfile:
        """
        Full profile: stats + upcoming Classes list + upcoming Courses list.
        dateOfBirth is included ONLY for Admin (or the Lead Instructor viewing themselves).
        """
        user = await prisma.user.find_unique(where={"id": instructor_id})
        if not user or user.role != UserRole.INSTRUCTOR:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Instructor not found",
            )
        caller = await prisma.user.find_unique(where={"id": caller_id}) if caller_id else None
        can_view_dob = InstructorService._can_manage_dob(caller, user)

        now   = _now_utc()
        stats = await InstructorService._compute_instructor_stats(instructor_id)

        # ── Upcoming Classes ─────────────────────────────────────────
        upcoming_classes_raw = await prisma.classes.find_many(
            where={
                "instructorId": instructor_id,
                "status": ClassStatus.SCHEDULED,
                "scheduledAt": {"gt": now},
            },
            include={"bookings": True},
            order={"scheduledAt": "asc"},
            take=10,
        )

        upcoming_classes = []
        for cls in upcoming_classes_raw:
            booked = sum(
                1 for b in cls.bookings
                if b.status in (BookingStatus.CONFIRMED, BookingStatus.ATTENDED, BookingStatus.PENDING)
            )
            fallback_avail = max(0, (cls.maxParticipants or 0) - booked)
            avail_spots = (
                max(0, min(cls.availableSeat, fallback_avail))
                if cls.availableSeat is not None and cls.maxParticipants is not None
                else (max(0, cls.availableSeat) if cls.availableSeat is not None else fallback_avail)
            )
            upcoming_classes.append(
                UpcomingClassBrief(
                    id=cls.id,
                    title=cls.title,
                    difficulty=cls.difficulty,
                    scheduledAt=cls.scheduledAt,
                    duration=cls.duration,
                    price=cls.price or 0.0,
                    gender=cls.gender,
                    availableSpots=avail_spots,
                    totalSpots=cls.maxParticipants,
                    instructorName=user.name,
                    instructorAvatar=user.avatar,
                )
            )

        # ── Upcoming Courses ─────────────────────────────────────────
        upcoming_courses_raw = await prisma.course.find_many(
            where={
                "instructorId": instructor_id,
                "status": CourseStatus.SCHEDULED,
                "scheduledAt": {"gt": now},
            },
            include={"bookings": True},
            order={"scheduledAt": "asc"},
            take=10,
        )

        upcoming_courses = []
        for course in upcoming_courses_raw:
            booked = sum(
                1 for b in course.bookings
                if b.status in (BookingStatus.CONFIRMED, BookingStatus.ATTENDED, BookingStatus.PENDING)
            )
            fallback_avail = max(0, (course.maxParticipants or 0) - booked)
            avail_spots = (
                max(0, min(course.availableSeat, fallback_avail))
                if course.availableSeat is not None and course.maxParticipants is not None
                else (max(0, course.availableSeat) if course.availableSeat is not None else fallback_avail)
            )
            upcoming_courses.append(
                UpcomingCourseBrief(
                    id=course.id,
                    title=course.title,
                    difficulty=course.difficulty,
                    scheduledAt=course.scheduledAt,
                    duration=course.duration,
                    price=course.price or 0.0,
                    gender=course.gender,
                    availableSpots=avail_spots,
                    totalSpots=course.maxParticipants,
                    instructorName=user.name,
                    instructorAvatar=user.avatar,
                )
            )

        return InstructorProfile(
            id=user.id,
            name=user.name,
            email=user.email,
            phone=user.phone,
            avatar=user.avatar,
            backgroundImage=user.address,   # backgroundImage → user.address (unchanged)
            speciality=user.speciality,     # speciality → user.speciality (dedicated column)
            bio=user.bio,                   # bio → user.bio (dedicated column)
            dateOfBirth=getattr(user, "dateOfBirth", None) if can_view_dob else None,
            instructorType=str(getattr(user, "instructorType", "LEAD") or "LEAD"),
            joinedAt=user.createdAt,
            totalClasses=stats["total_classes"],
            totalCourses=stats["total_courses"],
            favouredBy=stats["favoured_by"],
            totalStudents=stats["total_students"],
            upcomingClasses=upcoming_classes,
            upcomingCourses=upcoming_courses,
        )

    # ─────────────────────────────────────────
    # 2B. CREATE DROP-IN INSTRUCTOR (NO PORTAL ACCESS)
    # ─────────────────────────────────────────

    @staticmethod
    async def create_drop_in_instructor(
        caller_id: str,
        data: DropInInstructorCreate,
    ) -> InstructorProfile:
        """
        Create a Drop-in Instructor profile directly (Admin / Manager only).
        Drop-in instructors have NO login credentials, NO password, and NO
        portal access — they exist strictly for class/course assignments.
        """
        await InstructorService._require_admin_or_manager(caller_id)

        clean_name = (data.name or "").strip()
        if not clean_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Instructor name is required",
            )

        clean_email = str(data.email).strip().lower() if data.email else None
        inactive_user = None
        if clean_email:
            active_user, inactive_user = await find_user_by_email_ci(prisma, clean_email)
            if active_user:
                active_role = str(getattr(active_user, "role", "USER") or "USER").lower()
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Email already in use by another active {active_role} account",
                )

        dob_value: Optional[str] = None
        if data.dateOfBirth is not None and data.dateOfBirth.strip():
            caller = await prisma.user.find_unique(where={"id": caller_id})
            if not caller or caller.role != UserRole.ADMIN:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Only Admin can set a Drop-in instructor's date of birth",
                )
            try:
                dob_value = validate_dob(
                    data.dateOfBirth, require_year=True, min_age_years=18
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=str(exc),
                )

        drop_in_data = {
            "name": clean_name,
            "email": clean_email,
            "passwordHash": None,
            "phone": data.phone.strip() if data.phone else None,
            "speciality": data.speciality.strip() if data.speciality else None,
            "bio": data.bio.strip() if data.bio else None,
            "avatar": data.avatar,
            "address": data.backgroundImage,
            "gender": None,
            "dateOfBirth": dob_value,
            "provider": None,
            "providerId": None,
            "lastLoginAt": None,
            "role": UserRole.INSTRUCTOR,
            "instructorType": InstructorType.DROP_IN,
            "isActive": True,
            "isVerified": False,
        }

        if inactive_user:
            user = await prisma.user.update(
                where={"id": inactive_user.id},
                data=drop_in_data,
            )
        else:
            user = await prisma.user.create(data=drop_in_data)

        return await InstructorService.get_instructor_profile(user.id, caller_id=caller_id)

    # ─────────────────────────────────────────
    # 3. UPDATE INSTRUCTOR
    # ─────────────────────────────────────────

    @staticmethod
    async def update_instructor(
        caller_id: str,
        instructor_id: str,
        data: InstructorUpdate,
    ) -> InstructorProfile:
        """
        PATCH instructor details.

        Access:
          • ADMIN, MANAGER  → may edit any instructor.
          • INSTRUCTOR      → may edit ONLY their own profile (ownership exception).
          • USER            → denied.

        Enforced by the central RBAC matrix (`Resource.INSTRUCTOR` + ownership).
        """
        # Authorize caller — matrix-allowed OR caller is the instructor row owner.
        caller = await prisma.user.find_unique(where={"id": caller_id})
        if not caller:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Authentication required",
            )
        if not _is_owner_or_allowed(
            user_role=str(caller.role),
            user_id=caller_id,
            resource_owner_id=instructor_id,
            resource=_Resource.INSTRUCTOR,
            action="update",
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have permission to edit this instructor",
            )

        instructor = await prisma.user.find_unique(where={"id": instructor_id})
        if not instructor or instructor.role != UserRole.INSTRUCTOR:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Instructor not found",
            )

        update_dict: Dict[str, Any] = {}

        if data.name is not None:
            update_dict["name"] = data.name

        if data.phone is not None:
            update_dict["phone"] = data.phone

        if data.email is not None:
            existing = await prisma.user.find_unique(where={"email": data.email})
            if existing and existing.id != instructor_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Email already in use by another account",
                )
            update_dict["email"] = data.email

        # Each field maps to its own dedicated column — no aliasing, no fallback logic
        if data.speciality is not None:
            update_dict["speciality"] = data.speciality

        if data.bio is not None:
            update_dict["bio"] = data.bio

        if data.avatar is not None:
            update_dict["avatar"] = data.avatar

        if data.backgroundImage is not None:
            update_dict["address"] = data.backgroundImage 

        if data.dateOfBirth is not None:
            if not InstructorService._can_manage_dob(caller, instructor):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="You don't have permission to edit this instructor's date of birth",
                )
            if data.dateOfBirth.strip():
                try:
                    update_dict["dateOfBirth"] = validate_dob(
                        data.dateOfBirth, require_year=True, min_age_years=18
                    )
                except ValueError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=str(exc),
                    )
            else:
                update_dict["dateOfBirth"] = None

        if not update_dict:
            return await InstructorService.get_instructor_profile(instructor_id, caller_id=caller_id)

        await prisma.user.update(where={"id": instructor_id}, data=update_dict)
        return await InstructorService.get_instructor_profile(instructor_id, caller_id=caller_id)

    # ─────────────────────────────────────────
    # 4. EXPORT TO EXCEL
    # ─────────────────────────────────────────

    @staticmethod
    async def export_instructors_to_excel(
        caller_id: str,
        search: Optional[str] = None,
        instructor_type: Optional[str] = None,
    ) -> BytesIO:
        """Export full instructor list to .xlsx — Admin / Manager only."""
        await InstructorService._require_admin_or_manager(caller_id)

        where: Dict[str, Any] = {"role": UserRole.INSTRUCTOR, "isActive": True}
        if instructor_type:
            normalized = instructor_type.strip().upper()
            if normalized in ("LEAD", "DROP_IN"):
                where["instructorType"] = (
                    InstructorType.DROP_IN if normalized == "DROP_IN" else InstructorType.LEAD
                )
        if search:
            where["OR"] = [
                {"name":  {"contains": search, "mode": "insensitive"}},
                {"email": {"contains": search, "mode": "insensitive"}},
            ]

        users = await prisma.user.find_many(where=where, order={"createdAt": "desc"})

        export_data = []
        for user in users:
            stats = await InstructorService._compute_instructor_stats(user.id)
            inst_type = str(getattr(user, "instructorType", "LEAD") or "LEAD")
            export_data.append({
                "Name":           user.name,
                "Type":           "Drop-in" if inst_type == "DROP_IN" else "Lead",
                "Email":          user.email or "N/A",
                "Phone":          user.phone or "N/A",
                "Speciality":     user.speciality or "N/A",   
                "Bio":            user.bio or "N/A",           
                "Total Classes":  stats["total_classes"],
                "Total Courses":  stats["total_courses"],
                "Favoured By":    stats["favoured_by"],
                "Total Students": stats["total_students"],
                "Joined":         user.createdAt.strftime("%Y-%m-%d"),
            })

        df = pd.DataFrame(export_data)
        output = BytesIO()
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            df.to_excel(writer, sheet_name="Instructors", index=False)
            ws = writer.sheets["Instructors"]
            for idx, col in enumerate(df.columns):
                max_len = max(df[col].astype(str).apply(len).max(), len(col)) + 2
                ws.column_dimensions[chr(65 + idx)].width = min(max_len, 50)
        output.seek(0)
        return output

    # ─────────────────────────────────────────
    # 5. DELETE INSTRUCTOR  (Admin only)
    # ─────────────────────────────────────────

    @staticmethod
    async def delete_instructor(
        caller_id: str,
        instructor_id: str,
        force: bool = False,
        keep_member: bool = False,
    ) -> Dict[str, Any]:
        """
        Delete or demote an instructor account:
          - keep_member=True: Removes from Instructor list (`role=USER`, clears
            instructor speciality/backgroundImage) while retaining Member access.
          - keep_member=False & 0 classes/courses: Permanently deletes user + all owned rows.
          - keep_member=False & >0 classes/courses:
              * force=True raises 409 Conflict.
              * force=False anonymizes & wipes all personal info, credentials, and tokens,
                freeing the email address for clean re-invitation while keeping historical
                class/course FKs intact.
        """
        await InstructorService._require_admin_or_manager(caller_id)

        instructor = await prisma.user.find_unique(where={"id": instructor_id})
        if not instructor or instructor.role != UserRole.INSTRUCTOR:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Instructor not found",
            )

        if keep_member:
            await prisma.user.update(
                where={"id": instructor_id},
                data={
                    "role": UserRole.USER,
                    "instructorType": InstructorType.LEAD,
                    "speciality": None,
                    "address": None,
                    "isActive": True,
                    "lastLoginAt": getattr(instructor, "lastLoginAt", None) or _now_utc(),
                },
            )
            return {
                "message": "Instructor removed from instructor list and kept as a Member",
                "instructorId": instructor_id,
                "action": "keep_member",
            }

        stats = await InstructorService._compute_instructor_stats(instructor_id)
        if stats["total_classes"] > 0 or stats["total_courses"] > 0:
            if force:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Cannot permanently delete this instructor: they have "
                        f"{stats['total_classes']} class(es) and {stats['total_courses']} "
                        f"course(s) on record, which other members may have booked, "
                        f"reviewed, or wishlisted. Use the default delete option "
                        f"to wipe personal data instead, or remove them as instructor "
                        f"while keeping their Member account."
                    ),
                )

            wiped = await anonymize_and_wipe_user(instructor_id)
            return {
                "message": "Instructor removed and all personal data wiped successfully",
                "instructorId": instructor_id,
                "action": "anonymize_wipe",
                **wiped,
            }

        removed = await purge_and_delete_user(instructor_id)
        return {
            "message": "Instructor permanently deleted",
            "instructorId": instructor_id,
            "action": "hard_delete",
            **removed,
        }