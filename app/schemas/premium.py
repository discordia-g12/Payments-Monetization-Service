import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class PremiumPlanOut(BaseModel):
    id: str
    plan: str
    price_cents: int
    currency: str
    period_days: int


class PremiumPlansOut(BaseModel):
    plans: list[PremiumPlanOut]


class SubscribeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan: Literal["monthly", "yearly"]
    # Solo con la pasarela simulada, y solo tarjetas de prueba (ADR-004). repr=False: nunca aparece en logs
    card_number: str | None = Field(
        default=None, min_length=12, max_length=23, pattern=r"^[0-9 ]+$", repr=False, examples=["4242 4242 4242 4242"]
    )
    # Solo con Mercado Pago: el mail de la cuenta de MP que paga (MP rechaza la suscripción si no coincide)
    payer_email: str | None = Field(default=None, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class SubscriptionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    plan: str
    status: str
    current_period_start: datetime
    # Premium vale hasta acá (también si está cancelada)
    current_period_end: datetime
    cancel_at_period_end: bool
    canceled_at: datetime | None


class MySubscriptionOut(BaseModel):
    premium: bool
    subscription: SubscriptionOut | None


class PremiumStatusOut(BaseModel):
    """Lo público de otro usuario: para mostrar la insignia."""

    user_id: str
    premium: bool
    premium_until: datetime | None
