from functools import lru_cache
from typing import Annotated

from fastapi import Depends, Header, status
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.clients.server_roles import HttpServerRolesClient, ServerRolesClient, UnconfiguredServerRolesClient
from app.core.config import get_settings
from app.core.errors import AppError
from app.db.session import get_session_factory, get_sessionmaker
from app.services.mercadopago import MercadoPago
from app.services.payment_gateway import PaymentGateway, SimulatedPaymentGateway

IDEMPOTENCY_KEY_MAX_LENGTH = 255


async def get_current_user_id(x_user_id: Annotated[str | None, Header()] = None) -> str:
    """El usuario lo pone Kong (X-User-Id) después de validar el token. Sin él, el pedido no pasó por Kong."""
    if not x_user_id or not x_user_id.strip():
        raise AppError(status.HTTP_401_UNAUTHORIZED, "unauthenticated", "Falta la identidad del usuario.")
    return x_user_id.strip()


async def get_idempotency_key(idempotency_key: Annotated[str | None, Header()] = None) -> str:
    """Obligatorio en lo que cobra o gasta puntos (ADR-003): lo genera el cliente para cada intento."""
    key = (idempotency_key or "").strip()
    if not key:
        raise AppError(
            status.HTTP_400_BAD_REQUEST,
            "idempotency_key_required",
            "Falta el header Idempotency-Key: generá uno por intento (por ejemplo, un UUID).",
        )
    if len(key) > IDEMPOTENCY_KEY_MAX_LENGTH:
        raise AppError(
            status.HTTP_400_BAD_REQUEST,
            "idempotency_key_invalid",
            f"Idempotency-Key puede tener hasta {IDEMPOTENCY_KEY_MAX_LENGTH} caracteres.",
        )
    return key


# Una sola pasarela por proceso (guarda sus cobros en la base, ADR-004)
_gateway = SimulatedPaymentGateway(get_sessionmaker)


def get_payment_gateway() -> PaymentGateway:
    return _gateway


@lru_cache
def _mercadopago_for(
    access_token: str, ars_per_usd: float, public_api_url: str | None, web_app_url: str
) -> MercadoPago:
    notification_url = f"{public_api_url.rstrip('/')}/api/v1/payments/webhooks/mercadopago" if public_api_url else None
    return MercadoPago(
        access_token, ars_per_usd=ars_per_usd, notification_url=notification_url, web_app_url=web_app_url
    )


def get_mercadopago() -> MercadoPago | None:
    """
    Mercado Pago si PAYMENT_GATEWAY=mercadopago (ADR-012); None con la pasarela simulada. Sin MP_ACCESS_TOKEN
    cobrar responde 503: nunca cae a la simulada.
    """
    settings = get_settings()
    if settings.payment_gateway != "mercadopago":
        return None
    return _mercadopago_for(
        settings.mp_access_token or "", settings.mp_ars_per_usd, settings.public_api_url, settings.web_app_url
    )


@lru_cache
def _server_roles_for(url: str | None, timeout_seconds: float) -> ServerRolesClient:
    if not url:
        return UnconfiguredServerRolesClient()
    return HttpServerRolesClient(url, timeout_seconds)


def get_server_roles() -> ServerRolesClient:
    """Un cliente por proceso (reutiliza las conexiones). Sin SERVER_ROLES_URL, boostear responde 503."""
    settings = get_settings()
    return _server_roles_for(settings.server_roles_url, settings.server_roles_timeout_seconds)


CurrentUser = Annotated[str, Depends(get_current_user_id)]
IdempotencyKey = Annotated[str, Depends(get_idempotency_key)]
Gateway = Annotated[PaymentGateway, Depends(get_payment_gateway)]
MercadoPagoClient = Annotated[MercadoPago | None, Depends(get_mercadopago)]
ServerRoles = Annotated[ServerRolesClient, Depends(get_server_roles)]
Sessions = Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)]
