"""Shared idempotent claim helper for gateway payment confirmations."""

import logging
from typing import Any, Optional

from app.db.db_client import prisma

logger = logging.getLogger(__name__)


async def claim_gateway_payment_log(
    *,
    module: str,
    reference_id: str,
    invoice_id: str,
) -> Optional[Any]:
    """
    Atomically claim an INITIATED/PENDING PaymentLog by transitioning it to
    SUCCESS only if its current status is not already SUCCESS.

    Returns the PaymentLog when this caller wins the claim, or None when the log
    does not exist or another concurrent webhook/callback already claimed it.
    """
    log = await prisma.paymentlog.find_first(
        where={"referenceId": reference_id, "module": module}
    )
    if not log:
        logger.error("%s payment log not found: ref=%s", module, reference_id)
        return None

    if log.status == "SUCCESS":
        logger.info("%s payment already confirmed for ref=%s — skipping", module, reference_id)
        return None

    claimed = await prisma.paymentlog.update_many(
        where={"id": log.id, "status": {"not": "SUCCESS"}},
        data={"status": "SUCCESS", "gatewayPaymentId": invoice_id},
    )
    if not claimed:
        logger.info("%s payment claimed concurrently for ref=%s — skipping", module, reference_id)
        return None

    return log
