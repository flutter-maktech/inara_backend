import os
import sys
import unittest
import httpx

backend_dir = os.path.dirname(os.path.abspath(__file__))
os.chdir(backend_dir)
sys.path.insert(0, backend_dir)

from app.core.config import Settings
from app.main import app
from app.services.member_service import build_store_qr_url


class TestStoreLinksAndQrEncoding(unittest.IsolatedAsyncioTestCase):
    def test_default_store_urls(self):
        defaults = Settings()
        self.assertEqual(
            defaults.IOS_APP_URL,
            "https://apps.apple.com/app/inara-yoga/id6759218108",
        )
        self.assertEqual(
            defaults.ANDROID_APP_URL,
            "https://play.google.com/store/apps/details?id=com.inara.georgeapp",
        )

    def test_qr_url_encodes_query_params(self):
        qr = build_store_qr_url(
            "https://play.google.com/store/apps/details?id=com.inara.georgeapp&hl=en",
            size=180,
        )
        self.assertIn(
            "data=https%3A%2F%2Fplay.google.com%2Fstore%2Fapps%2Fdetails%3Fid%3Dcom.inara.georgeapp%26hl%3Den&color=1a237e",
            qr,
        )

    async def test_accept_form_renders_updated_store_links(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://api.inarayoga.com",
        ) as client:
            res = await client.get("/api/v1/members/invitations/accept-form?token=test_tok")

        self.assertEqual(res.status_code, 200)
        body = res.text
        self.assertIn("https://apps.apple.com/app/inara-yoga/id6759218108", body)
        self.assertIn("https://play.google.com/store/apps/details?id=com.inara.georgeapp", body)
        self.assertIn("data=https%3A%2F%2Fplay.google.com%2Fstore%2Fapps%2Fdetails%3Fid%3Dcom.inara.georgeapp", body)
        self.assertIn("<svg", body)
        self.assertIn("Download on the", body)
        self.assertIn("Google Play", body)
        self.assertNotIn("🍎", body)
        self.assertNotIn("🤖", body)


if __name__ == "__main__":
    unittest.main()
