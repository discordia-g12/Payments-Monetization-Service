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
    # Solo tarjetas de prueba (ADR-004). repr=False: nunca aparece en logs ni en errores
    card_number: str = Field(
        min_length=12, max_length=23, pattern=r"^[0-9 ]+$", repr=False, examples=["4242 4242 4242 4242"]
    )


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
