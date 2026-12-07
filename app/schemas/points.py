import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class PackageOut(BaseModel):
    id: str
    points: int
    price_cents: int
    currency: str


class PackagesOut(BaseModel):
    packages: list[PackageOut]


class PurchaseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package_id: str = Field(max_length=32, examples=["points_500"])
    # Solo con la pasarela simulada, y solo tarjetas de prueba (ADR-004). Con Mercado Pago no se manda: la tarjeta
    # se carga en MP. repr=False: nunca aparece en logs ni en errores
    card_number: str | None = Field(
        default=None, min_length=12, max_length=23, pattern=r"^[0-9 ]+$", repr=False, examples=["4242 4242 4242 4242"]
    )


class CheckoutOut(BaseModel):
    """Un pago con Mercado Pago (ADR-012): se paga en `checkout_url` y se consulta en GET /api/v1/payments/{id}."""

    payment_id: uuid.UUID
    status: str
    # None si ese pago ya se cerró (un reintento con la misma Idempotency-Key)
    checkout_url: str | None


class PaymentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: str
    status: str
    product_id: str
    # card_declined, cc_rejected_..., not_charged... (solo si quedó `failed`)
    failure_reason: str | None
    created_at: datetime
    completed_at: datetime | None


class PurchaseOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    status: str
    # En la tabla de pagos es product_id; la API sigue diciendo package_id
    package_id: str = Field(validation_alias="product_id")
    points: int
    price_cents: int
    currency: str
    payment_reference: str | None
    created_at: datetime
    completed_at: datetime | None


class PurchaseResultOut(BaseModel):
    purchase: PurchaseOut
    # Saldo después de la compra
    balance: int


class MovementOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: str
    amount: int
    balance_after: int
    package_id: str | None
    price_cents: int | None
    currency: str | None
    server_boost_id: uuid.UUID | None
    created_at: datetime


class WalletOut(BaseModel):
    balance: int
    movements: list[MovementOut]
    # Para la página siguiente: ?before=<next_cursor>. None si no hay más
    next_cursor: uuid.UUID | None
