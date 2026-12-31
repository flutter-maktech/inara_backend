from datetime import datetime, timedelta, timezone
from email import message_from_string
import os
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import httpx

backend_dir = os.path.dirname(os.path.abspath(__file__))
os.chdir(backend_dir)
sys.path.insert(0, backend_dir)

from app.core.email import send_email
from app.main import app
from app.models.instructor_model import DropInInstructorCreate
from app.models.roleMatrix_model import AcceptInvitationRequest, InviteTeamMember, UserRoleEnum
from app.services.instructor_service import InstructorService
from app.services.member_service import (
    MemberService,
    _send_member_invitation_email,
    _send_member_welcome_notification_email,
)
from app.services.roleMatrix_service import RoleMatrixService, _send_invitation_email


class TestInviteBrandingEmailAndMandatoryFields(unittest.IsolatedAsyncioTestCase):
    async def test_static_inara_logo_served(self):
        for path in ("/static/inara-logo.png", "/static/apple-logo.png", "/static/google-play-logo.png"):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://api.inarayoga.com",
            ) as client:
                res = await client.get(path)

            self.assertEqual(res.status_code, 200)
            self.assertTrue(res.headers.get("content-type", "").startswith("image/png"))
            self.assertGreater(len(res.content), 200)

    def test_send_email_includes_plain_text_and_deliverability_headers(self):
        sent_payloads = []

        class FakeSMTP:
            def __init__(self, host, port):
                pass

            def starttls(self):
                pass

            def login(self, user, pwd):
                pass

            def sendmail(self, from_addr, to_addr, raw_msg):
                sent_payloads.append((from_addr, to_addr, raw_msg))

            def quit(self):
                pass

        with patch("app.core.email.smtplib.SMTP", FakeSMTP):
            ok = send_email(
                email_to="member@example.com",
                subject="Test Invite",
                html_content="<html><body><h1>Hello</h1><p>Welcome to Studio</p></body></html>",
            )

        self.assertTrue(ok)
        self.assertEqual(len(sent_payloads), 1)
        raw = sent_payloads[0][2]
        parsed = message_from_string(raw)
        self.assertTrue(parsed["Reply-To"])
        self.assertIn("inarayoga.com>", parsed["Message-ID"])
        self.assertTrue(parsed["Date"])
        parts = {
            part.get_content_type(): part.get_payload(decode=True).decode("utf-8")
            for part in parsed.walk()
            if part.get_content_maintype() == "text"
        }
        self.assertIn("text/plain", parts)
        self.assertIn("text/html", parts)
        self.assertIn("Welcome to Studio", parts["text/plain"])
        self.assertIn("Welcome to Studio", parts["text/html"])

    def test_member_and_team_emails_use_inara_branding_and_plain_text(self):
        captured = []

        def fake_send_email(*, email_to, subject, html_content, text_content=None):
            captured.append(
                {
                    "email_to": email_to,
                    "subject": subject,
                    "html": html_content,
                    "text": text_content,
                }
            )
            return True

        with patch("app.services.member_service.send_email", side_effect=fake_send_email), patch(
            "app.services.roleMatrix_service.send_email", side_effect=lambda e, s, h, t=None: fake_send_email(email_to=e, subject=s, html_content=h, text_content=t)
        ):
            _send_member_invitation_email(
                email_to="member@example.com",
                invite_token="tok_m",
                inviter_name="Iman",
                invitee_name="Sara",
                base_url="https://api.inarayoga.com",
            )
            _send_member_welcome_notification_email(
                email_to="member@example.com",
                name="Sara",
            )
            _send_invitation_email(
                email_to="coach@example.com",
                invite_token="tok_i",
                inviter_name="Iman",
                role="INSTRUCTOR",
                base_url="https://api.inarayoga.com",
            )

        self.assertEqual(len(captured), 3)
        for item in captured:
            self.assertIn("/static/inara-logo.png", item["html"])
            self.assertIn("Doha, The Pearl", item["html"])
            self.assertIn("+974 5550 5301", item["html"])
            self.assertIn("#675146", item["html"])
            self.assertNotIn("#1a237e", item["html"])
            self.assertNotIn("#2e7d32", item["html"])
            self.assertNotIn("Iman", item["html"])
            self.assertTrue(item["text"])
            self.assertIn("Doha, The Pearl", item["text"])
            self.assertIn("+974 5550 5301", item["text"])
            self.assertNotIn("Iman", item["text"])

        # Verify updated invitation wording and grammar fix ("as an Instructor")
        member_invite, welcome_mail, team_invite = captured
        self.assertIn("/static/apple-logo.png", welcome_mail["html"])
        self.assertIn("/static/google-play-logo.png", welcome_mail["html"])
        self.assertIn("You are invited to become a member of", member_invite["html"])
        self.assertIn("You are invited to become a member of", member_invite["text"])
        self.assertIn("You are invited to join", team_invite["html"])
        self.assertIn("as an", team_invite["html"])
        self.assertNotIn("as a Instructor", team_invite["html"])
        self.assertIn("as an Instructor", team_invite["text"])

    async def test_accept_forms_rebranded_and_member_requires_phone_gender(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://api.inarayoga.com",
        ) as client:
            member_form = await client.get("/api/v1/members/invitations/accept-form?token=tok_m")
            team_form = await client.get("/api/v1/role-matrix/invitations/accept-form?token=tok_t")

        self.assertEqual(member_form.status_code, 200)
        m_html = member_form.text
        self.assertIn("/static/inara-logo.png", m_html)
        self.assertIn("Doha, The Pearl", m_html)
        self.assertIn("+974 5550 5301", m_html)
        self.assertIn("#675146", m_html)
        self.assertNotIn("(optional)", m_html)
        self.assertIn("Phone number is required.", m_html)
        self.assertIn("Please select your gender.", m_html)
        self.assertIn('id="dobDay"', m_html)
        self.assertIn('id="dobMonth"', m_html)
        self.assertIn('id="dobYear"', m_html)
        self.assertIn("You must be at least 18 years old", m_html)

        self.assertEqual(team_form.status_code, 200)
        t_html = team_form.text
        self.assertIn("/static/inara-logo.png", t_html)
        self.assertIn("Doha, The Pearl", t_html)
        self.assertIn("+974 5550 5301", t_html)
        self.assertIn("#675146", t_html)
        self.assertNotIn("#2e7d32", t_html)
        self.assertIn('id="dobDay"', t_html)
        self.assertIn('id="dobMonth"', t_html)
        self.assertIn('id="dobYear"', t_html)
        self.assertIn("You must be at least 18 years old", t_html)

    async def test_member_accept_api_enforces_phone_and_gender(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://api.inarayoga.com",
        ) as client:
            res_missing = await client.post(
                "/api/v1/members/invitations/accept",
                json={
                    "inviteToken": "tok_m",
                    "name": "Jane Doe",
                    "password": "Password123!",
                },
            )
            self.assertEqual(res_missing.status_code, 422)

            future = datetime.now(timezone.utc) + timedelta(days=5)
            invitation = SimpleNamespace(
                id="inv_1",
                email="jane@example.com",
                status="PENDING",
                expiresAt=future,
            )
            created_user = SimpleNamespace(
                id="usr_1",
                email="jane@example.com",
                name="Jane Doe",
            )

            with patch("app.services.member_service.prisma") as prisma_mock, patch(
                "app.services.member_service._send_member_welcome_notification_email"
            ):
                prisma_mock.memberinvitation = SimpleNamespace(
                    find_unique=AsyncMock(return_value=invitation),
                    update=AsyncMock(),
                )
                prisma_mock.user = SimpleNamespace(
                    find_many=AsyncMock(return_value=[]),
                    create=AsyncMock(return_value=created_user),
                )

                # Under 18 DOB rejected by schema validation
                underage_year = datetime.now(timezone.utc).year - 16
                res_underage = await client.post(
                    "/api/v1/members/invitations/accept",
                    json={
                        "inviteToken": "tok_m",
                        "name": "Jane Doe",
                        "phone": "55505301",
                        "gender": "Female",
                        "dateOfBirth": f"15-05-{underage_year}",
                        "password": "Password123!",
                    },
                )
                self.assertEqual(res_underage.status_code, 422)

                res_bad_phone = await client.post(
                    "/api/v1/members/invitations/accept",
                    json={
                        "inviteToken": "tok_m",
                        "name": "Jane Doe",
                        "phone": "12",
                        "gender": "Female",
                        "dateOfBirth": "15-05-1995",
                        "password": "Password123!",
                    },
                )
                self.assertEqual(res_bad_phone.status_code, 400)

                res_ok = await client.post(
                    "/api/v1/members/invitations/accept",
                    json={
                        "inviteToken": "tok_m",
                        "name": "Jane Doe",
                        "phone": "55505301",
                        "gender": "female",
                        "dateOfBirth": "1995-05-15",
                        "password": "Password123!",
                    },
                )

        self.assertEqual(res_ok.status_code, 201)
        user_create_data = prisma_mock.user.create.await_args.kwargs["data"]
        self.assertEqual(user_create_data["phone"], "+97455505301")
        self.assertEqual(user_create_data["gender"], "Female")
        self.assertEqual(user_create_data["dateOfBirth"], "15-05-1995")

    async def test_delete_member_purges_child_records_via_shared_service(self):
        admin_caller = SimpleNamespace(id="admin_1", role="ADMIN")
        target_member = SimpleNamespace(id="member_1", role="USER")

        with patch("app.services.member_service.prisma") as prisma_mock, patch(
            "app.services.member_service.purge_and_delete_user",
            new_callable=AsyncMock,
            return_value={"bookingsRemoved": 2},
        ) as mock_purge, patch(
            "app.services.member_service.anonymize_and_wipe_user",
            new_callable=AsyncMock,
            return_value={"bookingsRemoved": 1},
        ) as mock_wipe:
            prisma_mock.user = SimpleNamespace(
                find_unique=AsyncMock(side_effect=[admin_caller, target_member, admin_caller, target_member])
            )
            prisma_mock.classes = SimpleNamespace(count=AsyncMock(side_effect=[0, 2]))
            prisma_mock.course = SimpleNamespace(count=AsyncMock(side_effect=[0, 0]))
            res = await MemberService.delete_member("admin_1", "member_1")

            mock_purge.assert_awaited_once_with("member_1")
            self.assertEqual(res["memberId"], "member_1")
            self.assertEqual(res["message"], "Member account deleted successfully")

            res_former = await MemberService.delete_member("admin_1", "member_1")
            mock_wipe.assert_awaited_once_with("member_1")
            self.assertEqual(res_former["action"], "anonymize_wipe")

    async def test_member_brief_includes_bio_and_patch_can_clear_bio(self):
        from app.api.v1.dependencies import get_current_active_user
        from app.models.member_model import MemberBrief

        brief = MemberBrief(
            id="m1",
            name="Test Member",
            email="m1@example.com",
            bio="Loves Vinyasa",
            dateOfBirth="25-12",
            joinedAt=datetime.now(timezone.utc),
        )
        self.assertEqual(brief.bio, "Loves Vinyasa")

        caller = SimpleNamespace(id="admin_1", role="ADMIN")
        target = SimpleNamespace(id="m1", role="USER")
        updated = SimpleNamespace(
            id="m1",
            email="m1@example.com",
            name="Test Member",
            phone="+97455505301",
            gender="Female",
            avatar=None,
            bio=None,
            dateOfBirth="25-12",
            createdAt=datetime.now(timezone.utc),
        )

        app.dependency_overrides[get_current_active_user] = lambda: caller
        try:
            with patch("app.services.member_service.prisma") as prisma_mock:
                prisma_mock.user = SimpleNamespace(
                    find_unique=AsyncMock(side_effect=[caller, target]),
                    update=AsyncMock(return_value=updated),
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="https://api.inarayoga.com",
                ) as client:
                    res = await client.patch(
                        "/api/v1/members/m1",
                        files={"bio": (None, ""), "dateOfBirth": (None, "25-12")},
                    )
        finally:
            app.dependency_overrides.pop(get_current_active_user, None)

        self.assertEqual(res.status_code, 200)
        update_payload = prisma_mock.user.update.await_args.kwargs["data"]
        self.assertIsNone(update_payload["bio"])
        self.assertEqual(update_payload["dateOfBirth"], "25-12")
        self.assertEqual(res.json()["member"]["dateOfBirth"], "25-12")

        # Full DD-MM-YYYY birth year is also accepted and returned intact
        updated_with_year = SimpleNamespace(
            id="m1",
            email="m1@example.com",
            name="Test Member",
            phone="+97455505301",
            gender="Female",
            avatar=None,
            bio="Keeps year",
            dateOfBirth="25-12-1995",
            createdAt=datetime.now(timezone.utc),
        )
        app.dependency_overrides[get_current_active_user] = lambda: caller
        try:
            with patch("app.services.member_service.prisma") as prisma_mock2:
                prisma_mock2.user = SimpleNamespace(
                    find_unique=AsyncMock(side_effect=[caller, target]),
                    update=AsyncMock(return_value=updated_with_year),
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="https://api.inarayoga.com",
                ) as client:
                    res_year = await client.patch(
                        "/api/v1/members/m1",
                        files={"dateOfBirth": (None, "25-12-1995")},
                    )
        finally:
            app.dependency_overrides.pop(get_current_active_user, None)

        self.assertEqual(res_year.status_code, 200)
        self.assertEqual(
            prisma_mock2.user.update.await_args.kwargs["data"]["dateOfBirth"],
            "25-12-1995",
        )
        self.assertEqual(res_year.json()["member"]["dateOfBirth"], "25-12-1995")

    async def test_reinvite_deleted_lead_instructor_case_insensitive_and_save_dob(self):
        admin_user = SimpleNamespace(id="admin_1", role="ADMIN", name="Iman")
        deleted_instructor = SimpleNamespace(
            id="inst_deleted_1",
            email="George.karatzas@gmail.com",
            role="INSTRUCTOR",
            isActive=False,
        )
        created_inv = SimpleNamespace(
            id="inv_team_1",
            email="george.karatzas@gmail.com",
            role="INSTRUCTOR",
            status="PENDING",
            inviteToken="tok_lead_1",
            invitedBy="admin_1",
            expiresAt=datetime.now(timezone.utc) + timedelta(days=7),
            acceptedAt=None,
            createdAt=datetime.now(timezone.utc),
        )
        reactivated_user = SimpleNamespace(
            id="inst_deleted_1",
            email="george.karatzas@gmail.com",
            role="INSTRUCTOR",
            name="George Karatzas",
        )

        with patch("app.services.roleMatrix_service.prisma") as prisma_mock, patch(
            "app.services.roleMatrix_service._send_invitation_email", return_value=True
        ) as mock_mail:
            prisma_mock.user = SimpleNamespace(
                find_unique=AsyncMock(return_value=admin_user),
                find_many=AsyncMock(return_value=[deleted_instructor]),
                update=AsyncMock(return_value=reactivated_user),
            )
            prisma_mock.invitation = SimpleNamespace(
                find_many=AsyncMock(return_value=[]),
                create=AsyncMock(return_value=created_inv),
                find_unique=AsyncMock(return_value=created_inv),
                update=AsyncMock(),
            )

            invite_res = await RoleMatrixService.invite_team_member(
                data=InviteTeamMember(
                    email="george.karatzas@gmail.com",
                    role=UserRoleEnum.INSTRUCTOR,
                ),
                invited_by_user_id="admin_1",
                base_url="https://api.inarayoga.com",
            )
            self.assertEqual(invite_res.email, "george.karatzas@gmail.com")
            mock_mail.assert_called_once()

            accept_res = await RoleMatrixService.accept_invitation(
                AcceptInvitationRequest(
                    inviteToken="tok_lead_1",
                    name="George Karatzas",
                    phone="+97455505301",
                    dateOfBirth="10-03-1990",
                    password="Password123!",
                )
            )
            self.assertEqual(accept_res["userId"], "inst_deleted_1")
            update_data = prisma_mock.user.update.await_args.kwargs["data"]
            self.assertEqual(update_data["dateOfBirth"], "10-03-1990")
            self.assertEqual(update_data["instructorType"], "LEAD")
            self.assertTrue(update_data["isActive"])

    async def test_drop_in_instructor_reactivates_deleted_email(self):
        admin_user = SimpleNamespace(id="admin_1", role="ADMIN")
        deleted_user = SimpleNamespace(
            id="dropin_old_1",
            email="ImanElmahdi@icloud.com",
            role="INSTRUCTOR",
            isActive=False,
        )
        fake_profile = SimpleNamespace(id="dropin_old_1", name="Guest Teacher")

        with patch("app.services.instructor_service.prisma") as prisma_mock, patch.object(
            InstructorService, "get_instructor_profile", new_callable=AsyncMock, return_value=fake_profile
        ):
            prisma_mock.user = SimpleNamespace(
                find_unique=AsyncMock(return_value=admin_user),
                find_many=AsyncMock(return_value=[deleted_user]),
                update=AsyncMock(return_value=SimpleNamespace(id="dropin_old_1")),
                create=AsyncMock(),
            )
            res = await InstructorService.create_drop_in_instructor(
                caller_id="admin_1",
                data=DropInInstructorCreate(
                    name="Guest Teacher",
                    email="imanelmahdi@icloud.com",
                ),
            )

        self.assertEqual(res.id, "dropin_old_1")
        prisma_mock.user.create.assert_not_awaited()
        reactivate_data = prisma_mock.user.update.await_args.kwargs["data"]
        self.assertEqual(reactivate_data["email"], "imanelmahdi@icloud.com")
        self.assertEqual(reactivate_data["instructorType"], "DROP_IN")
        self.assertTrue(reactivate_data["isActive"])


if __name__ == "__main__":
    unittest.main()
