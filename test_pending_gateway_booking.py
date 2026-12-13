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
from app.services.booking_payment_service import (
    _release_pending_and_validate_booking,
    _upsert_pending_gateway_booking,
)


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

    async def test_upsert_pending_reuses_cancelled_row_for_unique_constraint(self):
        existing_row = SimpleNamespace(id="b_old", status="CANCELLED")
        updated_row = SimpleNamespace(id="b_old", status="PENDING")
        booking_mock = SimpleNamespace(
            find_first=AsyncMock(return_value=existing_row),
            update=AsyncMock(return_value=updated_row),
            create=AsyncMock(),
        )

        with patch("app.services.booking_payment_service.prisma") as prisma_mock:
            prisma_mock.booking = booking_mock
            res = await _upsert_pending_gateway_booking(
                user_id="u1",
                target_field="classId",
                target_id="cls_1",
                amount=20.0,
            )

        self.assertEqual(res.id, "b_old")
        booking_mock.create.assert_not_awaited()
        booking_mock.update.assert_awaited_once()
        update_kwargs = booking_mock.update.await_args.kwargs
        self.assertEqual(update_kwargs["where"], {"id": "b_old"})
        self.assertEqual(update_kwargs["data"]["status"], "PENDING")
        self.assertEqual(update_kwargs["data"]["paymentMethod"], "GATEWAY")
        self.assertEqual(update_kwargs["data"]["amountPaid"], 20.0)

    async def test_upsert_pending_creates_when_no_prior_row(self):
        created_row = SimpleNamespace(id="b_new", status="PENDING")
        booking_mock = SimpleNamespace(
            find_first=AsyncMock(return_value=None),
            update=AsyncMock(),
            create=AsyncMock(return_value=created_row),
        )

        with patch("app.services.booking_payment_service.prisma") as prisma_mock:
            prisma_mock.booking = booking_mock
            res = await _upsert_pending_gateway_booking(
                user_id="u1",
                target_field="courseId",
                target_id="crs_1",
                amount=50.0,
            )

        self.assertEqual(res.id, "b_new")
        booking_mock.update.assert_not_awaited()
        booking_mock.create.assert_awaited_once_with(
            data={
                "userId": "u1",
                "courseId": "crs_1",
                "status": "PENDING",
                "paymentMethod": "GATEWAY",
                "amountPaid": 50.0,
            }
        )


if __name__ == "__main__":
    unittest.main()
