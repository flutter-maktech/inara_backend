import os
import sys
import unittest
from unittest.mock import AsyncMock, patch
import httpx

backend_dir = os.path.dirname(os.path.abspath(__file__))
os.chdir(backend_dir)
sys.path.insert(0, backend_dir)

from app.main import app
from app.core.config import settings
from app.core.notification_service import (
    sanitize_phone_number,
    _extract_template_body,
    clean_recipient_name,
)


class TestWhatsAppIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        transport = httpx.ASGITransport(app=app)
        self.client = httpx.AsyncClient(transport=transport, base_url="http://testserver")

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_settings_configured(self):
        self.assertEqual(settings.WHATSAPP_PHONE_NUMBER_ID, "1255902564273221")
        self.assertEqual(settings.WHATSAPP_API_VERSION, "v19.0")
        self.assertEqual(settings.WHATSAPP_BUSINESS_ACCOUNT_ID, "2022478045055062")
        self.assertEqual(settings.WHATSAPP_WEBHOOK_VERIFY_TOKEN, "inara_waba_verify_2026")
        self.assertEqual(settings.WHATSAPP_DEFAULT_TEMPLATE_NAME, "inara_yoga_utility")
        self.assertEqual(settings.WHATSAPP_DEFAULT_TEMPLATE_LANG, "en")
        self.assertTrue(len(settings.WHATSAPP_ACCESS_TOKEN) > 50)

    async def test_phone_sanitization(self):
        # Local Qatar numbers (8 digits) -> prepends 974
        self.assertEqual(sanitize_phone_number("52013171"), "97452013171")
        self.assertEqual(sanitize_phone_number("33123456"), "97433123456")
        # Qatar numbers with leading 0 (9 digits) -> strips 0 and prepends 974
        self.assertEqual(sanitize_phone_number("052013171"), "97452013171")

        # Full international with formatting symbols
        self.assertEqual(sanitize_phone_number("+974 5201 3171"), "97452013171")
        self.assertEqual(sanitize_phone_number("+974-5201-3171"), "97452013171")
        self.assertEqual(sanitize_phone_number("00974 5201 3171"), "97452013171")

        # Bangladesh numbers starting with 01
        self.assertEqual(sanitize_phone_number("01842236265"), "8801842236265")
        self.assertEqual(sanitize_phone_number("01792865431"), "8801792865431")

        # Other country code
        self.assertEqual(sanitize_phone_number("+1 (555) 123-4567"), "15551234567")

    async def test_clean_recipient_name(self):
        self.assertEqual(clean_recipient_name("bablu"), "Bablu")
        self.assertEqual(clean_recipient_name("Md.Tayob ali"), "Tayob")
        self.assertEqual(clean_recipient_name("Dr. Sarah Jenkins"), "Sarah")
        self.assertEqual(clean_recipient_name("Mr. John"), "John")
        self.assertEqual(clean_recipient_name(""), "Member")
        self.assertEqual(clean_recipient_name(None), "Member")

    async def test_extract_template_body(self):
        # Plain message should remain untouched
        msg = "Tomorrow's class will start at 10 AM."
        self.assertEqual(_extract_template_body(msg), msg)

        # Full template pasted by mistake should have inner message extracted
        full_paste = (
            "Hello {{1}}, a message from Inara Yoga.\n\n"
            "Our December schedule is now live!\n\n"
            "If you have any questions, simply reply to this message. We look forward to seeing you at the studio."
        )
        self.assertEqual(_extract_template_body(full_paste), "Our December schedule is now live!")

        # Pasted template with spaces between newlines and recipient name
        messy_paste = (
            "Hello Bablu, a message from Inara Yoga.\n \n"
            "I hope you are having a great day.\n \n"
            "If you have any questions, simply reply to this message. We look forward to seeing you at the studio."
        )
        self.assertEqual(_extract_template_body(messy_paste), "I hope you are having a great day.")

        # Multi-line message should convert newlines to single space (prevent Meta Error 132018)
        multi_line = "Line 1 notice\nLine 2 reminder"
        self.assertEqual(_extract_template_body(multi_line), "Line 1 notice Line 2 reminder")

    async def test_webhook_verification_success(self):
        challenge = "random_challenge_xyz_12345"
        resp = await self.client.get(
            "/api/v1/whatsapp/webhook",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "inara_waba_verify_2026",
                "hub.challenge": challenge,
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.text, challenge)

    async def test_webhook_verification_failure(self):
        resp = await self.client.get(
            "/api/v1/whatsapp/webhook",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "wrong_token",
                "hub.challenge": "test",
            },
        )
        self.assertEqual(resp.status_code, 403)

    async def test_webhook_event_post(self):
        payload = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "2022478045055062",
                    "changes": [
                        {
                            "value": {
                                "messaging_product": "whatsapp",
                                "metadata": {
                                    "display_phone_number": "+974 5201 3171",
                                    "phone_number_id": "1255902564273221"
                                },
                                "statuses": [
                                    {
                                        "id": "wamid.HBgL...",
                                        "status": "delivered",
                                        "timestamp": "1710000000",
                                        "recipient_id": "97452013171"
                                    }
                                ]
                            },
                            "field": "messages"
                        }
                    ]
                }
            ]
        }
        resp = await self.client.post("/api/v1/whatsapp/webhook", json=payload)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "ok"})

    async def test_webhook_inbound_message_sends_auto_reply_once(self):
        from app.api.v1.whatsapp_webhook import _RECENT_INBOUND_IDS
        _RECENT_INBOUND_IDS.clear()

        payload = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "2022478045055062",
                    "changes": [
                        {
                            "value": {
                                "messaging_product": "whatsapp",
                                "metadata": {
                                    "display_phone_number": "97452013171",
                                    "phone_number_id": "1255902564273221",
                                },
                                "messages": [
                                    {
                                        "from": "97455501234",
                                        "id": "wamid.inbound.unique.001",
                                        "timestamp": "1710000001",
                                        "text": {"body": "Hi, I want to reschedule"},
                                        "type": "text",
                                    }
                                ],
                            },
                            "field": "messages",
                        }
                    ],
                }
            ],
        }

        with patch("app.api.v1.whatsapp_webhook._whatsapp_ready", return_value=True), patch(
            "app.api.v1.whatsapp_webhook._whatsapp_send", new_callable=AsyncMock
        ) as mock_send:
            resp1 = await self.client.post("/api/v1/whatsapp/webhook", json=payload)
            resp2 = await self.client.post("/api/v1/whatsapp/webhook", json=payload)

        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(resp2.status_code, 200)
        mock_send.assert_awaited_once_with(
            phone="97455501234",
            message=(
                "Thank you for your message. This number sends notifications only. "
                "Please message us at +974 5550 5301, or tap here: wa.me/97455505301"
            ),
        )

    async def test_webhook_ignores_reaction_and_studio_echo(self):
        from app.api.v1.whatsapp_webhook import _RECENT_INBOUND_IDS
        _RECENT_INBOUND_IDS.clear()

        payload = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "2022478045055062",
                    "changes": [
                        {
                            "value": {
                                "messaging_product": "whatsapp",
                                "metadata": {
                                    "display_phone_number": "97452013171",
                                    "phone_number_id": "1255902564273221",
                                },
                                "messages": [
                                    {
                                        "from": "97455501234",
                                        "id": "wamid.reaction.001",
                                        "type": "reaction",
                                    },
                                    {
                                        "from": "97452013171",
                                        "id": "wamid.echo.001",
                                        "type": "text",
                                        "text": {"body": "echo"},
                                    },
                                ],
                            },
                            "field": "messages",
                        }
                    ],
                }
            ],
        }

        with patch("app.api.v1.whatsapp_webhook._whatsapp_ready", return_value=True), patch(
            "app.api.v1.whatsapp_webhook._whatsapp_send", new_callable=AsyncMock
        ) as mock_send:
            resp = await self.client.post("/api/v1/whatsapp/webhook", json=payload)

        self.assertEqual(resp.status_code, 200)
        mock_send.assert_not_awaited()

    async def test_webhook_returns_200_even_if_auto_reply_fails(self):
        from app.api.v1.whatsapp_webhook import _RECENT_INBOUND_IDS
        _RECENT_INBOUND_IDS.clear()

        payload = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "2022478045055062",
                    "changes": [
                        {
                            "value": {
                                "messaging_product": "whatsapp",
                                "metadata": {
                                    "display_phone_number": "97452013171",
                                    "phone_number_id": "1255902564273221",
                                },
                                "messages": [
                                    {
                                        "from": "97455501234",
                                        "id": "wamid.fail.001",
                                        "type": "text",
                                        "text": {"body": "Hello"},
                                    }
                                ],
                            },
                            "field": "messages",
                        }
                    ],
                }
            ],
        }

        with patch("app.api.v1.whatsapp_webhook._whatsapp_ready", return_value=True), patch(
            "app.api.v1.whatsapp_webhook._whatsapp_send",
            new_callable=AsyncMock,
            side_effect=RuntimeError("Meta API down"),
        ):
            resp = await self.client.post("/api/v1/whatsapp/webhook", json=payload)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "ok"})


if __name__ == "__main__":
    unittest.main()
