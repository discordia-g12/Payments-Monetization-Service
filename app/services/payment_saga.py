"""
Saga de pago (ADR-010): todo lo que se cobra pasa por acá. Es una saga chica dentro de Payments.

    1. Registrar el pago en `pending` y confirmar.
    2. Cobrar en la pasarela, con el id del pago como clave de idempotencia.
    3. En UNA transacción: aplicar el efecto según el tipo de pago (acreditar puntos...), marcar el pago
       `completed` y dejar los eventos en el outbox.

El cobro (paso 2) es externo: no entra en la transacción de la base. Por eso:
    - Si el cobro salió pero el pago no quedó `completed`, se compensa: se devuelve el cobro y el pago queda
      `refunded`. Antes de devolver se relee el pago bloqueado: si el paso 3 sí se guardó (falló solo la
      confirmación del commit), no se devuelve nada.
    - Si se corta a mitad (cae el proceso, la pasarela no responde, la devolución falla), el pago queda `pending`
      y la conciliación (reconcile_pending_payments) le pregunta a la pasarela qué pasó con ese cobro y lo
      termina: lo aplica, lo da por fallido o lo marca devuelto.

Cada tipo de pago aporta solo su efecto (`_effect`); el cobro, la compensación y la conciliación son los mismos.
Si el efecto lanza (p. ej. la suscripción ya no se puede renovar), el cobro se devuelve.

Con Mercado Pago (ADR-012) el paso 2 lo hace el comprador en MP: open_checkout() deja el paso 1 y el cobro llega
después (webhook, consulta o conciliación, app/services/checkout.py) a apply_charge(), que es el paso 3 con la
misma compensación.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from fastapi import status
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import AppError
from app.models import Payment
from app.repositories import outbox
from app.services.payment_gateway import PaymentGateway, PaymentGatewayError

logger = logging.getLogger("payments.saga")

SessionFactory = async_sessionmaker[AsyncSession]
# Lo que hace un pago al completarse, dentro de la transacción del paso 3 (con el pago ya bloqueado)
Effect = Callable[[AsyncSession, Payment, str], Awaitable[None]]

# Un pago pendiente más viejo que esto se concilia: ningún cobro tarda tanto (la pasarela corta antes)
RECONCILE_AFTER = timedelta(minutes=5)
# Con Mercado Pago: lo que tiene el comprador para pagar. Después vence la preferencia y el pago queda `failed`
PENDING_TIMEOUT = timedelta(hours=1)


class Refunder(Protocol):
    """Lo único que necesita la compensación: la pasarela simulada o Mercado Pago."""

    async def refund(self, reference: str) -> None: ...


def _effect(kind: str) -> Effect:
    # Import tardío: el módulo de cada producto importa la saga para cobrar
    from app.services import points, premium

    effects: dict[str, Effect] = {
        "points": points.credit_points,
        "premium": premium.activate,
        "premium_renewal": premium.renew,
    }
    return effects[kind]


# ── Errores que ve el cliente ──


def _declined(payment: Payment) -> AppError:
    return AppError(
        status.HTTP_402_PAYMENT_REQUIRED,
        "payment_declined",
        "El pago fue rechazado: no se cobró nada.",
        reason=payment.failure_reason,
        purchase_id=str(payment.id),
    )


def _pending(payment_id: uuid.UUID) -> AppError:
    return AppError(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "payment_pending",
        "No pudimos confirmar el pago. Si se cobró, se acredita en unos minutos; si no, no se cobra nada.",
        purchase_id=str(payment_id),
    )


def _refunded(payment_id: uuid.UUID) -> AppError:
    return AppError(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "purchase_refunded",
        "No pudimos completar la compra, así que devolvimos el pago. Probá de nuevo en un rato.",
        purchase_id=str(payment_id),
    )


def _settled(payment: Payment) -> Payment:
    """
    La respuesta según el estado del pago: lo devuelve si quedó `completed` y si no lanza lo que ve el cliente.
    Toda respuesta pasa por acá, así un pago que no se completó nunca responde como exitoso.
    """
    if payment.status == "completed":
        return payment
    if payment.status == "failed":
        raise _declined(payment)
    if payment.status == "refunded":
        raise _refunded(payment.id)
    raise AppError(
        status.HTTP_409_CONFLICT,
        "purchase_in_progress",
        "Esta compra todavía se está procesando.",
        purchase_id=str(payment.id),
    )


# ── Pasos de la saga ──


async def _lock(session: AsyncSession, payment_id: uuid.UUID) -> Payment:
    result = await session.execute(
        select(Payment).where(Payment.id == payment_id).with_for_update().execution_options(populate_existing=True)
    )
    return result.scalar_one()


def _event_data(payment: Payment) -> dict[str, Any]:
    return {
        "payment_id": str(payment.id),
        "kind": payment.kind,
        "product_id": payment.product_id,
        "user_id": payment.user_id,
        "amount_cents": payment.price_cents,
        "currency": payment.currency,
    }


async def _start(
    sessions: SessionFactory, user_id: str, idempotency_key: str, details: dict[str, Any]
) -> tuple[Payment, bool]:
    """Paso 1. Devuelve el pago y si es nuevo (False: ya había uno con esa Idempotency-Key)."""
    async with sessions() as session:
        payment = Payment(user_id=user_id, idempotency_key=idempotency_key, status="pending", **details)
        session.add(payment)
        try:
            await session.commit()
            return payment, True
        except IntegrityError:
            # La misma clave ya se usó (un reintento, o dos pedidos iguales a la vez)
            await session.rollback()
        existing = await session.scalar(
            select(Payment).where(Payment.user_id == user_id, Payment.idempotency_key == idempotency_key)
        )
        if existing is None:
            # La IntegrityError no era por la clave repetida: es un error de verdad
            raise RuntimeError("No se pudo registrar el pago")
        return existing, False


async def _complete(sessions: SessionFactory, payment_id: uuid.UUID, reference: str) -> Payment:
    """Paso 3: aplica el efecto. Si el pago ya no está pendiente (lo cerró la conciliación), no hace nada."""
    async with sessions() as session:
        payment = await _lock(session, payment_id)
        if payment.status != "pending":
            return payment

        # Orden de bloqueo: el pago (fila propia de esta operación) y después lo que toque el efecto
        await _effect(payment.kind)(session, payment, reference)
        payment.status = "completed"
        payment.payment_reference = reference
        payment.completed_at = datetime.now(UTC)
        outbox.add_event(
            session,
            "payment.completed",
            "payment",
            str(payment.id),
            {**_event_data(payment), "payment_reference": reference},
        )
        await session.commit()
        return payment


async def _fail(sessions: SessionFactory, payment_id: uuid.UUID, reason: str) -> Payment:
    """El cobro se rechazó (o nunca se hizo): el pago queda `failed`, sin efecto."""
    async with sessions() as session:
        payment = await _lock(session, payment_id)
        if payment.status == "pending":
            payment.status = "failed"
            payment.failure_reason = reason
            outbox.add_event(
                session, "payment.failed", "payment", str(payment.id), {**_event_data(payment), "reason": reason}
            )
            await session.commit()
        return payment


def _mark_refunded(session: AsyncSession, payment: Payment, reference: str) -> None:
    payment.status = "refunded"
    payment.payment_reference = reference
    outbox.add_event(
        session,
        "payment.refunded",
        "payment",
        str(payment.id),
        {**_event_data(payment), "payment_reference": reference},
    )


async def _compensate(sessions: SessionFactory, gateway: Refunder, payment_id: uuid.UUID, reference: str) -> Payment:
    """
    Compensación: el cobro `reference` salió pero el pago no quedó `completed`. Con el pago bloqueado:
    - `completed`: el paso 3 sí se guardó (falló solo la confirmación del commit). No se devuelve nada.
    - `pending`, o `failed` (la conciliación lo cerró sin ver el cobro): se devuelve el cobro y queda `refunded`.
    Si no se puede leer el pago o la devolución falla, lanza payment_pending: la conciliación lo termina.
    """
    try:
        async with sessions() as session:
            payment = await _lock(session, payment_id)
            if payment.status in ("pending", "failed"):
                # Se devuelve con el pago bloqueado: la conciliación no lo puede aplicar en el medio
                await gateway.refund(reference)
                _mark_refunded(session, payment, reference)
                await session.commit()
            return payment
    except PaymentGatewayError:
        # shortcut: un pago `failed` cuyo cobro no se pudo devolver no lo vuelve a mirar la conciliación (solo toma
        # pendientes); queda en el log para revisarlo a mano. Pasa solo si un cobro tardó más que RECONCILE_AFTER.
        logger.exception("No se pudo devolver el cobro %s del pago %s: queda para conciliar", reference, payment_id)
    except Exception:
        # No se sabe si el pago está aplicado: no se devuelve. Si quedó pendiente, la conciliación lo aplica
        # (el cobro sigue aprobado); si la devolución ya salió, la ve en la pasarela y lo marca devuelto.
        logger.exception("No se pudo compensar el pago %s (cobro %s): queda para conciliar", payment_id, reference)
    raise _pending(payment_id)


async def _apply_or_compensate(
    sessions: SessionFactory, gateway: Refunder, payment_id: uuid.UUID, reference: str
) -> Payment:
    """El cobro `reference` salió: aplica el pago y, si no queda `completed`, lo compensa."""
    try:
        payment = await _complete(sessions, payment_id, reference)
        if payment.status == "completed":
            return payment
    except Exception:
        logger.exception("No se pudo aplicar el pago %s: se compensa", payment_id)
    return await _compensate(sessions, gateway, payment_id, reference)


# ── API de la saga ──


def gateway_unavailable() -> AppError:
    return AppError(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "payment_gateway_unavailable",
        "No pudimos procesar el pago. No se cobró nada; probá de nuevo en un rato.",
    )


async def save_card(gateway: PaymentGateway, card_number: str) -> str:
    """El token de la tarjeta (`payment_method`), para pay(). La tarjeta no se guarda."""
    try:
        return await gateway.tokenize(card_number)
    except PaymentGatewayError:
        raise gateway_unavailable() from None


async def pay(
    sessions: SessionFactory,
    gateway: PaymentGateway,
    *,
    user_id: str,
    idempotency_key: str,
    payment_method: str,
    kind: str,
    product_id: str,
    price_cents: int,
    currency: str,
    **details: Any,
) -> Payment:
    """
    Cobra `payment_method` (de save_card) y aplica el efecto del tipo `kind`. Devuelve el pago `completed`; si no
    se completó, lanza AppError con lo que ve el cliente. `details` son las columnas propias del tipo (points,
    subscription_id...).
    """
    payment, created = await _start(
        sessions,
        user_id,
        idempotency_key,
        {
            "kind": kind,
            "product_id": product_id,
            "price_cents": price_cents,
            "currency": currency,
            "payment_method": payment_method,
            **details,
        },
    )
    if not created:
        # Reintento con la misma Idempotency-Key: la misma respuesta que la primera vez, sin cobrar de nuevo
        _check_retry(payment, kind, product_id)
        return _settled(payment)

    try:
        charge = await gateway.charge(
            amount_cents=price_cents, currency=currency, payment_method=payment_method, idempotency_key=str(payment.id)
        )
    except PaymentGatewayError:
        # No se sabe si cobró: queda pendiente y la conciliación lo resuelve
        logger.warning("La pasarela no respondió al cobrar el pago %s", payment.id)
        raise _pending(payment.id) from None

    if not charge.approved:
        return _settled(await _fail(sessions, payment.id, charge.decline_reason or "card_declined"))

    return _settled(await _apply_or_compensate(sessions, gateway, payment.id, charge.reference))


def _check_retry(payment: Payment, kind: str, product_id: str) -> None:
    if (payment.kind, payment.product_id) != (kind, product_id):
        raise AppError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "idempotency_key_reused",
            "Esa Idempotency-Key ya se usó para otra compra.",
        )


# ── Con Mercado Pago (ADR-012): el cobro llega después ──


def is_mercadopago(payment_method: str | None) -> bool:
    return bool(payment_method) and payment_method.startswith("mp_")


async def open_checkout(
    sessions: SessionFactory, *, user_id: str, idempotency_key: str, kind: str, product_id: str, **details: Any
) -> Payment:
    """Paso 1: el pago `pending` (o el que ya tenía esa Idempotency-Key). El cobro lo hace el comprador en MP."""
    payment, created = await _start(
        sessions, user_id, idempotency_key, {"kind": kind, "product_id": product_id, **details}
    )
    if not created:
        _check_retry(payment, kind, product_id)
    return payment


async def apply_charge(sessions: SessionFactory, gateway: Refunder, payment_id: uuid.UUID, reference: str) -> Payment:
    """Paso 3 de un cobro que MP ya aprobó: lo aplica y, si no puede, lo devuelve. Repetido no hace nada."""
    return await _apply_or_compensate(sessions, gateway, payment_id, reference)


async def fail(sessions: SessionFactory, payment_id: uuid.UUID, reason: str) -> Payment:
    """MP lo rechazó (o nunca se pagó): `failed` si seguía pendiente."""
    return await _fail(sessions, payment_id, reason[:64])


async def mark_refunded(sessions: SessionFactory, payment_id: uuid.UUID, reference: str) -> None:
    """MP lo devolvió (o hubo un contracargo) antes de que se aplicara."""
    async with sessions() as session:
        payment = await _lock(session, payment_id)
        if payment.status == "pending":
            _mark_refunded(session, payment, reference)
            await session.commit()


async def record_charge(
    sessions: SessionFactory, gateway: Refunder, *, user_id: str, idempotency_key: str, reference: str, **details: Any
) -> Payment:
    """Un cobro que MP hizo solo (la renovación de Premium): registra el pago y lo aplica. Repetido no hace nada."""
    payment, _ = await _start(sessions, user_id, idempotency_key, details)
    if payment.status != "pending":
        return payment
    return await apply_charge(sessions, gateway, payment.id, reference)


async def reconcile_pending_payments(
    sessions: SessionFactory,
    gateway: PaymentGateway,
    *,
    older_than: timedelta = RECONCILE_AFTER,
    now: datetime | None = None,
    limit: int = 50,
) -> int:
    """
    Termina los pagos que quedaron pendientes: le pregunta a la pasarela por el cobro de cada uno (con su id).
    Aprobado → lo aplica (o lo devuelve si no se puede). Rechazado o inexistente → fallido. Devuelto → devuelto.
    Devuelve cuántos cerró.
    """
    cutoff = (now or datetime.now(UTC)) - older_than
    async with sessions() as session:
        stale = list(
            (
                await session.execute(
                    select(Payment.id)
                    .where(
                        Payment.status == "pending",
                        Payment.updated_at < cutoff,
                        # Los de Mercado Pago los concilia checkout.reconcile: esta pasarela no los conoce
                        or_(Payment.payment_method.is_(None), ~Payment.payment_method.startswith("mp_")),
                    )
                    .order_by(Payment.updated_at)
                    .limit(limit)
                )
            ).scalars()
        )

    closed = 0
    for payment_id in stale:
        try:
            charge = await gateway.find_charge(str(payment_id))
            if charge is None:
                await _fail(sessions, payment_id, "not_charged")
            elif charge.status == "approved":
                # Si ya no se puede aplicar (p. ej. una renovación de una suscripción cancelada), se devuelve
                await _apply_or_compensate(sessions, gateway, payment_id, charge.reference)
            elif charge.status == "refunded":
                async with sessions() as session:
                    payment = await _lock(session, payment_id)
                    if payment.status == "pending":
                        _mark_refunded(session, payment, charge.reference)
                        await session.commit()
            else:
                await _fail(sessions, payment_id, charge.decline_reason or "card_declined")
            closed += 1
        except Exception:
            # Uno que falla no frena a los demás: se reintenta en la próxima vuelta
            logger.exception("No se pudo conciliar el pago %s", payment_id)
    return closed
