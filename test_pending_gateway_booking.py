import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from fastapi import HTTPException

backend_dir = os.path.dirname(os.path.abspath(__file__))
os.chdir(backend_dir)
sys.path.insert(0, backend_dir)

from app.api.v1.settings import get_my_upcoming_bookings
from app.services.booking_payment_service import _release_pending_and_validate_booking


class TestPendingGatewayBookingFix(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_confirmed_duplicate_booking(self):
        entity = SimpleNamespace(id="cls_1", availableSeat=5, maxParticipants=10)
        booking_mock = SimpleNamespace(
            find_many=AsyncMock(return_value=[SimpleNamespace(id="b1", status="CONFIRMED")]),
            update=AsyncMock(),
        )
        model_mock = SimpleNamespace(update=AsyncMock())

        with patch("app.services.booking_payment_service.prisma") as prisma_mock:
            prisma_mock.booking = booking_mock
            with self.assertRaises(HTTPException) as ctx:
                await _release_pending_and_validate_booking(
                    user_id="u1",
                    target_field="classId",
                    target_id="cls_1",
                    entity=entity,
                    entity_model=model_mock,
                    entity_label="class",
                )

        self.assertEqual(ctx.exception.status_code, 409)
        booking_mock.update.assert_not_awaited()
        model_mock.update.assert_not_awaited()

    async def test_cancels_abandoned_pending_and_restores_last_seat(self):
        entity = SimpleNamespace(id="cls_1", availableSeat=0, maxParticipants=8)
        updated_entity = SimpleNamespace(id="cls_1", availableSeat=1, maxParticipants=8)
        booking_mock = SimpleNamespace(
            find_many=AsyncMock(return_value=[SimpleNamespace(id="b_pending", status="PENDING")]),
            update=AsyncMock(),
        )
        model_mock = SimpleNamespace(update=AsyncMock(return_value=updated_entity))

        with patch("app.services.booking_payment_service.prisma") as prisma_mock:
            prisma_mock.booking = booking_mock
            result = await _release_pending_and_validate_booking(
                user_id="u1",
                target_field="classId",
                target_id="cls_1",
                entity=entity,
                entity_model=model_mock,
                entity_label="class",
            )

        self.assertEqual(result.availableSeat, 1)
        booking_mock.update.assert_awaited_once()
        model_mock.update.assert_awaited_once_with(
            where={"id": "cls_1"},
            data={"availableSeat": 1},
        )

    async def test_restored_seats_capped_at_max_participants(self):
        entity = SimpleNamespace(id="crs_1", availableSeat=9, maxParticipants=10)
        updated_entity = SimpleNamespace(id="crs_1", availableSeat=10, maxParticipants=10)
        booking_mock = SimpleNamespace(
            find_many=AsyncMock(
                return_value=[
                    SimpleNamespace(id="b_p1", status="PENDING"),
                    SimpleNamespace(id="b_p2", status="PENDING"),
                ]
            ),
            update=AsyncMock(),
        )
        model_mock = SimpleNamespace(update=AsyncMock(return_value=updated_entity))

        with patch("app.services.booking_payment_service.prisma") as prisma_mock:
            prisma_mock.booking = booking_mock
            result = await _release_pending_and_validate_booking(
                user_id="u1",
                target_field="courseId",
                target_id="crs_1",
                entity=entity,
                entity_model=model_mock,
                entity_label="course",
            )

        self.assertEqual(result.availableSeat, 10)
        self.assertEqual(booking_mock.update.await_count, 2)
        model_mock.update.assert_awaited_once_with(
            where={"id": "crs_1"},
            data={"availableSeat": 10},
        )

    async def test_raises_400_when_no_seats_and_no_pending(self):
        entity = SimpleNamespace(id="cls_1", availableSeat=0, maxParticipants=8)
        booking_mock = SimpleNamespace(
            find_many=AsyncMock(return_value=[]),
            update=AsyncMock(),
        )
        model_mock = SimpleNamespace(update=AsyncMock())

        with patch("app.services.booking_payment_service.prisma") as prisma_mock:
            prisma_mock.booking = booking_mock
            with self.assertRaises(HTTPException) as ctx:
                await _release_pending_and_validate_booking(
                    user_id="u1",
                    target_field="classId",
                    target_id="cls_1",
                    entity=entity,
                    entity_model=model_mock,
                    entity_label="class",
                )

        self.assertEqual(ctx.exception.status_code, 400)

    async def test_upcoming_bookings_only_queries_confirmed(self):
        booking_mock = SimpleNamespace(find_many=AsyncMock(return_value=[]))
        current_user = SimpleNamespace(id="u1")

        with patch("app.api.v1.settings.prisma") as prisma_mock:
            prisma_mock.booking = booking_mock
            res = await get_my_upcoming_bookings(page=1, page_size=20, current_user=current_user)

        self.assertEqual(res["total"], 0)
        self.assertEqual(booking_mock.find_many.await_count, 2)
        for call in booking_mock.find_many.await_args_list:
            self.assertEqual(call.kwargs["where"]["status"], "CONFIRMED")


if __name__ == "__main__":
    unittest.main()
