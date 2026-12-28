import asyncio
from datetime import datetime, timedelta, timezone
import os
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi import HTTPException

backend_dir = os.path.dirname(os.path.abspath(__file__))
os.chdir(backend_dir)
sys.path.insert(0, backend_dir)

from app.api.v1.dependencies import get_current_user
from app.core import payment_guards, security
from app.models.instructor_model import InstructorUpdate
from app.services.instructor_service import InstructorService
from app.services.package_payment_service import PackagePaymentService
from app.services.package_service import PackageService, _encode_time_restriction
from prisma.enums import InstructorType, UserRole


class TestBacklogItemsAToI(unittest.IsolatedAsyncioTestCase):
    def test_dob_visibility_privacy_gate(self):
        admin = SimpleNamespace(id="adm_1", role=UserRole.ADMIN)
        manager = SimpleNamespace(id="mgr_1", role=UserRole.MANAGER)
        member = SimpleNamespace(id="usr_1", role=UserRole.USER)
        lead_self = SimpleNamespace(id="ins_lead", role=UserRole.INSTRUCTOR, instructorType=InstructorType.LEAD)
        other_lead = SimpleNamespace(id="ins_other", role=UserRole.INSTRUCTOR, instructorType=InstructorType.LEAD)
        drop_in = SimpleNamespace(id="ins_drop", role=UserRole.INSTRUCTOR, instructorType=InstructorType.DROP_IN)

        # Item A: Lead Instructor DOB visible ONLY to Admin and self
        self.assertTrue(InstructorService._can_manage_dob(admin, lead_self))
        self.assertTrue(InstructorService._can_manage_dob(lead_self, lead_self))
        self.assertFalse(InstructorService._can_manage_dob(other_lead, lead_self))
        self.assertFalse(InstructorService._can_manage_dob(manager, lead_self))
        self.assertFalse(InstructorService._can_manage_dob(member, lead_self))

        # Item C: Drop-in Instructor DOB visible ONLY to Admin
        self.assertTrue(InstructorService._can_manage_dob(admin, drop_in))
        self.assertFalse(InstructorService._can_manage_dob(manager, drop_in))
        self.assertFalse(InstructorService._can_manage_dob(lead_self, drop_in))
        self.assertFalse(InstructorService._can_manage_dob(member, drop_in))

    async def test_update_instructor_rejects_non_admin_dob_edit(self):
        manager = SimpleNamespace(id="mgr_1", role=UserRole.MANAGER)
        drop_in = SimpleNamespace(
            id="ins_drop",
            role=UserRole.INSTRUCTOR,
            instructorType=InstructorType.DROP_IN,
            name="Drop In",
            email=None,
            phone=None,
            avatar=None,
            address=None,
            speciality=None,
            bio=None,
            dateOfBirth="10-05-1990",
            createdAt=datetime.now(timezone.utc),
        )

        async def find_user(where):
            if where.get("id") == "mgr_1":
                return manager
            if where.get("id") == "ins_drop":
                return drop_in
            return None

        with patch("app.services.instructor_service.prisma") as prisma_mock:
            prisma_mock.user = SimpleNamespace(find_unique=AsyncMock(side_effect=find_user))
            with self.assertRaises(HTTPException) as ctx:
                await InstructorService.update_instructor(
                    caller_id="mgr_1",
                    instructor_id="ins_drop",
                    data=InstructorUpdate(dateOfBirth="01-01-1992"),
                )
            self.assertEqual(ctx.exception.status_code, 403)

    async def test_delete_instructor_keep_member_and_anonymize_wipe(self):
        admin = SimpleNamespace(id="adm_1", role=UserRole.ADMIN)
        instructor = SimpleNamespace(
            id="ins_1",
            role=UserRole.INSTRUCTOR,
            instructorType=InstructorType.LEAD,
            email="george@example.com",
            lastLoginAt=None,
        )

        with patch("app.services.instructor_service.prisma") as prisma_mock:
            prisma_mock.user = SimpleNamespace(
                find_unique=AsyncMock(side_effect=lambda where: admin if where.get("id") == "adm_1" else instructor),
                update=AsyncMock(),
            )
            res_keep = await InstructorService.delete_instructor(
                caller_id="adm_1",
                instructor_id="ins_1",
                keep_member=True,
            )
            self.assertEqual(res_keep["action"], "keep_member")
            update_data = prisma_mock.user.update.call_args.kwargs["data"]
            self.assertEqual(update_data["role"], UserRole.USER)
            self.assertIsNone(update_data["speciality"])
            self.assertIsNone(update_data["address"])

        with patch("app.services.instructor_service.prisma") as prisma_mock, patch(
            "app.services.instructor_service.InstructorService._compute_instructor_stats",
            new_callable=AsyncMock,
            return_value={"total_classes": 2, "total_courses": 0, "favoured_by": 0, "total_students": 1},
        ), patch(
            "app.services.instructor_service.anonymize_and_wipe_user",
            new_callable=AsyncMock,
            return_value={"bookingsRemoved": 0},
        ) as mock_anon:
            prisma_mock.user = SimpleNamespace(
                find_unique=AsyncMock(side_effect=lambda where: admin if where.get("id") == "adm_1" else instructor),
            )
            res_wipe = await InstructorService.delete_instructor(
                caller_id="adm_1",
                instructor_id="ins_1",
                keep_member=False,
            )
            self.assertEqual(res_wipe["action"], "anonymize_wipe")
            mock_anon.assert_awaited_once_with("ins_1")

    async def test_jwt_uid_binding_blocks_old_token_after_recreation(self):
        old_token = security.create_access_token({"sub": "member@example.com", "uid": "old_user_id"})
        recreated_user = SimpleNamespace(id="new_user_id", email="member@example.com", isActive=True)
        request = SimpleNamespace(state=SimpleNamespace(service_principal=None))

        with patch("app.api.v1.dependencies.prisma") as prisma_mock:
            prisma_mock.user = SimpleNamespace(find_unique=AsyncMock(return_value=recreated_user))
            with self.assertRaises(HTTPException) as ctx:
                await get_current_user(request=request, token=old_token, service_api_key=None)
            self.assertEqual(ctx.exception.status_code, 401)

    async def test_instructor_profile_counts_attended_bookings_for_available_spots(self):
        user = SimpleNamespace(
            id="ins_1",
            name="Iman",
            email="iman@example.com",
            phone=None,
            avatar=None,
            address=None,
            speciality="Flow",
            bio=None,
            dateOfBirth="15-05-1990",
            role=UserRole.INSTRUCTOR,
            instructorType=InstructorType.LEAD,
            createdAt=datetime.now(timezone.utc),
        )
        admin_caller = SimpleNamespace(id="adm_1", role=UserRole.ADMIN)
        mgr_caller = SimpleNamespace(id="mgr_1", role=UserRole.MANAGER)
        cls = SimpleNamespace(
            id="cls_1",
            title="Iman's Morning Flow",
            difficulty="ALL_LEVELS",
            scheduledAt=datetime.now(timezone.utc) + timedelta(days=1),
            duration="3600",
            price=105.0,
            gender="ALL",
            maxParticipants=12,
            availableSeat=11,
            bookings=[SimpleNamespace(status="ATTENDED")],
        )

        with patch("app.services.instructor_service.prisma") as prisma_mock, patch(
            "app.services.instructor_service.InstructorService._compute_instructor_stats",
            new_callable=AsyncMock,
            return_value={"total_classes": 1, "total_courses": 0, "favoured_by": 0, "total_students": 1},
        ):
            async def find_user(where):
                uid = where.get("id")
                if uid == "ins_1":
                    return user
                if uid == "adm_1":
                    return admin_caller
                if uid == "mgr_1":
                    return mgr_caller
                return None

            prisma_mock.user = SimpleNamespace(find_unique=AsyncMock(side_effect=find_user))
            prisma_mock.classes = SimpleNamespace(find_many=AsyncMock(return_value=[cls]))
            prisma_mock.course = SimpleNamespace(find_many=AsyncMock(return_value=[]))

            profile_admin = await InstructorService.get_instructor_profile("ins_1", caller_id="adm_1")
            self.assertEqual(profile_admin.upcomingClasses[0].availableSpots, 11)
            self.assertEqual(profile_admin.dateOfBirth, "15-05-1990")

            profile_mgr = await InstructorService.get_instructor_profile("ins_1", caller_id="mgr_1")
            self.assertIsNone(profile_mgr.dateOfBirth)

    async def test_decrement_session_targets_exact_membership_id(self):
        ms_exact = SimpleNamespace(
            id="ms_chosen",
            name="Demo Package",
            paymentLogId="plog_2",
            progress=0.0,
        )
        pkg = SimpleNamespace(
            name="Demo Package",
            allowedClasses=[],
            timeRestriction=_encode_time_restriction("None", 10),
        )
        with patch("app.services.package_service.prisma") as prisma_mock:
            prisma_mock.membership = SimpleNamespace(
                find_many=AsyncMock(return_value=[ms_exact]),
                update=AsyncMock(),
            )
            prisma_mock.paymentlog = SimpleNamespace(
                find_unique=AsyncMock(return_value=SimpleNamespace(id="plog_2", module="PACKAGE"))
            )
            prisma_mock.package = SimpleNamespace(find_first=AsyncMock(return_value=pkg))

            await PackageService.decrement_session_for_user(
                "user_1",
                "cls_1",
                membership_id="ms_chosen",
            )
            where_passed = prisma_mock.membership.find_many.call_args.kwargs["where"]
            self.assertEqual(where_passed["id"], "ms_chosen")
            prisma_mock.membership.update.assert_awaited_once_with(
                where={"id": "ms_chosen"},
                data={"progress": 1.0},
            )

    async def test_concurrent_gateway_package_confirmation_creates_single_membership(self):
        log_state = {"status": "INITIATED"}
        log_obj = SimpleNamespace(
            id="plog_pkg_1",
            status="INITIATED",
            gatewayResponse={"package_id": "pkg_1", "auto_renew": False},
        )
        pkg = SimpleNamespace(id="pkg_1", name="Demo Package", durationDays=30)

        async def fake_update_many(where, data):
            if log_state["status"] == "SUCCESS":
                return 0
            log_state["status"] = data["status"]
            return 1

        with patch("app.core.payment_guards.prisma") as guard_prisma, patch(
            "app.services.package_payment_service.prisma"
        ) as pkg_prisma, patch(
            "app.services.package_payment_service._activate_package_membership",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(
                id="ms_new",
                endDate=datetime.now(timezone.utc) + timedelta(days=30),
            ),
        ) as mock_activate, patch(
            "app.services.package_payment_service.notify_user", new_callable=AsyncMock
        ):
            guard_prisma.paymentlog = SimpleNamespace(
                find_first=AsyncMock(return_value=log_obj),
                update_many=AsyncMock(side_effect=fake_update_many),
            )
            pkg_prisma.membership = SimpleNamespace(find_first=AsyncMock(return_value=None))
            pkg_prisma.package = SimpleNamespace(find_unique=AsyncMock(return_value=pkg))
            pkg_prisma.paymentlog = SimpleNamespace(update=AsyncMock())

            await asyncio.gather(
                PackagePaymentService.confirm_gateway_package("u1", "PKG-1", "inv-1", 20.0),
                PackagePaymentService.confirm_gateway_package("u1", "PKG-1", "inv-1", 20.0),
            )
            self.assertEqual(mock_activate.await_count, 1)


if __name__ == "__main__":
    unittest.main()
