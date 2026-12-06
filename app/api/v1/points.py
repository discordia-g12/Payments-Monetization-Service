import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, Gateway, IdempotencyKey, MercadoPagoClient, Sessions
from app.core.errors import AppError
from app.db.session import get_db
from app.schemas.points import (
    CheckoutOut,
    MovementOut,
    PackageOut,
    PackagesOut,
    PurchaseIn,
    PurchaseOut,
    PurchaseResultOut,
    WalletOut,
)
from app.services import points
from app.services.catalog import POINT_PACKAGES

router = APIRouter(prefix="/api/v1/points", tags=["Points"])

ERRORS = {
    status.HTTP_401_UNAUTHORIZED: {"description": "Sin X-User-Id (el pedido no pasó por Kong)"},
}


@router.get("/packages", response_model=PackagesOut, summary="Paquetes de puntos a la venta")
async def list_packages(_: CurrentUser) -> PackagesOut:
    return PackagesOut(packages=[PackageOut(**vars(package)) for package in POINT_PACKAGES.values()])


@router.post(
    "/purchases",
    response_model=PurchaseResultOut | CheckoutOut,
    status_code=status.HTTP_201_CREATED,
    summary="Comprar un paquete de puntos",
    description=(
        "Exige `Idempotency-Key`: un reintento con la misma clave devuelve el mismo resultado sin cobrar de nuevo. "
        "Con Mercado Pago (ADR-012) responde 202 con `checkout_url`: se paga ahí y los puntos se acreditan cuando "
        "MP confirma (consultar GET /api/v1/payments/{payment_id}). Con la pasarela simulada (ADR-010) cobra "
        "`card_number` y responde 201: 4242 4242 4242 4242 se aprueba, 4000 0000 0000 0002 y "
        "4000 0000 0000 9995 se rechazan."
    ),
    responses={
        **ERRORS,
        status.HTTP_202_ACCEPTED: {"model": CheckoutOut, "description": "Mercado Pago: pagar en `checkout_url`"},
        status.HTTP_400_BAD_REQUEST: {"description": "Falta Idempotency-Key"},
        status.HTTP_402_PAYMENT_REQUIRED: {"description": "Pago rechazado: no se acreditó nada (`reason`)"},
        status.HTTP_409_CONFLICT: {"description": "Esa compra todavía se está procesando"},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"description": "Paquete inexistente, o clave reusada con otro"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "No se pudo confirmar (`payment_pending`) o se devolvió el pago (`purchase_refunded`)"
        },
    },
)
async def purchase(
    body: PurchaseIn,
    user_id: CurrentUser,
    idempotency_key: IdempotencyKey,
    sessions: Sessions,
    gateway: Gateway,
    mp: MercadoPagoClient,
    response: Response,
) -> PurchaseResultOut | CheckoutOut:
    if mp is not None:
        payment, url = await points.purchase_checkout(
            sessions, mp, user_id=user_id, idempotency_key=idempotency_key, package_id=body.package_id
        )
        response.status_code = status.HTTP_202_ACCEPTED
        return CheckoutOut(payment_id=payment.id, status=payment.status, checkout_url=url)
    if body.card_number is None:
        raise AppError(status.HTTP_422_UNPROCESSABLE_CONTENT, "card_number_required", "Falta el número de tarjeta.")
    outcome = await points.purchase_points(
        sessions,
        gateway,
        user_id=user_id,
        idempotency_key=idempotency_key,
        package_id=body.package_id,
        card_number=body.card_number,
    )
    return PurchaseResultOut(purchase=PurchaseOut.model_validate(outcome.purchase), balance=outcome.balance)


@router.get(
    "/wallet",
    response_model=WalletOut,
    summary="Saldo e historial de puntos",
    description="Saldo y movimientos (compras, boosts), del más nuevo al más viejo. Sin compras: saldo 0.",
    responses=ERRORS,
)
async def wallet(
    user_id: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before: Annotated[uuid.UUID | None, Query(description="next_cursor de la página anterior")] = None,
) -> WalletOut:
    view = await points.get_wallet(session, user_id, limit, before)
    return WalletOut(
        balance=view.balance,
        movements=[MovementOut.model_validate(movement) for movement in view.movements],
        next_cursor=view.next_cursor,
    )
