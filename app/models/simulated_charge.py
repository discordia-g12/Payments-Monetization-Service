from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class SimulatedCharge(Base):
    """
    Los cobros de la pasarela simulada (ADR-004): hacen de "la base de la pasarela". Los escribe y lee solo
    SimulatedPaymentGateway, en sus propias transacciones, nunca en las de la saga. Están en la base y no en
    memoria para que la conciliación los encuentre después de un reinicio o un deploy.
    """

    __tablename__ = "simulated_charges"
    __table_args__ = (CheckConstraint("status IN ('approved', 'declined', 'refunded')", name="status_valid"),)

    # La clave de idempotencia del cobro (el id del pago)
    idempotency_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    reference: Mapped[str | None] = mapped_column(String(128), unique=True)
    decline_reason: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
