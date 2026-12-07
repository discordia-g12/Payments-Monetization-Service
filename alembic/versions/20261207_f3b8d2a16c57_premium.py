"""Premium: pagos de alta y renovación, token de la tarjeta, y una sola suscripción viva contando las canceladas
(ADR-011).

Revision ID: f3b8d2a16c57
Revises: e1a7c3d95b42
Create Date: 2026-12-07 00:00:00.000000+00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f3b8d2a16c57"
down_revision: str | Sequence[str] | None = "e1a7c3d95b42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _live_index(statuses: str) -> None:
    op.create_index(
        "uq_subscriptions_live_user_id",
        "subscriptions",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text(f"status IN {statuses}"),
    )


def upgrade() -> None:
    op.add_column("payments", sa.Column("payment_method", sa.String(length=128), nullable=True))
    op.add_column("payments", sa.Column("subscription_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_payments_subscription_id_subscriptions"),
        "payments",
        "subscriptions",
        ["subscription_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.drop_constraint(op.f("ck_payments_kind_valid"), "payments", type_="check")
    op.create_check_constraint(
        op.f("ck_payments_kind_valid"), "payments", "kind IN ('points', 'premium', 'premium_renewal')"
    )
    op.create_check_constraint(
        op.f("ck_payments_renewal_details"), "payments", "kind <> 'premium_renewal' OR subscription_id IS NOT NULL"
    )

    # NOT NULL sin default: hasta acá ningún código escribía en subscriptions, así que está vacía
    op.add_column("subscriptions", sa.Column("payment_method", sa.String(length=128), nullable=False))
    op.drop_index("uq_subscriptions_live_user_id", table_name="subscriptions")
    _live_index("('active', 'past_due', 'canceled')")


def downgrade() -> None:
    # Falla si ya hay pagos o suscripciones de Premium: bajar esta migración es solo para desarrollo
    op.drop_index("uq_subscriptions_live_user_id", table_name="subscriptions")
    _live_index("('active', 'past_due')")
    op.drop_column("subscriptions", "payment_method")

    op.drop_constraint(op.f("ck_payments_renewal_details"), "payments", type_="check")
    op.drop_constraint(op.f("ck_payments_kind_valid"), "payments", type_="check")
    op.create_check_constraint(op.f("ck_payments_kind_valid"), "payments", "kind IN ('points')")
    op.drop_constraint(op.f("fk_payments_subscription_id_subscriptions"), "payments", type_="foreignkey")
    op.drop_column("payments", "subscription_id")
    op.drop_column("payments", "payment_method")
