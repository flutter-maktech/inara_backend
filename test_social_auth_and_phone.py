import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from fastapi import HTTPException

backend_dir = os.path.dirname(os.path.abspath(__file__))
os.chdir(backend_dir)
sys.path.insert(0, backend_dir)

from app.api.v1.users import update_user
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
    async def test_empty_phone_string_clears_phone_to_none(self):
        user_mock = SimpleNamespace(update=AsyncMock(return_value=SimpleNamespace(id="u1", phone=None)))
        current_user = SimpleNamespace(id="u1")

        with patch("app.api.v1.users.prisma") as prisma_mock:
            prisma_mock.user = user_mock
            await update_user(
                name=None,
                bio=None,
                phone="",
                gender=None,
                dateOfBirth=None,
                avatar=None,
                current_user=current_user,
            )

        user_mock.update.assert_awaited_once()
        self.assertEqual(user_mock.update.await_args.kwargs["data"], {"phone": None})

    async def test_omitted_phone_does_not_overwrite_phone(self):
        user_mock = SimpleNamespace(update=AsyncMock(return_value=SimpleNamespace(id="u1", phone="+97452013171")))
        current_user = SimpleNamespace(id="u1")

        with patch("app.api.v1.users.prisma") as prisma_mock:
            prisma_mock.user = user_mock
            await update_user(
                name="Updated Name",
                bio=None,
                phone=None,
                gender=None,
                dateOfBirth=None,
                avatar=None,
                current_user=current_user,
            )

        user_mock.update.assert_awaited_once()
        self.assertEqual(user_mock.update.await_args.kwargs["data"], {"name": "Updated Name"})


if __name__ == "__main__":
    unittest.main()
