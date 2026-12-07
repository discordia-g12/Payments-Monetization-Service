"""
Mercado Pago (ADR-012): compra de puntos con Checkout Pro, Premium con suscripciones de MP, webhook y conciliación.
La API de MP es de mentira (httpx.MockTransport): ningún test sale a internet. Contra PostgreSQL.
"""

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, update

from app.api.deps import get_mercadopago
from app.main import app
from app.models import OutboxEvent, Payment, Subscription, Wallet
from app.services import checkout, premium
from app.services.mercadopago import MercadoPago, verify_signature
from app.services.payment_saga import reconcile_pending_payments

SECRET = "webhook-secret"
PURCHASES = "/api/v1/points/purchases"
SUBSCRIPTION = "/api/v1/payments/premium/subscription"
WEBHOOK = "/api/v1/payments/webhooks/mercadopago"


class FakeMercadoPago:
    """La API de MP en memoria: lo que el test "paga" en MP queda acá y el cliente real lo lee por HTTP."""

    def __init__(self) -> None:
        self.preferences: list[dict] = []
        self.payments: dict[str, dict] = {}
        self.preapprovals: dict[str, dict] = {}
        self.authorized: dict[str, dict] = {}
        self.refunds: list[str] = []
        self.cancelled: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else {}
        if (method, path) == ("POST", "/checkout/preferences"):
            self.preferences.append(body)
            return httpx.Response(
                201, json={"id": f"pref-{len(self.preferences)}", "init_point": "https://mp/checkout"}
            )
        if (method, path) == ("GET", "/v1/payments/search"):
            ref = request.url.params["external_reference"]
            return httpx.Response(
                200, json={"results": [p for p in self.payments.values() if p["external_reference"] == ref]}
            )
        if method == "POST" and path.endswith("/refunds"):
            self.refunds.append(path.split("/")[3])
            return httpx.Response(201, json={"id": 1})
        if method == "GET" and path.startswith("/v1/payments/"):
            return self._get(self.payments, path)
        if (method, path) == ("POST", "/preapproval"):
            preapproval = {**body, "id": f"pre{len(self.preapprovals) + 1}", "init_point": "https://mp/subscribe"}
            self.preapprovals[preapproval["id"]] = preapproval
            return httpx.Response(201, json=preapproval)
        if method == "PUT" and path.startswith("/preapproval/"):
            self.cancelled.append(path.rsplit("/", 1)[1])
            return httpx.Response(200, json={})
        if method == "GET" and path.startswith("/preapproval/"):
            return self._get(self.preapprovals, path)
        if method == "GET" and path.startswith("/authorized_payments/"):
            return self._get(self.authorized, path)
        return httpx.Response(404, json={"message": "not found"})

    @staticmethod
    def _get(store: dict, path: str) -> httpx.Response:
        item = store.get(path.rsplit("/", 1)[1])
        return httpx.Response(200, json=item) if item else httpx.Response(404, json={"message": "not found"})

    def pay(self, payment_id, status="approved", mp_id="111", status_detail="accredited") -> str:
        """El comprador paga en el checkout del pago `payment_id`."""
        self.payments[mp_id] = {
            "id": int(mp_id),
            "status": status,
            "status_detail": status_detail,
            "external_reference": str(payment_id),
        }
        return mp_id


@pytest.fixture
def fake_mp() -> FakeMercadoPago:
    return FakeMercadoPago()


@pytest.fixture
def mp(fake_mp) -> MercadoPago:
    return MercadoPago(
        "TEST-token",
        ars_per_usd=1000,
        notification_url="https://api.test/api/v1/payments/webhooks/mercadopago",
        web_app_url="https://web.test",
        transport=httpx.MockTransport(fake_mp.handler),
    )


@pytest.fixture
def mp_client(client, mp, monkeypatch):
    """El cliente HTTP de la app con PAYMENT_GATEWAY=mercadopago."""
    monkeypatch.setenv("MP_WEBHOOK_SECRET", SECRET)
    app.dependency_overrides[get_mercadopago] = lambda: mp
    return client


def signed(data_id: str, request_id: str = "req-1", ts: str = "1700000000", secret: str = SECRET) -> dict[str, str]:
    manifest = f"id:{data_id};request-id:{request_id};ts:{ts};"
    v1 = hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()
    return {"x-signature": f"ts={ts},v1={v1}", "x-request-id": request_id}


async def notify(client, topic: str, data_id: str, headers: dict | None = None):
    return await client.post(
        f"{WEBHOOK}?data.id={data_id}&type={topic}",
        json={"type": topic, "data": {"id": data_id}},
        headers=headers if headers is not None else signed(data_id),
    )


async def buy(client, as_user, key="k1", package="points_500", user="u1"):
    return await client.post(PURCHASES, json={"package_id": package}, headers=as_user(user, idempotency_key=key))


async def event_types(db_session) -> list[str]:
    return sorted((await db_session.execute(select(OutboxEvent.event_type))).scalars())


# ── Firma del webhook ──


def test_firma_valida():
    headers = signed("123")
    assert verify_signature(SECRET, headers["x-signature"], headers["x-request-id"], "123")


def test_firma_con_otra_clave_o_otro_id_no_pasa():
    headers = signed("123", secret="otra")
    assert not verify_signature(SECRET, headers["x-signature"], headers["x-request-id"], "123")
    headers = signed("123")
    assert not verify_signature(SECRET, headers["x-signature"], headers["x-request-id"], "124")


def test_sin_clave_configurada_o_sin_header_no_pasa_ninguno():
    headers = signed("123")
    assert not verify_signature(None, headers["x-signature"], headers["x-request-id"], "123")
    assert not verify_signature(SECRET, None, "req-1", "123")
    assert not verify_signature(SECRET, "basura", "req-1", "123")


# ── Puntos con Checkout Pro ──


async def test_comprar_deja_el_pago_pendiente_y_devuelve_el_checkout(mp_client, as_user, fake_mp, db_session):
    response = await buy(mp_client, as_user)

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "pending"
    assert body["checkout_url"] == "https://mp/checkout"
    preference = fake_mp.preferences[0]
    assert preference["external_reference"] == body["payment_id"]
    # USD 4,99 a 1000 ARS por dólar
    assert preference["items"][0]["unit_price"] == 4990.0
    assert preference["items"][0]["currency_id"] == "ARS"
    assert preference["back_urls"]["success"] == f"https://web.test/?payment={body['payment_id']}"
    assert preference["notification_url"].endswith(WEBHOOK)
    assert await db_session.get(Wallet, "u1") is None


async def test_el_webhook_de_un_pago_aprobado_acredita_los_puntos(mp_client, as_user, fake_mp, db_session):
    payment_id = (await buy(mp_client, as_user)).json()["payment_id"]
    mp_id = fake_mp.pay(payment_id)

    response = await notify(mp_client, "payment", mp_id)

    assert response.status_code == 200
    assert (await db_session.get(Wallet, "u1")).balance == 500
    payment = await db_session.scalar(select(Payment))
    assert (payment.status, payment.payment_reference) == ("completed", mp_id)
    assert await event_types(db_session) == ["payment.completed", "points.purchased"]


async def test_el_mismo_webhook_dos_veces_acredita_una_sola_vez(mp_client, as_user, fake_mp, db_session):
    payment_id = (await buy(mp_client, as_user)).json()["payment_id"]
    mp_id = fake_mp.pay(payment_id)

    await notify(mp_client, "payment", mp_id)
    await notify(mp_client, "payment", mp_id)

    assert (await db_session.get(Wallet, "u1")).balance == 500
    assert fake_mp.refunds == []


async def test_un_webhook_con_la_firma_alterada_da_401_y_no_aplica_nada(mp_client, as_user, fake_mp, db_session):
    payment_id = (await buy(mp_client, as_user)).json()["payment_id"]
    mp_id = fake_mp.pay(payment_id)

    response = await notify(mp_client, "payment", mp_id, headers=signed(mp_id, secret="otra"))

    assert response.status_code == 401
    assert (await db_session.scalar(select(Payment))).status == "pending"


async def test_un_pago_rechazado_queda_fallido_sin_puntos(mp_client, as_user, fake_mp, db_session):
    payment_id = (await buy(mp_client, as_user)).json()["payment_id"]
    mp_id = fake_mp.pay(payment_id, status="rejected", status_detail="cc_rejected_other_reason")

    await notify(mp_client, "payment", mp_id)

    payment = await db_session.scalar(select(Payment))
    assert (payment.status, payment.failure_reason) == ("failed", "cc_rejected_other_reason")
    assert await db_session.get(Wallet, "u1") is None


async def test_un_pago_en_proceso_sigue_pendiente(mp_client, as_user, fake_mp, db_session):
    payment_id = (await buy(mp_client, as_user)).json()["payment_id"]
    mp_id = fake_mp.pay(payment_id, status="in_process")

    await notify(mp_client, "payment", mp_id)

    assert (await db_session.scalar(select(Payment))).status == "pending"


async def test_si_paga_despues_de_un_rechazo_el_cobro_se_devuelve(mp_client, as_user, fake_mp, db_session):
    payment_id = (await buy(mp_client, as_user)).json()["payment_id"]
    await notify(mp_client, "payment", fake_mp.pay(payment_id, status="rejected", mp_id="111"))
    await notify(mp_client, "payment", fake_mp.pay(payment_id, mp_id="222"))

    assert fake_mp.refunds == ["222"]
    assert (await db_session.scalar(select(Payment))).status == "refunded"
    assert await db_session.get(Wallet, "u1") is None


async def test_si_paga_dos_veces_el_mismo_pago_el_segundo_cobro_se_devuelve(mp_client, as_user, fake_mp, db_session):
    payment_id = (await buy(mp_client, as_user)).json()["payment_id"]
    await notify(mp_client, "payment", fake_mp.pay(payment_id, mp_id="111"))
    await notify(mp_client, "payment", fake_mp.pay(payment_id, mp_id="222"))

    assert fake_mp.refunds == ["222"]
    assert (await db_session.get(Wallet, "u1")).balance == 500


async def test_un_reintento_de_un_pago_cerrado_no_pide_otro_checkout(mp_client, as_user, fake_mp):
    payment_id = (await buy(mp_client, as_user)).json()["payment_id"]
    await notify(mp_client, "payment", fake_mp.pay(payment_id))

    response = await buy(mp_client, as_user)

    assert response.json() == {"payment_id": payment_id, "status": "completed", "checkout_url": None}
    assert len(fake_mp.preferences) == 1


async def test_consultar_el_pago_lo_confirma_aunque_no_llegue_el_webhook(mp_client, as_user, fake_mp, db_session):
    payment_id = (await buy(mp_client, as_user)).json()["payment_id"]
    fake_mp.pay(payment_id)

    response = await mp_client.get(f"/api/v1/payments/{payment_id}", headers=as_user("u1"))

    assert response.status_code == 200
    assert response.json()["status"] == "completed"
    assert (await db_session.get(Wallet, "u1")).balance == 500


async def test_el_pago_de_otro_usuario_no_se_ve(mp_client, as_user):
    payment_id = (await buy(mp_client, as_user)).json()["payment_id"]

    response = await mp_client.get(f"/api/v1/payments/{payment_id}", headers=as_user("u2"))

    assert response.status_code == 404


# ── Conciliación ──


async def test_conciliar_aplica_un_pago_aprobado_sin_webhook(mp_client, as_user, fake_mp, sessions, mp, db_session):
    payment_id = (await buy(mp_client, as_user)).json()["payment_id"]
    fake_mp.pay(payment_id)

    assert await checkout.reconcile(sessions, mp, now=datetime.now(UTC) + timedelta(minutes=10)) == 1
    assert (await db_session.get(Wallet, "u1")).balance == 500


async def test_conciliar_da_por_fallido_un_checkout_que_vencio_sin_pagar(mp_client, as_user, sessions, mp, db_session):
    await buy(mp_client, as_user)

    assert await checkout.reconcile(sessions, mp, now=datetime.now(UTC) + timedelta(minutes=10)) == 0
    assert await checkout.reconcile(sessions, mp, now=datetime.now(UTC) + timedelta(hours=2)) == 1
    payment = await db_session.scalar(select(Payment))
    assert (payment.status, payment.failure_reason) == ("failed", "not_charged")


async def test_la_conciliacion_simulada_no_toca_los_pagos_de_mercadopago(
    mp_client, as_user, sessions, gateway, db_session
):
    await buy(mp_client, as_user)

    assert await reconcile_pending_payments(sessions, gateway, now=datetime.now(UTC) + timedelta(hours=2)) == 0
    assert (await db_session.scalar(select(Payment))).status == "pending"


# ── Premium con suscripciones de MP ──


async def subscribe(client, as_user, key="s1", plan="monthly", email="comprador@test.com"):
    return await client.post(
        SUBSCRIPTION, json={"plan": plan, "payer_email": email}, headers=as_user("u1", idempotency_key=key)
    )


async def activate(client, as_user, fake_mp) -> str:
    """Se suscribe y MP avisa que el comprador autorizó la suscripción. Devuelve el id de la preapproval."""
    payment_id = (await subscribe(client, as_user)).json()["payment_id"]
    preapproval_id = next(p["id"] for p in fake_mp.preapprovals.values() if p["external_reference"] == payment_id)
    fake_mp.preapprovals[preapproval_id]["status"] = "authorized"
    await notify(client, "subscription_preapproval", preapproval_id)
    return preapproval_id


async def test_suscribirse_pide_el_mail_de_mercadopago(mp_client, as_user):
    response = await mp_client.post(SUBSCRIPTION, json={"plan": "monthly"}, headers=as_user("u1", idempotency_key="s1"))

    assert response.status_code == 422
    assert response.json()["code"] == "payer_email_required"


async def test_suscribirse_crea_la_suscripcion_en_mp(mp_client, as_user, fake_mp, db_session):
    response = await subscribe(mp_client, as_user, plan="yearly")

    assert response.status_code == 202, response.text
    assert response.json()["checkout_url"] == "https://mp/subscribe"
    preapproval = next(iter(fake_mp.preapprovals.values()))
    assert preapproval["payer_email"] == "comprador@test.com"
    assert preapproval["auto_recurring"] == {
        "frequency": 12,
        "frequency_type": "months",
        "transaction_amount": 99990.0,
        "currency_id": "ARS",
    }
    payment = await db_session.scalar(select(Payment))
    assert (payment.status, payment.payment_method) == ("pending", f"mp_preapproval_{preapproval['id']}")


async def test_la_suscripcion_autorizada_activa_premium(mp_client, as_user, fake_mp, db_session):
    preapproval_id = await activate(mp_client, as_user, fake_mp)

    subscription = await db_session.scalar(select(Subscription))
    assert (subscription.status, subscription.payment_method) == ("active", f"mp_preapproval_{preapproval_id}")
    assert "premium.activated" in await event_types(db_session)
    assert (await mp_client.get(SUBSCRIPTION, headers=as_user("u1"))).json()["premium"] is True


async def test_el_primer_cobro_no_renueva_y_el_del_mes_siguiente_si_una_vez(
    mp_client, as_user, fake_mp, sessions, mp, db_session
):
    preapproval_id = await activate(mp_client, as_user, fake_mp)
    period_end = (await db_session.scalar(select(Subscription))).current_period_end
    fake_mp.authorized["ap1"] = {
        "id": "ap1",
        "preapproval_id": preapproval_id,
        "payment": {"id": 9001, "status": "approved"},
    }
    fake_mp.authorized["ap2"] = {
        "id": "ap2",
        "preapproval_id": preapproval_id,
        "payment": {"id": 9002, "status": "approved"},
    }

    # El del alta, recién activada: no renueva
    await notify(mp_client, "subscription_authorized_payment", "ap1")
    # El del mes siguiente, dos veces
    near_end = period_end - timedelta(hours=2)
    await premium.apply_authorized_payment(sessions, mp, fake_mp.authorized["ap2"], now=near_end)
    await premium.apply_authorized_payment(sessions, mp, fake_mp.authorized["ap2"], now=near_end)

    db_session.expire_all()
    subscription = await db_session.scalar(select(Subscription))
    assert subscription.current_period_end == period_end + timedelta(days=30)
    assert subscription.last_payment_reference == "9002"
    assert (await event_types(db_session)).count("premium.renewed") == 1


async def test_cancelar_cancela_tambien_en_mp(mp_client, as_user, fake_mp, db_session):
    preapproval_id = await activate(mp_client, as_user, fake_mp)

    response = await mp_client.delete(SUBSCRIPTION, headers=as_user("u1"))

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "canceled"
    assert fake_mp.cancelled == [preapproval_id]


async def test_el_job_de_renovaciones_no_cobra_las_de_mp(mp_client, as_user, fake_mp, sessions, gateway, db_session):
    await activate(mp_client, as_user, fake_mp)
    await db_session.execute(update(Subscription).values(current_period_end=datetime.now(UTC) + timedelta(minutes=5)))
    await db_session.commit()

    assert await premium.renew_due_subscriptions(sessions, gateway) == 0
    assert gateway.charge_calls == 0


async def test_un_cobro_de_la_suscripcion_que_llega_como_payment_no_se_devuelve(
    mp_client, as_user, fake_mp, db_session
):
    await activate(mp_client, as_user, fake_mp)
    premium_payment = await db_session.scalar(select(Payment))
    # Los cobros mensuales también llegan como `payment`, con el external_reference de la suscripción
    mp_id = fake_mp.pay(premium_payment.id, mp_id="9001")

    await notify(mp_client, "payment", mp_id)

    assert fake_mp.refunds == []
    assert fake_mp.cancelled == []


@pytest.mark.parametrize(
    ("web_app_url", "auto_return"), [("https://web.test", "approved"), ("http://localhost:5173", None)]
)
async def test_auto_return_solo_con_una_vuelta_https(fake_mp, web_app_url, auto_return):
    mp = MercadoPago(
        "TEST-token",
        ars_per_usd=1000,
        notification_url=None,
        web_app_url=web_app_url,
        transport=httpx.MockTransport(fake_mp.handler),
    )
    await mp.create_preference(payment_id="p1", title="Puntos", price_cents=100, expires_at=datetime.now(UTC))
    assert fake_mp.preferences[0].get("auto_return") == auto_return
