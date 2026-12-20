import asyncio
import json
import types
import unittest
from unittest.mock import AsyncMock, patch

from app.core.service_key_middleware import ServiceKeyMiddleware
from app.core.service_keys import (
    PROFILE_REPORTING,
    PROFILE_WEBSITE,
    ServicePrincipal,
    is_path_allowed,
    should_redact_response,
)


class WebsiteServiceKeyTests(unittest.TestCase):
    def test_website_profile_allows_studio_content_and_catalogue_paths(self):
        allowed = [
            "/api/v1/classes",
            "/api/v1/classes/",
            "/api/v1/courses",
            "/api/v1/instructors",
            "/api/v1/memberships/catalogue",
            "/api/v1/packages/catalogue",
            "/api/v1/store/products",
            "/api/v1/faq",
            "/api/v1/faq/",
            "/api/v1/about-us",
            "/api/v1/about-us/",
            "/api/v1/about-us/whatsapp",
            "/api/v1/about-us/call",
            "/api/v1/news",
            "/api/v1/news/",
            "/api/v1/news/cm123abc",
            "/api/v1/news/cm123abc/",
            "/api/v1/terms-conditions",
            "/api/v1/privacy-policy",
        ]
        for path in allowed:
            with self.subTest(path=path):
                self.assertTrue(is_path_allowed(path, PROFILE_WEBSITE))

    def test_website_profile_blocks_private_and_nested_paths(self):
        blocked = [
            "/api/v1/members",
            "/api/v1/users/profile",
            "/api/v1/bookings",
            "/api/v1/payments/history",
            "/api/v1/news/cm123/extra",
            "/api/v1/about-us/unknown",
            "/api/v1/faq/edit",
        ]
        for path in blocked:
            with self.subTest(path=path):
                self.assertFalse(is_path_allowed(path, PROFILE_WEBSITE))

    def test_redaction_skipped_only_for_public_studio_content_on_website_profile(self):
        unredacted = [
            "/api/v1/faq",
            "/api/v1/about-us",
            "/api/v1/about-us/whatsapp",
            "/api/v1/about-us/call",
            "/api/v1/news",
            "/api/v1/news/cm123abc",
            "/api/v1/terms-conditions",
            "/api/v1/privacy-policy",
        ]
        redacted = [
            "/api/v1/classes",
            "/api/v1/courses",
            "/api/v1/instructors",
            "/api/v1/memberships/catalogue",
            "/api/v1/packages/catalogue",
            "/api/v1/store/products",
        ]
        for path in unredacted:
            with self.subTest(unredacted=path):
                self.assertFalse(should_redact_response(path, PROFILE_WEBSITE))
        for path in redacted:
            with self.subTest(redacted=path):
                self.assertTrue(should_redact_response(path, PROFILE_WEBSITE))
        # Reporting profile keeps global redaction setting behavior unchanged.
        self.assertTrue(should_redact_response("/api/v1/about-us", PROFILE_REPORTING))

    def _run_middleware(self, method: str, path: str, downstream_payload: dict):
        async def downstream(scope, receive, send):
            body = json.dumps(downstream_payload).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            })
            await send({"type": "http.response.body", "body": body, "more_body": False})

        middleware = ServiceKeyMiddleware(downstream)
        principal = ServicePrincipal(
            key_hash="a" * 64,
            key_id="key-1",
            user=types.SimpleNamespace(id="svc-web", role="USER"),
            profile=PROFILE_WEBSITE,
        )

        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "headers": [(b"x-api-key", b"inara_live_website_test_key")],
            "client": ("127.0.0.1", 12345),
        }
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        with patch(
            "app.core.service_key_middleware.resolve_service_principal",
            new=AsyncMock(return_value=principal),
        ):
            asyncio.run(middleware(scope, receive, send))

        status = sent[0]["status"]
        body_bytes = b"".join(msg.get("body", b"") for msg in sent[1:])
        return status, json.loads(body_bytes.decode("utf-8"))

    def test_middleware_preserves_studio_contact_and_still_redacts_instructors(self):
        status, about_data = self._run_middleware(
            "GET",
            "/api/v1/about-us",
            {
                "id": "about-1",
                "ourStory": "Founded in Doha.",
                "email": "welcome@inarayoga.com",
                "phoneNumber": "+974 5550 5301",
                "location": "Doha, The Pearl",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(about_data["email"], "welcome@inarayoga.com")
        self.assertEqual(about_data["phoneNumber"], "+974 5550 5301")

        status, faq_data = self._run_middleware(
            "GET",
            "/api/v1/faq",
            {
                "id": "faq-1",
                "type": "FAQ",
                "content": "Contact welcome@inarayoga.com for studio questions.",
            },
        )
        self.assertEqual(status, 200)
        self.assertIn("welcome@inarayoga.com", faq_data["content"])

        status, instructors_data = self._run_middleware(
            "GET",
            "/api/v1/instructors",
            {
                "instructors": [
                    {
                        "id": "inst-1",
                        "name": "Dana",
                        "email": "dana@example.com",
                        "phone": "+97412345678",
                        "totalStudents": 42,
                        "favouredBy": 10,
                    }
                ]
            },
        )
        self.assertEqual(status, 200)
        inst = instructors_data["instructors"][0]
        self.assertNotIn("email", inst)
        self.assertNotIn("phone", inst)
        self.assertNotIn("totalStudents", inst)
        self.assertNotIn("favouredBy", inst)

        status, blocked_write = self._run_middleware("POST", "/api/v1/news", {})
        self.assertEqual(status, 403)
        self.assertIn("read-only", blocked_write["detail"])

        status, blocked_path = self._run_middleware("GET", "/api/v1/members", {})
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
