"""Estado de un pago y webhook de Mercado Pago (ADR-012)."""

import logging
import uuid

from fastapi import APIRouter, Request, status

from app.api.deps import CurrentUser, MercadoPagoClient, Sessions
from app.core.config import get_settings
from app.core.errors import AppError
from app.models import Payment
from app.schemas.points import PaymentOut
from app.services import checkout
from app.services.mercadopago import verify_signature
from app.services.payment_saga import is_mercadopago

logger = logging.getLogger("payments.webhooks")

router = APIRouter(prefix="/api/v1/payments", tags=["Payments"])


@router.get(
    "/{payment_id}",
    response_model=PaymentOut,
    summary="Estado de un pago",
    description=(
        "Para la web al volver de Mercado Pago: se consulta hasta que deje de estar `pending`. Si sigue pendiente, "
        "antes de responder le pregunta a MP (así se confirma aunque el webhook no haya llegado)."
    ),
    responses={
        status.HTTP_401_UNAUTHORIZED: {"description": "Sin X-User-Id (el pedido no pasó por Kong)"},
        status.HTTP_404_NOT_FOUND: {"description": "No existe, o es de otro usuario (`payment_not_found`)"},
    },
)
async def get_payment(payment_id: uuid.UUID, user_id: CurrentUser, sessions: Sessions, mp: MercadoPagoClient):
    async with sessions() as session:
        payment = await session.get(Payment, payment_id)
    if payment is None or payment.user_id != user_id:
        raise AppError(status.HTTP_404_NOT_FOUND, "payment_not_found", "No existe ese pago.")
    if payment.status == "pending" and mp is not None and is_mercadopago(payment.payment_method):
        try:
            await checkout.sync(sessions, mp, payment)
        except Exception:
            # Se responde lo que hay: el webhook o la conciliación lo terminan
            logger.warning("No se pudo sincronizar el pago %s con Mercado Pago", payment_id, exc_info=True)
        async with sessions() as session:
            payment = await session.get_one(Payment, payment_id)
    return PaymentOut.model_validate(payment)


@router.post(
    "/webhooks/mercadopago",
    summary="Webhook de Mercado Pago",
    description=(
        "Público (Kong no pide token): lo protege la firma `x-signature`, y el recurso se vuelve a pedir a MP. "
        "Responde 200 aunque no se pueda aplicar (la conciliación lo termina), así MP no reintenta en loop."
    ),
    responses={status.HTTP_401_UNAUTHORIZED: {"description": "Firma inválida (`invalid_signature`)"}},
)
async def mercadopago_webhook(request: Request, sessions: Sessions, mp: MercadoPagoClient) -> dict[str, bool]:
    try:
        body = await request.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    # MP firma el data.id de la URL; el del cuerpo es el respaldo
    data_id = request.query_params.get("data.id") or str(data.get("id") or "")
    topic = request.query_params.get("type") or body.get("type")

    if not verify_signature(
        get_settings().mp_webhook_secret,
        request.headers.get("x-signature"),
        request.headers.get("x-request-id"),
        data_id,
    ):
        logger.warning("Webhook de Mercado Pago con firma inválida (type=%s)", topic)
        raise AppError(status.HTTP_401_UNAUTHORIZED, "invalid_signature", "Firma inválida.")
    if mp is None:
        raise AppError(status.HTTP_503_SERVICE_UNAVAILABLE, "mercadopago_disabled", "Mercado Pago no está habilitado.")
    if data_id:
        try:
            await checkout.handle_notification(sessions, mp, topic, data_id)
        except Exception:
            logger.exception("No se pudo aplicar el webhook %s %s: queda para la conciliación", topic, data_id)
    return {"received": True}
