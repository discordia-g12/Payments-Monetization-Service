"""
Pasarela de pago (ADR-004). El servicio cobra a través de `PaymentGateway`; hoy la única implementación es
la simulada. Una real (Mercado Pago, Stripe) es otra clase con los mismos métodos.

Nunca se guarda ni se loguea el número de tarjeta: entra a tokenize() y se descarta. Lo que se guarda y se
cobra es el token (`payment_method`), que es lo que permite renovar Premium sin volver a pedir la tarjeta.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import SimulatedCharge

ChargeStatus = Literal["approved", "declined", "refunded"]


@dataclass(frozen=True)
class ChargeResult:
    status: ChargeStatus
    # Comprobante del cobro en la pasarela; None si se rechazó
    reference: str | None = None
    # card_declined, insufficient_funds... (solo si se rechazó)
    decline_reason: str | None = None

    @property
    def approved(self) -> bool:
        return self.status == "approved"


class PaymentGatewayError(Exception):
    """La pasarela no respondió o falló: NO se sabe si cobró (lo resuelve la conciliación)."""


class PaymentGateway(Protocol):
    async def tokenize(self, card_number: str) -> str:
        """Guarda la tarjeta en la pasarela y devuelve su token. Lanza PaymentGatewayError si no pudo."""
        ...

    async def charge(
        self, *, amount_cents: int, currency: str, payment_method: str, idempotency_key: str
    ) -> ChargeResult:
        """
        Cobra. `idempotency_key` es el id del pago: la pasarela no cobra dos veces con la misma clave
        (devuelve el resultado del primer intento).
        """
        ...

    async def refund(self, reference: str) -> None:
        """Devuelve un cobro aprobado (la compensación de la saga). Lanza PaymentGatewayError si no pudo."""
        ...

    async def find_charge(self, idempotency_key: str) -> ChargeResult | None:
        """El cobro hecho con esa clave, o None si nunca se cobró (para conciliar pagos a medias)."""
        ...


# Tarjetas de prueba, como las del modo test de Stripe
APPROVED_CARD = "4242424242424242"
DECLINED_CARDS = {
    "4000000000000002": "card_declined",
    "4000000000009995": "insufficient_funds",
}


def _result(row: SimulatedCharge) -> ChargeResult:
    return ChargeResult(row.status, reference=row.reference, decline_reason=row.decline_reason)  # type: ignore[arg-type]


class SimulatedPaymentGateway:
    """
    Pasarela simulada: aprueba solo la tarjeta 4242 4242 4242 4242 y rechaza todo lo demás (nunca aprueba por
    defecto). El token lleva el resultado de la tarjeta de prueba (`pm_sim_<resultado>_<azar>`), nunca sus
    dígitos: no hace falta guardarlo y sirve después de un reinicio.

    Guarda sus cobros en `simulated_charges`, en transacciones propias (como si fuera la base de la pasarela):
    sobreviven a un reinicio, así la conciliación los encuentra. Si la base falla, lanza PaymentGatewayError,
    igual que una pasarela que no responde.

    `sessions` se llama en cada operación: el servicio arranca aunque todavía no haya DATABASE_URL.
    """

    def __init__(self, sessions: Callable[[], async_sessionmaker[AsyncSession]]) -> None:
        self._sessions = sessions

    async def tokenize(self, card_number: str) -> str:
        digits = "".join(ch for ch in card_number if ch.isdigit())
        outcome = "approved" if digits == APPROVED_CARD else DECLINED_CARDS.get(digits, "card_declined")
        return f"pm_sim_{outcome}_{uuid.uuid4().hex}"

    async def charge(
        self, *, amount_cents: int, currency: str, payment_method: str, idempotency_key: str
    ) -> ChargeResult:
        if amount_cents <= 0:
            raise ValueError("amount_cents tiene que ser positivo")
        outcome = payment_method.removeprefix("pm_sim_").rpartition("_")[0]
        if outcome == "approved":
            result = ChargeResult("approved", reference=f"sim_{uuid.uuid4().hex}")
        else:
            # Un token que no es de esta pasarela se rechaza
            reason = outcome if outcome in DECLINED_CARDS.values() else "card_declined"
            result = ChargeResult("declined", decline_reason=reason)
        try:
            async with self._sessions()() as session:
                # Con la misma clave gana el primer intento: se devuelve lo que quedó guardado
                await session.execute(
                    insert(SimulatedCharge)
                    .values(
                        idempotency_key=idempotency_key,
                        status=result.status,
                        reference=result.reference,
                        decline_reason=result.decline_reason,
                    )
                    .on_conflict_do_nothing(index_elements=["idempotency_key"])
                )
                await session.commit()
                return _result(await session.get_one(SimulatedCharge, idempotency_key))
        except SQLAlchemyError as exc:
            raise PaymentGatewayError("La pasarela simulada no pudo registrar el cobro") from exc

    async def refund(self, reference: str) -> None:
        try:
            async with self._sessions()() as session:
                row = await session.scalar(
                    select(SimulatedCharge).where(SimulatedCharge.reference == reference).with_for_update()
                )
                if row is None:
                    raise PaymentGatewayError(f"No existe el cobro {reference}")
                if row.status == "approved":
                    row.status = "refunded"
                    await session.commit()
        except SQLAlchemyError as exc:
            raise PaymentGatewayError(f"La pasarela simulada no pudo devolver {reference}") from exc

    async def find_charge(self, idempotency_key: str) -> ChargeResult | None:
        try:
            async with self._sessions()() as session:
                row = await session.get(SimulatedCharge, idempotency_key)
                return _result(row) if row else None
        except SQLAlchemyError as exc:
            raise PaymentGatewayError("La pasarela simulada no responde") from exc
