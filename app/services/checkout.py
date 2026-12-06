"""
Confirmación de los pagos de Mercado Pago (ADR-012). Las tres vías (webhook, la consulta de la web al volver de MP
y la conciliación) le preguntan a MP en qué quedó y terminan en los mismos pasos de la saga (ADR-010):
apply_charge, fail o mark_refunded. Repetirlas no hace nada: lo frena el estado del pago.

Un cobro rechazado deja el pago `failed`. Si el comprador después paga en el mismo checkout, ese cobro llega a un
pago que ya no está pendiente y la saga lo devuelve (la misma compensación de siempre).
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from app.models import Payment
from app.services import payment_saga, premium
from app.services.mercadopago import CHECKOUT_METHOD, PREAPPROVAL_PREFIX, MercadoPago, payment_id_from

logger = logging.getLogger("payments.checkout")


async def confirm(sessions: payment_saga.SessionFactory, mp: MercadoPago, mp_payment: dict[str, Any]) -> None:
    """Aplica un cobro de Checkout Pro según MP (`mp_payment` es GET /v1/payments/{id}, nunca un webhook)."""
    payment_id = payment_id_from(mp_payment.get("external_reference"))
    if payment_id is None:
        return
    async with sessions() as session:
        payment = await session.get(Payment, payment_id)
    # Los cobros de las suscripciones también llegan como `payment`: esos los aplica apply_authorized_payment
    if payment is None or payment.payment_method != CHECKOUT_METHOD:
        return

    reference = str(mp_payment["id"])
    mp_status = mp_payment.get("status")
    if mp_status == "approved":
        applied = await payment_saga.apply_charge(sessions, mp, payment_id, reference)
        if applied.status == "completed" and applied.payment_reference != reference:
            # Pagó dos veces el mismo pago (dos checkouts del mismo reintento): el segundo cobro se devuelve
            logger.warning("Cobro %s repetido para el pago %s: se devuelve", reference, payment_id)
            await mp.refund(reference)
    elif mp_status in ("rejected", "cancelled"):
        await payment_saga.fail(sessions, payment_id, mp_payment.get("status_detail") or mp_status)
    elif mp_status in ("refunded", "charged_back"):
        await payment_saga.mark_refunded(sessions, payment_id, reference)
    # pending, in_process, authorized: todavía no hay resultado


async def sync(sessions: payment_saga.SessionFactory, mp: MercadoPago, payment: Payment) -> None:
    """Le pregunta a MP por un pago pendiente nuestro (sin webhook) y lo aplica si ya hay resultado."""
    if payment.payment_method == CHECKOUT_METHOD:
        charges = await mp.search_payments(str(payment.id))
        # Un aprobado manda; si no hay, el último intento
        charge = next((c for c in charges if c.get("status") == "approved"), charges[-1] if charges else None)
        if charge is not None:
            await confirm(sessions, mp, charge)
    elif payment.kind == "premium_renewal":
        # MP ya lo cobró (record_charge) pero no se llegó a aplicar: el cobro está en la Idempotency-Key
        await payment_saga.apply_charge(sessions, mp, payment.id, payment.idempotency_key.removeprefix("mp_payment:"))
    elif payment.kind == "premium" and payment.payment_method:
        preapproval_id = payment.payment_method.removeprefix(PREAPPROVAL_PREFIX)
        await premium.apply_preapproval(sessions, mp, await mp.get_preapproval(preapproval_id))


async def handle_notification(
    sessions: payment_saga.SessionFactory, mp: MercadoPago, topic: str | None, data_id: str
) -> None:
    """Un webhook ya verificado: pide el recurso a MP y lo aplica. Los demás tipos se ignoran."""
    if topic == "payment":
        await confirm(sessions, mp, await mp.get_payment(data_id))
    elif topic == "subscription_preapproval":
        await premium.apply_preapproval(sessions, mp, await mp.get_preapproval(data_id))
    elif topic == "subscription_authorized_payment":
        await premium.apply_authorized_payment(sessions, mp, await mp.get_authorized_payment(data_id))


async def reconcile(
    sessions: payment_saga.SessionFactory,
    mp: MercadoPago,
    *,
    older_than: timedelta = payment_saga.RECONCILE_AFTER,
    timeout: timedelta = payment_saga.PENDING_TIMEOUT,
    now: datetime | None = None,
    limit: int = 50,
) -> int:
    """
    Los pagos de MP que siguen pendientes (se perdió el webhook): los sincroniza con MP. Los que pasan `timeout`
    sin cobro quedan `failed` (la preferencia ya venció; la suscripción se cancela). Devuelve cuántos cerró.
    """
    now = now or datetime.now(UTC)
    async with sessions() as session:
        stale = list(
            (
                await session.execute(
                    select(Payment)
                    .where(
                        Payment.status == "pending",
                        Payment.updated_at < now - older_than,
                        Payment.payment_method.startswith("mp_"),
                    )
                    .order_by(Payment.updated_at)
                    .limit(limit)
                )
            ).scalars()
        )

    closed = 0
    for payment in stale:
        try:
            await sync(sessions, mp, payment)
            async with sessions() as session:
                current = await session.get_one(Payment, payment.id)
            if current.status == "pending" and current.created_at < now - timeout:
                if current.payment_method.startswith(PREAPPROVAL_PREFIX):
                    await mp.cancel_preapproval(current.payment_method.removeprefix(PREAPPROVAL_PREFIX))
                current = await payment_saga.fail(sessions, payment.id, "not_charged")
            if current.status != "pending":
                closed += 1
        except Exception:
            # Uno que falla no frena a los demás: se reintenta en la próxima vuelta
            logger.exception("No se pudo conciliar el pago %s con Mercado Pago", payment.id)
    return closed
