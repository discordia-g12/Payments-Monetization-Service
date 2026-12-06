"""Pagos: point_purchases pasa a ser payments, la saga de pago de todo lo que se cobra (ADR-010). Cobros de la
pasarela simulada en la base (ADR-004).

Revision ID: e1a7c3d95b42
Revises: c4d9e1f27a85
Create Date: 2026-12-06 00:00:00.000000+00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e1a7c3d95b42"
down_revision: str | Sequence[str] | None = "c4d9e1f27a85"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Restricciones que solo cambian de nombre con la tabla
RENAMED = (
    "pk_{}",
    "uq_{}_user_id_idempotency_key",
    "ck_{}_status_valid",
    "ck_{}_price_positive",
    "ck_{}_completed_details",
    "ck_{}_failed_has_reason",
    "ck_{}_refunded_has_payment",
)


def upgrade() -> None:
    # Se renombra (no se recrea): las compras que ya hay quedan como pagos de tipo points
    op.rename_table("point_purchases", "payments")
    for name in RENAMED:
        op.execute(f"ALTER TABLE payments RENAME CONSTRAINT {name.format('point_purchases')} TO {name.format('payments')}")
    op.execute("ALTER INDEX ix_point_purchases_pending_updated_at RENAME TO ix_payments_pending_updated_at")

    op.alter_column("payments", "package_id", new_column_name="product_id")
    op.add_column("payments", sa.Column("kind", sa.String(length=32), server_default="points", nullable=False))
    op.alter_column("payments", "kind", server_default=None)
    op.create_check_constraint(op.f("ck_payments_kind_valid"), "payments", "kind IN ('points')")

    op.drop_constraint(op.f("ck_point_purchases_points_positive"), "payments", type_="check")
    op.alter_column("payments", "points", nullable=True)
    op.create_check_constraint(op.f("ck_payments_points_details"), "payments", "kind <> 'points' OR points > 0")

    op.create_table(
        "simulated_charges",
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("reference", sa.String(length=128), nullable=True),
        sa.Column("decline_reason", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "status IN ('approved', 'declined', 'refunded')", name=op.f("ck_simulated_charges_status_valid")
        ),
        sa.PrimaryKeyConstraint("idempotency_key", name=op.f("pk_simulated_charges")),
        sa.UniqueConstraint("reference", name=op.f("uq_simulated_charges_reference")),
    )


def downgrade() -> None:
    op.drop_table("simulated_charges")

    # Solo hay pagos de tipo points mientras esta sea la última migración
    op.drop_constraint(op.f("ck_payments_points_details"), "payments", type_="check")
    op.alter_column("payments", "points", nullable=False)
    op.create_check_constraint(op.f("ck_payments_points_positive"), "payments", "points > 0")
    op.drop_constraint(op.f("ck_payments_kind_valid"), "payments", type_="check")
    op.drop_column("payments", "kind")
    op.alter_column("payments", "product_id", new_column_name="package_id")

    op.execute("ALTER INDEX ix_payments_pending_updated_at RENAME TO ix_point_purchases_pending_updated_at")
    for name in (*RENAMED, "ck_{}_points_positive"):
        op.execute(f"ALTER TABLE payments RENAME CONSTRAINT {name.format('payments')} TO {name.format('point_purchases')}")
    op.rename_table("payments", "point_purchases")
