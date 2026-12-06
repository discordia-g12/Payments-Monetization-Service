"""
Compra de puntos y billetera. El cobro lo hace la saga de pago (ADR-010); acá está solo lo propio de los puntos:
el paquete que se cobra y el efecto de acreditarlo.
"""

import uuid
from dataclasses import dataclass

from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.models import Payment, PointTransaction
from app.repositories import outbox, wallets
from app.services import payment_saga
from app.services.catalog import get_package
from app.services.payment_gateway import PaymentGateway


@dataclass(frozen=True)
class PurchaseOutcome:
    purchase: Payment
    balance: int


async def credit_points(session: AsyncSession, payment: Payment, reference: str) -> None:
    """Efecto de un pago `points` (paso 3 de la saga): acredita el paquete y anota el movimiento."""
    wallet = await wallets.lock_wallet(session, payment.user_id)
    movement = wallets.apply_movement(
        session,
        wallet,
        payment.points,
        "purchase",
        package_id=payment.product_id,
        price_cents=payment.price_cents,
        currency=payment.currency,
        payment_reference=reference,
    )
    await session.flush()
    outbox.add_event(
        session,
        "points.purchased",
        "wallet",
        payment.user_id,
        {
            "payment_id": str(payment.id),
            "user_id": payment.user_id,
            "package_id": payment.product_id,
            "points": payment.points,
            "amount_cents": payment.price_cents,
            "currency": payment.currency,
            "balance": wallet.balance,
            "transaction_id": str(movement.id),
        },
    )


async def purchase_points(
    sessions: payment_saga.SessionFactory,
    gateway: PaymentGateway,
    *,
    user_id: str,
    idempotency_key: str,
    package_id: str,
    card_number: str,
) -> PurchaseOutcome:
    """Compra un paquete (CA 1 y CA 2). Lanza AppError con lo que ve el cliente si no se acreditó."""
    package = get_package(package_id)
    if package is None:
        raise AppError(status.HTTP_422_UNPROCESSABLE_CONTENT, "unknown_package", f"No existe el paquete {package_id}.")

    payment = await payment_saga.pay(
        sessions,
        gateway,
        user_id=user_id,
        idempotency_key=idempotency_key,
        payment_method=await payment_saga.save_card(gateway, card_number),
        kind="points",
        product_id=package.id,
        price_cents=package.price_cents,
        currency=package.currency,
        points=package.points,
    )
    async with sessions() as session:
        return PurchaseOutcome(payment, await wallets.get_balance(session, user_id))


# ── Saldo e historial (CA 3) ──


@dataclass(frozen=True)
class WalletView:
    balance: int
    movements: list[PointTransaction]
    next_cursor: uuid.UUID | None


async def get_wallet(
    session: AsyncSession, user_id: str, limit: int = 20, before: uuid.UUID | None = None
) -> WalletView:
    balance = await wallets.get_balance(session, user_id)
    movements, next_cursor = await wallets.list_movements(session, user_id, limit, before)
    return WalletView(balance, movements, next_cursor)
