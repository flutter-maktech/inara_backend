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
from app.services.member_service import (
    MemberService,
    _send_member_invitation_email,
    _send_member_welcome_notification_email,
)
from app.services.roleMatrix_service import _send_invitation_email


class TestInviteBrandingEmailAndMandatoryFields(unittest.IsolatedAsyncioTestCase):
    async def test_static_inara_logo_served(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://api.inarayoga.com",
        ) as client:
            res = await client.get("/static/inara-logo.png")

        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.headers.get("content-type", "").startswith("image/png"))
        self.assertGreater(len(res.content), 1000)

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
            self.assertTrue(item["text"])
            self.assertIn("Doha, The Pearl", item["text"])
            self.assertIn("+974 5550 5301", item["text"])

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

        self.assertEqual(team_form.status_code, 200)
        t_html = team_form.text
        self.assertIn("/static/inara-logo.png", t_html)
        self.assertIn("Doha, The Pearl", t_html)
        self.assertIn("+974 5550 5301", t_html)
        self.assertIn("#675146", t_html)
        self.assertNotIn("#2e7d32", t_html)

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
                    find_unique=AsyncMock(return_value=None),
                    create=AsyncMock(return_value=created_user),
                )

                res_bad_phone = await client.post(
                    "/api/v1/members/invitations/accept",
                    json={
                        "inviteToken": "tok_m",
                        "name": "Jane Doe",
                        "phone": "12",
                        "gender": "Female",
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
                        "password": "Password123!",
                    },
                )

        self.assertEqual(res_ok.status_code, 201)
        user_create_data = prisma_mock.user.create.await_args.kwargs["data"]
        self.assertEqual(user_create_data["phone"], "+97455505301")
        self.assertEqual(user_create_data["gender"], "Female")

    async def test_delete_member_purges_child_records_via_shared_service(self):
        admin_caller = SimpleNamespace(id="admin_1", role="ADMIN")
        target_member = SimpleNamespace(id="member_1", role="USER")

        with patch("app.services.member_service.prisma") as prisma_mock, patch(
            "app.services.member_service.purge_and_delete_user",
            new_callable=AsyncMock,
            return_value={"bookingsRemoved": 2},
        ) as mock_purge:
            prisma_mock.user = SimpleNamespace(
                find_unique=AsyncMock(side_effect=[admin_caller, target_member])
            )
            res = await MemberService.delete_member("admin_1", "member_1")

        mock_purge.assert_awaited_once_with("member_1")
        self.assertEqual(res["memberId"], "member_1")
        self.assertEqual(res["message"], "Member account deleted successfully")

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


if __name__ == "__main__":
    unittest.main()
