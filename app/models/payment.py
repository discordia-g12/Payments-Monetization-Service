import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.wallet import USER_ID_LENGTH

# Lo que se cobra. points: un paquete de puntos. premium: el alta de Premium. premium_renewal: la renovación de
# una suscripción. Cada tipo tiene su efecto al completarse (payment_saga._effect).
PAYMENT_KINDS = ("points", "premium", "premium_renewal")

# pending: registrado, el cobro no se confirmó (en curso, o se cortó a mitad: lo concilia el worker).
# completed: cobrado y aplicado. failed: rechazado, o nunca se cobró. refunded: se cobró pero no se pudo aplicar,
# y se devolvió (la compensación de la saga, ADR-010).
PAYMENT_STATUSES = ("pending", "completed", "failed", "refunded")


class Payment(Base):
    """
    Un pago, de punta a punta: es el estado de la saga de pago (ADR-010) y también su idempotencia (uno por
    usuario e Idempotency-Key). Se crea en `pending` antes de cobrar, así un corte entre el cobro y su efecto deja
    rastro y el worker de conciliación lo termina o lo devuelve.
    """

    __tablename__ = "payments"
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_payments_user_id_idempotency_key"),
        CheckConstraint(f"kind IN {PAYMENT_KINDS}", name="kind_valid"),
        CheckConstraint(f"status IN {PAYMENT_STATUSES}", name="status_valid"),
        CheckConstraint("kind <> 'points' OR points > 0", name="points_details"),
        CheckConstraint("kind <> 'premium_renewal' OR subscription_id IS NOT NULL", name="renewal_details"),
        CheckConstraint("price_cents > 0", name="price_positive"),
        CheckConstraint(
            "status <> 'completed' OR (payment_reference IS NOT NULL AND completed_at IS NOT NULL)",
            name="completed_details",
        ),
        CheckConstraint("status <> 'failed' OR failure_reason IS NOT NULL", name="failed_has_reason"),
        CheckConstraint("status <> 'refunded' OR payment_reference IS NOT NULL", name="refunded_has_payment"),
        # Lo que busca el worker de conciliación: los pendientes, del más viejo al más nuevo
        Index("ix_payments_pending_updated_at", "updated_at", postgresql_where=text("status = 'pending'")),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[str] = mapped_column(String(USER_ID_LENGTH), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    # Id en el catálogo (points_500...). Copiados del catálogo al crearlo: si cambia, el pago conserva lo que se pagó
    product_id: Mapped[str] = mapped_column(String(32), nullable=False)
    points: Mapped[int | None] = mapped_column(Integer)
    price_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    # Token de la tarjeta en la pasarela (nunca la tarjeta). NULL en las compras de antes de los tokens
    payment_method: Mapped[str | None] = mapped_column(String(128))
    # La suscripción que dio de alta (premium) o que renueva (premium_renewal)
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("subscriptions.id", ondelete="RESTRICT")
    )
    # Comprobante del cobro en la pasarela (nunca datos de la tarjeta)
    payment_reference: Mapped[str | None] = mapped_column(String(128))
    # card_declined, insufficient_funds, not_charged...
    failure_reason: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
