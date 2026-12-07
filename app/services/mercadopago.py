"""
Cliente de la API de Mercado Pago (ADR-012), con httpx y sin SDK. Puntos se cobran con Checkout Pro (una
preferencia por pago) y Premium con una suscripción de MP (`/preapproval`), que MP cobra sola todos los meses.

Lo que diga un webhook no se cree: se vuelve a pedir el recurso a la API con el Access Token (que nunca se loguea).
"""

import hashlib
import hmac
import logging
import uuid
from datetime import datetime
from typing import Any

import httpx

from app.services.payment_gateway import PaymentGatewayError

logger = logging.getLogger("payments.mercadopago")

API_URL = "https://api.mercadopago.com"
# payment_method de un pago de Checkout Pro (no hay token: el comprador elige el medio en MP)
CHECKOUT_METHOD = "mp_checkout"
# payment_method de un alta o una renovación de Premium: la suscripción de MP, que es la que cobra cada mes
PREAPPROVAL_PREFIX = "mp_preapproval_"


class MercadoPagoError(PaymentGatewayError):
    """MP no respondió o respondió con error: no se sabe en qué quedó (lo resuelve la conciliación)."""


def payment_id_from(external_reference: object) -> uuid.UUID | None:
    """El id de nuestro pago en el external_reference de MP, o None si no es uno nuestro."""
    try:
        return uuid.UUID(str(external_reference))
    except ValueError:
        return None


def ars_amount(price_cents: int, ars_per_usd: float) -> float:
    """El precio del catálogo (USD) en pesos, con dos decimales: lo que se cobra en MP."""
    return round(price_cents * ars_per_usd / 100, 2)


class MercadoPago:
    def __init__(
        self,
        access_token: str,
        *,
        ars_per_usd: float,
        notification_url: str | None,
        web_app_url: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        # transport: solo para los tests (httpx.MockTransport)
        self._http = httpx.AsyncClient(
            base_url=API_URL,
            timeout=10.0,
            headers={"Authorization": f"Bearer {access_token}"},
            transport=transport,
        )
        self.ars_per_usd = ars_per_usd
        self._notification_url = notification_url
        self._web_app_url = web_app_url.rstrip("/")

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise MercadoPagoError(f"Mercado Pago no respondió ({method} {path})") from exc
        if response.status_code >= 400:
            logger.warning(
                "Mercado Pago respondió %s a %s %s: %s", response.status_code, method, path, response.text[:300]
            )
            raise MercadoPagoError(f"Mercado Pago respondió {response.status_code} ({method} {path})")
        return response.json()

    def back_url(self, payment_id: Any) -> str:
        """Adonde vuelve el comprador: la web consulta el pago con este id hasta que se cierre."""
        return f"{self._web_app_url}/?payment={payment_id}"

    # ── Checkout Pro (puntos) ──

    async def create_preference(self, *, payment_id: Any, title: str, price_cents: int, expires_at: datetime) -> str:
        """Preferencia de un pago único; devuelve el init_point (la URL del checkout)."""
        back = self.back_url(payment_id)
        body: dict[str, Any] = {
            "items": [
                {
                    "id": str(payment_id),
                    "title": title,
                    "quantity": 1,
                    "currency_id": "ARS",
                    "unit_price": ars_amount(price_cents, self.ars_per_usd),
                }
            ],
            "external_reference": str(payment_id),
            "back_urls": {"success": back, "failure": back, "pending": back},
            # Después de esto la conciliación da el pago por fallido: que MP tampoco lo deje pagar
            "expires": True,
            "expiration_date_to": expires_at.isoformat(timespec="milliseconds"),
        }
        # MP rechaza auto_return si la vuelta no es https (en local el comprador vuelve con el botón del checkout)
        if back.startswith("https://"):
            body["auto_return"] = "approved"
        if self._notification_url:
            body["notification_url"] = self._notification_url
        return (await self._request("POST", "/checkout/preferences", json=body))["init_point"]

    async def get_payment(self, mp_payment_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/v1/payments/{mp_payment_id}")

    async def search_payments(self, external_reference: str) -> list[dict[str, Any]]:
        """Los cobros de MP de un pago nuestro (para conciliar sin webhook)."""
        data = await self._request(
            "GET", "/v1/payments/search", params={"external_reference": external_reference, "sort": "date_created"}
        )
        return data.get("results", [])

    async def refund(self, reference: str) -> None:
        """
        La compensación de la saga (ADR-010). Un cobro de Checkout Pro o una renovación se devuelve entero; un alta
        de Premium (su referencia es la suscripción de MP) se compensa cancelando la suscripción.
        """
        if reference.startswith(PREAPPROVAL_PREFIX):
            await self.cancel_preapproval(reference.removeprefix(PREAPPROVAL_PREFIX))
            return
        await self._request(
            "POST", f"/v1/payments/{reference}/refunds", json={}, headers={"X-Idempotency-Key": f"refund-{reference}"}
        )

    # ── Suscripciones (Premium) ──

    async def create_preapproval(
        self, *, payment_id: Any, reason: str, price_cents: int, months: int, payer_email: str
    ) -> dict[str, Any]:
        """Suscripción sin plan: MP cobra `price_cents` cada `months` meses. Devuelve id e init_point."""
        return await self._request(
            "POST",
            "/preapproval",
            json={
                "reason": reason,
                "external_reference": str(payment_id),
                # MP la rechaza si no es el mail de la cuenta que paga (en pruebas, el comprador de prueba)
                "payer_email": payer_email,
                "back_url": self.back_url(payment_id),
                "status": "pending",
                "auto_recurring": {
                    "frequency": months,
                    "frequency_type": "months",
                    "transaction_amount": ars_amount(price_cents, self.ars_per_usd),
                    "currency_id": "ARS",
                },
            },
        )

    async def get_preapproval(self, preapproval_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/preapproval/{preapproval_id}")

    async def cancel_preapproval(self, preapproval_id: str) -> None:
        await self._request("PUT", f"/preapproval/{preapproval_id}", json={"status": "cancelled"})

    async def get_authorized_payment(self, authorized_payment_id: str) -> dict[str, Any]:
        """Un cobro de una suscripción (webhook subscription_authorized_payment)."""
        return await self._request("GET", f"/authorized_payments/{authorized_payment_id}")


def verify_signature(
    secret: str | None, x_signature: str | None, x_request_id: str | None, data_id: str | None
) -> bool:
    """
    Firma de un webhook de MP: `x-signature: ts=...,v1=<hex>`, un HMAC-SHA256 con la clave secreta del manifest
    `id:<data.id>;request-id:<x-request-id>;ts:<ts>;` (lo que falte no va). Sin clave configurada no pasa ninguno.
    """
    if not secret or not x_signature:
        return False
    parts = dict(part.strip().split("=", 1) for part in x_signature.split(",") if "=" in part)
    ts, v1 = parts.get("ts"), parts.get("v1")
    if not ts or not v1:
        return False
    manifest = ""
    if data_id:
        # MP firma el id en minúsculas si es alfanumérico
        manifest += f"id:{data_id.lower() if data_id.isalnum() else data_id};"
    if x_request_id:
        manifest += f"request-id:{x_request_id};"
    manifest += f"ts:{ts};"
    expected = hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, v1)
