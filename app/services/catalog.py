"""
Catálogo de paquetes de puntos (ADR-005) y planes de Premium (ADR-011). Fijo en código, con los precios que ya
muestra la web (Ajustes → Factura). El cliente manda solo el id: los puntos y el precio salen siempre de acá.
"""

from dataclasses import dataclass
from datetime import timedelta


@dataclass(frozen=True)
class PointPackage:
    id: str
    points: int
    price_cents: int
    currency: str = "USD"


POINT_PACKAGES: dict[str, PointPackage] = {
    package.id: package
    for package in (
        PointPackage("points_500", 500, 499),
        PointPackage("points_1000", 1000, 949),
        PointPackage("points_2500", 2500, 2199),
        PointPackage("points_5000", 5000, 3999),
    )
}


def get_package(package_id: str) -> PointPackage | None:
    return POINT_PACKAGES.get(package_id)


# ── Plan Premium (ADR-011): los precios que muestra la web (Ajustes → Factura) ──


@dataclass(frozen=True)
class PremiumPlan:
    id: str
    # monthly o yearly (Subscription.plan)
    plan: str
    price_cents: int
    # shortcut: períodos fijos de 30 y 365 días, no meses de calendario. Alcanza mientras no se facture por mes.
    period: timedelta
    currency: str = "USD"


PREMIUM_PLANS: dict[str, PremiumPlan] = {
    plan.plan: plan
    for plan in (
        PremiumPlan("premium_monthly", "monthly", 999, timedelta(days=30)),
        PremiumPlan("premium_yearly", "yearly", 9999, timedelta(days=365)),
    )
}
