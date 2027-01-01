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

from app.models.classes_model import CancelClass
from app.services.booking_payment_service import BookingPaymentService
from app.services.classes_service import ClassesService
from app.services.instructor_service import InstructorService
from prisma.enums import BookingStatus, ClassStatus


class TestClassCancelAndRefunds(unittest.IsolatedAsyncioTestCase):
    async def test_member_gateway_cancel_uses_booking_payment_log_id(self):
        booking = SimpleNamespace(
            id="bkg_gw_1",
            userId="user_1",
            classId="cls_1",
            courseId=None,
            status="CONFIRMED",
            amountPaid=105.0,
            paymentMethod="GATEWAY",
            paymentLogId="plog_exact",
        )
        cls = SimpleNamespace(
            id="cls_1",
            title="Morning Flow",
            scheduledAt=datetime.now(timezone.utc) + timedelta(hours=6),
            availableSeat=4,
        )
        exact_log = SimpleNamespace(id="plog_exact", gatewayPaymentId="mf_pay_exact_999")

        with patch("app.services.booking_payment_service.prisma") as prisma_mock, patch(
            "app.services.booking_payment_service.PaymentService.make_refund",
            new_callable=AsyncMock,
            return_value={"refund_status": "Refunded"},
        ) as mock_refund, patch(
            "app.services.booking_payment_service.notify_user", new_callable=AsyncMock
        ):
            prisma_mock.booking = SimpleNamespace(
                find_unique=AsyncMock(return_value=booking),
                update=AsyncMock(),
            )
            prisma_mock.classes = SimpleNamespace(
                find_unique=AsyncMock(return_value=cls),
                update=AsyncMock(),
            )
            prisma_mock.paymentlog = SimpleNamespace(
                find_unique=AsyncMock(return_value=exact_log),
                find_first=AsyncMock(),
                update=AsyncMock(),
            )

            res = await BookingPaymentService.cancel_booking("user_1", "bkg_gw_1")

        self.assertEqual(res["status"], "CANCELLED")
        self.assertTrue(res["refund_eligible"])
        mock_refund.assert_awaited_once_with(
            payment_id="mf_pay_exact_999",
            amount=105.0,
            reason="Booking cancellation",
        )
        prisma_mock.paymentlog.find_first.assert_not_awaited()

    async def test_admin_cancel_class_refunds_wallet_package_and_gateway_bookings(self):
        cls = SimpleNamespace(
            id="cls_1",
            title="Sunset Yin",
            status=ClassStatus.SCHEDULED,
            bookings=[
                SimpleNamespace(
                    id="b_wallet",
                    userId="u_wallet",
                    status=BookingStatus.CONFIRMED,
                    amountPaid=105.0,
                    paymentMethod="WALLET",
                    paymentLogId=None,
                ),
                SimpleNamespace(
                    id="b_pkg",
                    userId="u_pkg",
                    status=BookingStatus.CONFIRMED,
                    amountPaid=0.0,
                    paymentMethod="PACKAGE",
                    paymentLogId="plog_pkg",
                ),
                SimpleNamespace(
                    id="b_gw",
                    userId="u_gw",
                    status=BookingStatus.CONFIRMED,
                    amountPaid=120.0,
                    paymentMethod="GATEWAY",
                    paymentLogId="plog_gw",
                ),
                SimpleNamespace(
                    id="b_pending",
                    userId="u_pending",
                    status=BookingStatus.PENDING,
                    amountPaid=120.0,
                    paymentMethod="GATEWAY",
                    paymentLogId=None,
                ),
            ],
        )

        logs_by_id = {
            "plog_pkg": SimpleNamespace(
                id="plog_pkg",
                gatewayResponse={"fundedByMembershipId": "mem_pkg_1"},
                gatewayPaymentId=None,
            ),
            "plog_gw": SimpleNamespace(
                id="plog_gw",
                gatewayResponse=None,
                gatewayPaymentId="mf_exact_123",
            ),
        }

        with patch("app.services.classes_service.ClassesService.check_class_permission", new_callable=AsyncMock, return_value=True), patch(
            "app.services.classes_service.prisma"
        ) as cls_prisma, patch(
            "app.services.booking_payment_service.prisma"
        ) as bp_prisma, patch(
            "app.services.booking_payment_service.WalletService.refund_to_wallet",
            new_callable=AsyncMock,
        ) as mock_wallet_refund, patch(
            "app.services.booking_payment_service._restore_package_session",
            new_callable=AsyncMock,
            return_value=True,
        ) as mock_pkg_restore, patch(
            "app.services.booking_payment_service.PaymentService.make_refund",
            new_callable=AsyncMock,
            return_value={"refund_status": "Refunded"},
        ) as mock_gw_refund, patch(
            "app.services.classes_service.dispatch_push_notification",
            new_callable=AsyncMock,
        ) as mock_notify:
            cls_prisma.classes = SimpleNamespace(
                find_unique=AsyncMock(return_value=cls),
                update=AsyncMock(),
            )
            cls_prisma.booking = SimpleNamespace(update=AsyncMock())
            cls_prisma.user = SimpleNamespace(
                find_unique=AsyncMock(side_effect=lambda where: SimpleNamespace(id=where["id"], email=f"{where['id']}@example.com"))
            )
            bp_prisma.paymentlog = SimpleNamespace(
                find_unique=AsyncMock(side_effect=lambda where: logs_by_id.get(where["id"])),
                update=AsyncMock(),
            )

            res = await ClassesService.cancel_class(
                CancelClass(
                    classId="cls_1",
                    reason="Instructor unavailable",
                    notifyParticipants=True,
                    refundPolicy="full",
                ),
                cancelled_by_user_id="admin_1",
            )

        self.assertEqual(res["refundedBookings"], 3)
        self.assertEqual(res["notificationsSent"], 3)
        mock_wallet_refund.assert_awaited_once()
        mock_pkg_restore.assert_awaited_once_with("mem_pkg_1")
        mock_gw_refund.assert_awaited_once_with(
            payment_id="mf_exact_123",
            amount=120.0,
            reason="Class cancelled: Instructor unavailable",
        )
        self.assertEqual(cls_prisma.booking.update.await_count, 4)
        self.assertEqual(mock_notify.await_count, 3)

    async def test_admin_cannot_double_cancel_class(self):
        already_cancelled = SimpleNamespace(id="cls_1", status=ClassStatus.CANCELLED, bookings=[])
        with patch("app.services.classes_service.ClassesService.check_class_permission", new_callable=AsyncMock, return_value=True), patch(
            "app.services.classes_service.prisma"
        ) as cls_prisma:
            cls_prisma.classes = SimpleNamespace(find_unique=AsyncMock(return_value=already_cancelled))
            with self.assertRaises(HTTPException) as ctx:
                await ClassesService.cancel_class(
                    CancelClass(classId="cls_1", reason="Duplicate"),
                    cancelled_by_user_id="admin_1",
                )
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_instructor_stats_exclude_cancelled_bookings_and_classes(self):
        classes_rows = [
            SimpleNamespace(
                bookings=[
                    SimpleNamespace(userId="u1", status=BookingStatus.CANCELLED),
                    SimpleNamespace(userId="u2", status=BookingStatus.CONFIRMED),
                ],
                wishlists=[],
            )
        ]
        with patch("app.services.instructor_service.prisma") as prisma_mock:
            prisma_mock.classes = SimpleNamespace(
                count=AsyncMock(return_value=2),
                find_many=AsyncMock(return_value=classes_rows),
            )
            prisma_mock.course = SimpleNamespace(
                count=AsyncMock(return_value=0),
                find_many=AsyncMock(return_value=[]),
            )
            stats = await InstructorService._compute_instructor_stats("inst_1")

        self.assertEqual(stats["total_students"], 1)

    @staticmethod
    def _mock_httpx_client(response):
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client.post = AsyncMock(return_value=response)
        return client

    async def test_verify_payment_extracts_payment_id_for_succss_typo(self):
        from app.core.payment_service import PaymentService

        mock_resp = SimpleNamespace(
            status_code=200,
            json=lambda: {
                "IsSuccess": True,
                "Data": {
                    "InvoiceId": 15438615,
                    "InvoiceStatus": "Paid",
                    "InvoiceValue": 90.0,
                    "InvoiceCurrencyIso": "QAR",
                    "CustomerReference": "BOOKING-TEST123",
                    "InvoiceTransactions": [
                        {
                            "PaymentId": "07076740103349125372",
                            "TransactionStatus": "Succss",
                        }
                    ],
                },
            },
        )
        fake_client = self._mock_httpx_client(mock_resp)

        with patch("app.core.payment_service.httpx.AsyncClient", return_value=fake_client):
            res = await PaymentService.verify_payment(key="15438615", key_type="InvoiceId")

        self.assertTrue(res["is_paid"])
        self.assertEqual(res["invoice_id"], "15438615")
        self.assertEqual(res["payment_id"], "07076740103349125372")

    async def test_make_refund_omits_supplier_field_and_surfaces_validation_errors(self):
        from app.core.payment_service import PaymentService

        mock_resp = SimpleNamespace(
            status_code=400,
            json=lambda: {
                "IsSuccess": False,
                "Message": "Invalid data",
                "ValidationErrors": [{"Name": "Key", "Error": "Invalid PaymentId"}],
            },
        )
        fake_client = self._mock_httpx_client(mock_resp)

        with patch("app.core.payment_service.httpx.AsyncClient", return_value=fake_client):
            with self.assertRaises(ValueError) as ctx:
                await PaymentService.make_refund(
                    payment_id="15438615",
                    amount=50.0,
                    reason="Class cancelled",
                    key_type="InvoiceId",
                )

        sent_payload = fake_client.post.call_args.kwargs["json"]
        self.assertNotIn("AmountDeductedFromSupplier", sent_payload)
        self.assertEqual(sent_payload["KeyType"], "InvoiceId")
        self.assertIn("Invalid PaymentId", str(ctx.exception))

    async def test_refund_booking_resolves_short_invoice_id_before_make_refund(self):
        booking = SimpleNamespace(
            id="bkg_short_1",
            userId="user_1",
            amountPaid=100.0,
            paymentMethod="GATEWAY",
            paymentLogId="plog_short",
        )
        short_log = SimpleNamespace(
            id="plog_short",
            gatewayPaymentId="15438615",
            gatewayInvoiceId="15438615",
        )

        with patch("app.services.booking_payment_service.prisma") as prisma_mock, patch(
            "app.services.booking_payment_service.PaymentService.verify_payment",
            new_callable=AsyncMock,
            return_value={"payment_id": "07076740103349125372"},
        ) as mock_verify, patch(
            "app.services.booking_payment_service.PaymentService.make_refund",
            new_callable=AsyncMock,
            return_value={"refund_status": "Refunded"},
        ) as mock_refund:
            prisma_mock.paymentlog = SimpleNamespace(
                find_unique=AsyncMock(return_value=short_log),
                update=AsyncMock(),
            )
            msg, restored, channel = await BookingPaymentService.refund_booking(
                booking=booking,
                title="Inara Flow",
                reason="Class cancelled",
            )

        self.assertEqual(channel, "gateway")
        self.assertFalse(restored)
        self.assertIn("original payment method", msg)
        mock_verify.assert_awaited_once_with(key="15438615", key_type="InvoiceId")
        mock_refund.assert_awaited_once_with(
            payment_id="07076740103349125372",
            amount=100.0,
            reason="Class cancelled",
        )

    async def test_refund_booking_falls_back_to_invoice_keytype_when_no_payment_id_resolved(self):
        booking = SimpleNamespace(
            id="bkg_short_2",
            userId="user_1",
            amountPaid=85.0,
            paymentMethod="GATEWAY",
            paymentLogId="plog_short_2",
        )
        short_log = SimpleNamespace(
            id="plog_short_2",
            gatewayPaymentId="15438615",
            gatewayInvoiceId=None,
        )

        with patch("app.services.booking_payment_service.prisma") as prisma_mock, patch(
            "app.services.booking_payment_service.PaymentService.verify_payment",
            new_callable=AsyncMock,
            return_value={"payment_id": ""},
        ), patch(
            "app.services.booking_payment_service.PaymentService.make_refund",
            new_callable=AsyncMock,
            return_value={"refund_status": "Refunded"},
        ) as mock_refund:
            prisma_mock.paymentlog = SimpleNamespace(
                find_unique=AsyncMock(return_value=short_log),
                update=AsyncMock(),
            )
            msg, restored, channel = await BookingPaymentService.refund_booking(
                booking=booking,
                title="Inara Course",
                reason="Course cancelled",
            )

        self.assertEqual(channel, "gateway")
        mock_refund.assert_awaited_once_with(
            payment_id="15438615",
            amount=85.0,
            reason="Course cancelled",
            key_type="InvoiceId",
        )


if __name__ == "__main__":
    unittest.main()
