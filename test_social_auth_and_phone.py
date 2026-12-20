import os
import sys
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import httpx
from fastapi import HTTPException

backend_dir = os.path.dirname(os.path.abspath(__file__))
os.chdir(backend_dir)
sys.path.insert(0, backend_dir)

from app.api.v1.dependencies import get_current_active_user
from app.core.phone_utils import normalize_and_validate_phone, require_valid_user_phone
from app.main import app


class TestSocialAuthAndPhone(unittest.TestCase):
    def test_valid_qatar_numbers(self):
        self.assertEqual(normalize_and_validate_phone("+97452013171"), "+97452013171")
        self.assertEqual(normalize_and_validate_phone("+974 5201 3171"), "+97452013171")
        self.assertEqual(normalize_and_validate_phone("52013171"), "+97452013171")
        self.assertEqual(normalize_and_validate_phone("052013171"), "+97452013171")

    def test_valid_bangladesh_numbers(self):
        self.assertEqual(normalize_and_validate_phone("+8801842236265"), "+8801842236265")
        self.assertEqual(normalize_and_validate_phone("+880 01842236265"), "+8801842236265")
        self.assertEqual(normalize_and_validate_phone("01842236265"), "+8801842236265")

    def test_valid_international_numbers(self):
        self.assertEqual(normalize_and_validate_phone("+1 (555) 123-4567"), "+15551234567")
        self.assertEqual(normalize_and_validate_phone("00447911123456"), "+447911123456")

    def test_invalid_numbers_raise(self):
        for bad in ("", "   ", "123", "+9741234", "+880123"):
            with self.assertRaises(ValueError):
                normalize_and_validate_phone(bad)

    def test_require_valid_user_phone(self):
        user_ok = SimpleNamespace(phone="+97452013171")
        self.assertEqual(require_valid_user_phone(user_ok), "+97452013171")

        user_missing = SimpleNamespace(phone=None)
        with self.assertRaises(HTTPException) as ctx:
            require_valid_user_phone(user_missing)
        self.assertEqual(ctx.exception.status_code, 400)

    def test_social_routes_registered(self):
        paths = {route.path for route in app.routes}
        self.assertIn("/api/v1/auth/google", paths)
        self.assertIn("/api/v1/auth/apple", paths)


class TestUpdateUserPhoneClearing(unittest.IsolatedAsyncioTestCase):
    async def test_empty_phone_multipart_clears_phone_to_none(self):
        updated_user = SimpleNamespace(
            id="u1",
            email="u1@example.com",
            name="kahim uddin",
            bio=None,
            avatar=None,
            phone=None,
            gender=None,
            dateOfBirth=None,
            role="USER",
            isActive=True,
            isVerified=True,
            createdAt=datetime.now(timezone.utc),
        )
        user_mock = SimpleNamespace(update=AsyncMock(return_value=updated_user))
        app.dependency_overrides[get_current_active_user] = lambda: SimpleNamespace(id="u1")
        try:
            with patch("app.api.v1.users.prisma") as prisma_mock:
                prisma_mock.user = user_mock
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    res = await client.patch(
                        "/api/v1/users/update",
                        files={"name": (None, "kahim uddin"), "phone": (None, "")},
                    )
        finally:
            app.dependency_overrides.pop(get_current_active_user, None)

        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.json()["phone"])
        user_mock.update.assert_awaited_once()
        self.assertEqual(
            user_mock.update.await_args.kwargs["data"],
            {"name": "kahim uddin", "phone": None},
        )

    async def test_omitted_phone_multipart_does_not_overwrite_phone(self):
        updated_user = SimpleNamespace(
            id="u1",
            email="u1@example.com",
            name="Updated Name",
            bio=None,
            avatar=None,
            phone="+97452013171",
            gender=None,
            dateOfBirth=None,
            role="USER",
            isActive=True,
            isVerified=True,
            createdAt=datetime.now(timezone.utc),
        )
        user_mock = SimpleNamespace(update=AsyncMock(return_value=updated_user))
        app.dependency_overrides[get_current_active_user] = lambda: SimpleNamespace(id="u1")
        try:
            with patch("app.api.v1.users.prisma") as prisma_mock:
                prisma_mock.user = user_mock
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    res = await client.patch(
                        "/api/v1/users/update",
                        files={"name": (None, "Updated Name")},
                    )
        finally:
            app.dependency_overrides.pop(get_current_active_user, None)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["phone"], "+97452013171")
        user_mock.update.assert_awaited_once()
        self.assertEqual(
            user_mock.update.await_args.kwargs["data"],
            {"name": "Updated Name"},
        )

    async def test_instructor_profile_me_and_update_include_speciality_and_background_image(self):
        instructor_row = SimpleNamespace(
            id="inst_1",
            email="lead@inarayoga.com",
            name="Lead Coach",
            bio="10 years experience",
            speciality="Vinyasa Flow",
            avatar="https://cdn.example.com/avatar.png",
            address="https://cdn.example.com/bg.png",
            phone="+97455505301",
            gender="Female",
            dateOfBirth=None,
            role="INSTRUCTOR",
            isActive=True,
            isVerified=True,
            createdAt=datetime.now(timezone.utc),
        )
        updated_row = SimpleNamespace(
            id="inst_1",
            email="lead@inarayoga.com",
            name="Lead Coach Updated",
            bio="Ashtanga and breathwork",
            speciality="Ashtanga",
            avatar="https://cdn.example.com/new-avatar.png",
            address="https://cdn.example.com/new-bg.png",
            phone="+97455505301",
            gender="Female",
            dateOfBirth=None,
            role="INSTRUCTOR",
            isActive=True,
            isVerified=True,
            createdAt=datetime.now(timezone.utc),
        )
        user_mock = SimpleNamespace(update=AsyncMock(return_value=updated_row))
        app.dependency_overrides[get_current_active_user] = lambda: instructor_row
        try:
            with patch("app.api.v1.users.prisma") as prisma_mock, patch(
                "app.api.v1.users.upload_image",
                new_callable=AsyncMock,
                side_effect=[
                    "https://cdn.example.com/new-avatar.png",
                    "https://cdn.example.com/new-bg.png",
                ],
            ) as mock_upload:
                prisma_mock.user = user_mock
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    me_res = await client.get("/api/v1/users/me")
                    patch_res = await client.patch(
                        "/api/v1/users/update",
                        data={
                            "name": "Lead Coach Updated",
                            "speciality": "Ashtanga",
                            "bio": "Ashtanga and breathwork",
                            "phone": "55505301",
                        },
                        files={
                            "avatar": ("avatar.png", b"pngbytes", "image/png"),
                            "backgroundImage": ("bg.png", b"bgbytes", "image/png"),
                        },
                    )
        finally:
            app.dependency_overrides.pop(get_current_active_user, None)

        self.assertEqual(me_res.status_code, 200)
        self.assertEqual(me_res.json()["speciality"], "Vinyasa Flow")
        self.assertEqual(me_res.json()["backgroundImage"], "https://cdn.example.com/bg.png")

        self.assertEqual(patch_res.status_code, 200)
        self.assertEqual(patch_res.json()["speciality"], "Ashtanga")
        self.assertEqual(patch_res.json()["backgroundImage"], "https://cdn.example.com/new-bg.png")
        self.assertEqual(mock_upload.await_count, 2)
        self.assertEqual(
            user_mock.update.await_args.kwargs["data"],
            {
                "name": "Lead Coach Updated",
                "bio": "Ashtanga and breathwork",
                "speciality": "Ashtanga",
                "avatar": "https://cdn.example.com/new-avatar.png",
                "address": "https://cdn.example.com/new-bg.png",
                "phone": "+97455505301",
            },
        )


if __name__ == "__main__":
    unittest.main()
