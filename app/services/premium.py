"""
Plan Premium (ADR-011): alta, cancelación, renovación y vencimiento. Cobrar lo hace la saga de pago (ADR-010);
acá están los efectos de cada cobro (`activate`, `renew`) y los jobs que corren con la conciliación.

Premium vale mientras `current_period_end` no pasó, sea cual sea el estado: cancelar no lo corta, solo evita la
próxima renovación. Los demás servicios se enteran por `premium.activated` y `premium.renewed`, que llevan
`premium_until` (ADR-011).
"""

import logging
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.models import Payment, Subscription
from app.models.subscription import LIVE_STATUSES
from app.repositories import outbox
from app.services import payment_saga
from app.services.catalog import PREMIUM_PLANS, PremiumPlan
from app.services.payment_gateway import PaymentGateway

logger = logging.getLogger("payments.premium")

# Se renueva un rato antes de que venza: así los demás servicios no ven un hueco sin Premium entre el
# vencimiento y la renovación (el período nuevo empieza igual donde terminaba el anterior)
RENEW_BEFORE = timedelta(hours=1)


def _plan_for(product_id: str) -> PremiumPlan:
    return next(plan for plan in PREMIUM_PLANS.values() if plan.id == product_id)


def _premium_event(session: AsyncSession, event_type: str, subscription: Subscription) -> None:
    outbox.add_event(
        session,
        event_type,
        "subscription",
        str(subscription.id),
        {
            "subscription_id": str(subscription.id),
            "user_id": subscription.user_id,
            "plan": subscription.plan,
            # Hasta cuándo vale Premium. Los consumidores se quedan con el mayor que vieron
            "premium_until": subscription.current_period_end.isoformat(),
        },
    )


async def _live(session: AsyncSession, user_id: str, *, lock: bool = False) -> Subscription | None:
    """La suscripción viva del usuario (a lo sumo una), aunque su período ya haya pasado y falte vencerla."""
    query = select(Subscription).where(Subscription.user_id == user_id, Subscription.status.in_(LIVE_STATUSES))
    return await session.scalar(query.with_for_update() if lock else query)


# ── Efectos de la saga de pago (paso 3, con el pago bloqueado) ──


async def activate(session: AsyncSession, payment: Payment, reference: str) -> None:
    """Efecto de un pago `premium`: crea la suscripción activa."""
    plan = _plan_for(payment.product_id)
    now = datetime.now(UTC)
    # Una cancelada o rechazada cuyo período ya pasó, pero que el job todavía no venció, no frena el alta
    await session.execute(
        update(Subscription)
        .where(
            Subscription.user_id == payment.user_id,
            Subscription.status.in_(("canceled", "past_due")),
            Subscription.current_period_end <= now,
        )
        .values(status="expired")
    )
    subscription = Subscription(
        id=uuid.uuid4(),
        user_id=payment.user_id,
        plan=plan.plan,
        status="active",
        current_period_start=now,
        current_period_end=now + plan.period,
        payment_method=payment.payment_method,
        last_payment_reference=reference,
    )
    session.add(subscription)
    # Si ya tenía una viva (dos altas a la vez), el índice único lo frena acá y la saga devuelve el cobro
    await session.flush()
    payment.subscription_id = subscription.id
    _premium_event(session, "premium.activated", subscription)


async def renew(session: AsyncSession, payment: Payment, reference: str) -> None:
    """Efecto de un pago `premium_renewal`: corre el período. Si ya no está activa, lanza y la saga devuelve."""
    subscription = await session.scalar(
        select(Subscription).where(Subscription.id == payment.subscription_id).with_for_update()
    )
    if subscription is None or subscription.status != "active":
        raise RuntimeError(f"La suscripción {payment.subscription_id} ya no se renueva")
    plan = PREMIUM_PLANS[subscription.plan]
    subscription.current_period_start = subscription.current_period_end
    subscription.current_period_end = subscription.current_period_end + plan.period
    subscription.last_payment_reference = reference
    _premium_event(session, "premium.renewed", subscription)


# ── API del servicio ──


async def subscribe(
    sessions: payment_saga.SessionFactory,
    gateway: PaymentGateway,
    *,
    user_id: str,
    idempotency_key: str,
    plan: str,
    card_number: str,
) -> Subscription:
    """Alta de Premium: cobra el primer período. Lanza AppError con lo que ve el cliente si no se activó."""
    premium_plan = PREMIUM_PLANS[plan]
    async with sessions() as session:
        # Un reintento con la misma clave lo responde la saga (aunque ya tenga la suscripción que creó)
        retry = await session.scalar(
            select(Payment.id).where(Payment.user_id == user_id, Payment.idempotency_key == idempotency_key)
        )
        current = await _live(session, user_id)
        # Una activa bloquea aunque su período haya pasado: su renovación está en curso
        blocking = current is not None and (
            current.status == "active" or current.current_period_end > datetime.now(UTC)
        )
        if retry is None and blocking:
            raise AppError(
                status.HTTP_409_CONFLICT,
                "already_premium",
                "Ya tenés Premium. Podés suscribirte de nuevo cuando termine el período actual.",
                premium_until=current.current_period_end.isoformat(),
            )

    payment = await payment_saga.pay(
        sessions,
        gateway,
        user_id=user_id,
        idempotency_key=idempotency_key,
        payment_method=await payment_saga.save_card(gateway, card_number),
        kind="premium",
        product_id=premium_plan.id,
        price_cents=premium_plan.price_cents,
        currency=premium_plan.currency,
    )
    async with sessions() as session:
        return await session.get_one(Subscription, payment.subscription_id)


async def cancel(session: AsyncSession, user_id: str) -> Subscription:
    """
    Cancela la renovación (CA 1): Premium sigue hasta el fin del período ya pago. Cancelar dos veces responde lo
    mismo.
    """
    async with session.begin():
        subscription = await _live(session, user_id, lock=True)
        if subscription is None or subscription.current_period_end <= datetime.now(UTC):
            raise AppError(status.HTTP_404_NOT_FOUND, "not_premium", "No tenés una suscripción Premium activa.")
        if subscription.status != "canceled":
            subscription.status = "canceled"
            subscription.cancel_at_period_end = True
            subscription.canceled_at = datetime.now(UTC)
        return subscription


async def current_subscription(session: AsyncSession, user_id: str) -> Subscription | None:
    """La suscripción vigente del usuario, o None."""
    subscription = await _live(session, user_id)
    if subscription is None or subscription.current_period_end <= datetime.now(UTC):
        return None
    return subscription


# ── Jobs (corren con la conciliación, cada minuto) ──


async def renew_due_subscriptions(
    sessions: payment_saga.SessionFactory, gateway: PaymentGateway, *, now: datetime | None = None, limit: int = 50
) -> int:
    """
    Cobra el período siguiente de las activas que vencen dentro de RENEW_BEFORE. La clave de idempotencia es la
    suscripción y el fin del período: un período no se cobra dos veces, aunque el job se repita. Rechazada →
    past_due (vale hasta el fin del período y después vence). Devuelve cuántas renovó.
    """
    cutoff = (now or datetime.now(UTC)) + RENEW_BEFORE
    async with sessions() as session:
        due = list(
            (
                await session.execute(
                    select(Subscription)
                    .where(Subscription.status == "active", Subscription.current_period_end <= cutoff)
                    .order_by(Subscription.current_period_end)
                    .limit(limit)
                )
            ).scalars()
        )

    renewed = 0
    for subscription in due:
        plan = PREMIUM_PLANS[subscription.plan]
        try:
            await payment_saga.pay(
                sessions,
                gateway,
                user_id=subscription.user_id,
                idempotency_key=f"renewal:{subscription.id}:{subscription.current_period_end.isoformat()}",
                payment_method=subscription.payment_method,
                kind="premium_renewal",
                product_id=plan.id,
                price_cents=plan.price_cents,
                currency=plan.currency,
                subscription_id=subscription.id,
            )
            renewed += 1
        except AppError as error:
            if error.code in ("payment_declined", "purchase_refunded"):
                # shortcut: no se reintenta la renovación rechazada. Si hace falta, reintentar desde past_due.
                await _mark_past_due(sessions, subscription.id)
            else:
                # Pendiente o en curso: la conciliación lo termina y la próxima vuelta lo vuelve a mirar
                logger.info("La renovación de %s quedó en %s", subscription.id, error.code)
        except Exception:
            # Una que falla no frena a las demás: se reintenta en la próxima vuelta
            logger.exception("No se pudo renovar la suscripción %s", subscription.id)
    return renewed


async def _mark_past_due(sessions: payment_saga.SessionFactory, subscription_id: uuid.UUID) -> None:
    async with sessions() as session:
        await session.execute(
            update(Subscription)
            .where(Subscription.id == subscription_id, Subscription.status == "active")
            .values(status="past_due")
        )
        await session.commit()


async def expire_ended_subscriptions(sessions: payment_saga.SessionFactory, *, now: datetime | None = None) -> int:
    """Vence las canceladas y las rechazadas cuyo período terminó. Devuelve cuántas venció."""
    async with sessions() as session:
        result = await session.execute(
            update(Subscription)
            .where(
                Subscription.status.in_(("canceled", "past_due")),
                Subscription.current_period_end <= (now or datetime.now(UTC)),
            )
            .values(status="expired")
        )
        await session.commit()
        return result.rowcount
