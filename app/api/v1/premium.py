from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, Gateway, IdempotencyKey, MercadoPagoClient, Sessions
from app.core.errors import AppError
from app.db.session import get_db
from app.schemas.points import CheckoutOut
from app.schemas.premium import (
    MySubscriptionOut,
    PremiumPlanOut,
    PremiumPlansOut,
    PremiumStatusOut,
    SubscribeIn,
    SubscriptionOut,
)
from app.services import premium
from app.services.catalog import PREMIUM_PLANS

# Bajo /api/v1/payments: Kong ya enruta ese prefijo a Payments (con el límite de escritura en POST y DELETE)
router = APIRouter(prefix="/api/v1/payments/premium", tags=["Premium"])

Session = Annotated[AsyncSession, Depends(get_db)]
ERRORS = {
    status.HTTP_401_UNAUTHORIZED: {"description": "Sin X-User-Id (el pedido no pasó por Kong)"},
}


@router.get("/plans", response_model=PremiumPlansOut, summary="Planes de Premium")
async def list_plans(_: CurrentUser) -> PremiumPlansOut:
    return PremiumPlansOut(
        plans=[
            PremiumPlanOut(
                id=plan.id,
                plan=plan.plan,
                price_cents=plan.price_cents,
                currency=plan.currency,
                period_days=plan.period.days,
            )
            for plan in PREMIUM_PLANS.values()
        ]
    )


@router.post(
    "/subscription",
    response_model=SubscriptionOut | CheckoutOut,
    status_code=status.HTTP_201_CREATED,
    summary="Suscribirse a Premium",
    description=(
        "Se renueva solo al final de cada período hasta que se cancele. Exige `Idempotency-Key`. Con Mercado Pago "
        "(ADR-012) pide `payer_email` y responde 202 con `checkout_url`, donde se autoriza la suscripción de MP; "
        "Premium se activa cuando MP la confirma. Con la pasarela simulada cobra `card_number` (las mismas "
        "tarjetas de prueba que la compra de puntos) y responde 201 con la suscripción activa."
    ),
    responses={
        **ERRORS,
        status.HTTP_202_ACCEPTED: {"model": CheckoutOut, "description": "Mercado Pago: autorizar en `checkout_url`"},
        status.HTTP_400_BAD_REQUEST: {"description": "Falta Idempotency-Key"},
        status.HTTP_402_PAYMENT_REQUIRED: {"description": "Pago rechazado: no se activó (`reason`)"},
        status.HTTP_409_CONFLICT: {"description": "Ya tiene Premium (`already_premium`), o el alta sigue en curso"},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"description": "Plan inexistente, o clave reusada con otro pago"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "No se pudo confirmar (`payment_pending`) o se devolvió el pago (`purchase_refunded`)"
        },
    },
)
async def subscribe(
    body: SubscribeIn,
    user_id: CurrentUser,
    idempotency_key: IdempotencyKey,
    sessions: Sessions,
    gateway: Gateway,
    mp: MercadoPagoClient,
    response: Response,
) -> SubscriptionOut | CheckoutOut:
    if mp is not None:
        if body.payer_email is None:
            raise AppError(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "payer_email_required",
                "Falta el mail de tu cuenta de Mercado Pago.",
            )
        payment, url = await premium.subscribe_checkout(
            sessions, mp, user_id=user_id, idempotency_key=idempotency_key, plan=body.plan, payer_email=body.payer_email
        )
        response.status_code = status.HTTP_202_ACCEPTED
        return CheckoutOut(payment_id=payment.id, status=payment.status, checkout_url=url)
    if body.card_number is None:
        raise AppError(status.HTTP_422_UNPROCESSABLE_CONTENT, "card_number_required", "Falta el número de tarjeta.")
    subscription = await premium.subscribe(
        sessions,
        gateway,
        user_id=user_id,
        idempotency_key=idempotency_key,
        plan=body.plan,
        card_number=body.card_number,
    )
    return SubscriptionOut.model_validate(subscription)


@router.get("/subscription", response_model=MySubscriptionOut, summary="Mi suscripción Premium", responses=ERRORS)
async def my_subscription(user_id: CurrentUser, session: Session) -> MySubscriptionOut:
    subscription = await premium.current_subscription(session, user_id)
    return MySubscriptionOut(
        premium=subscription is not None,
        subscription=SubscriptionOut.model_validate(subscription) if subscription else None,
    )


@router.delete(
    "/subscription",
    response_model=SubscriptionOut,
    summary="Cancelar Premium",
    description="No se renueva más; Premium sigue hasta `current_period_end`, que ya está pago. Sin reembolso.",
    responses={
        **ERRORS,
        status.HTTP_404_NOT_FOUND: {"description": "No tiene Premium (`not_premium`)"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "Mercado Pago no canceló la suscripción: no se canceló"},
    },
)
async def cancel(user_id: CurrentUser, session: Session, mp: MercadoPagoClient) -> SubscriptionOut:
    return SubscriptionOut.model_validate(await premium.cancel(session, user_id, mp))


@router.get(
    "/users/{user_id}",
    response_model=PremiumStatusOut,
    summary="Si un usuario tiene Premium",
    description="Para mostrar la insignia en un perfil. Solo dice si tiene Premium y hasta cuándo.",
    responses=ERRORS,
)
async def user_status(user_id: str, _: CurrentUser, session: Session) -> PremiumStatusOut:
    subscription = await premium.current_subscription(session, user_id)
    return PremiumStatusOut(
        user_id=user_id,
        premium=subscription is not None,
        premium_until=subscription.current_period_end if subscription else None,
    )
