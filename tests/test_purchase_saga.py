"""
Saga de compra (ADR-009): compensación cuando no se puede acreditar, y conciliación de compras que
quedaron a medias. Contra PostgreSQL.
"""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from app.models import OutboxEvent, Payment, PointTransaction, Wallet
from app.services import payment_saga
from app.services.catalog import get_package

APPROVED_CARD = "4242424242424242"
LATER = datetime.now(UTC) + timedelta(hours=1)


async def buy(client, as_user, key="k1", card=APPROVED_CARD):
    return await client.post(
        "/api/v1/points/purchases",
        json={"package_id": "points_500", "card_number": card},
        headers=as_user("u1", idempotency_key=key),
    )


async def pending_purchase(sessions, key="k1") -> Payment:
    """Una compra registrada (paso 1) que no llegó a cobrarse ni a acreditarse: como si se cortara ahí."""
    package = get_package("points_500")
    details = {
        "kind": "points",
        "product_id": package.id,
        "points": package.points,
        "price_cents": package.price_cents,
        "currency": package.currency,
    }
    purchase, created = await payment_saga._start(sessions, "u1", key, details)
    assert created
    return purchase


async def charge(gateway, purchase: Payment, card=APPROVED_CARD):
    """El cobro del paso 2, hecho en la pasarela (con el id de la compra como clave)."""
    return await gateway.charge(
        amount_cents=purchase.price_cents,
        currency="USD",
        payment_method=await gateway.tokenize(card),
        idempotency_key=str(purchase.id),
    )


async def reload(db_session, purchase: Payment) -> Payment:
    db_session.expire_all()
    return await db_session.get(Payment, purchase.id)


# ── Compensación: se cobró pero no se pudo acreditar ──


async def test_si_falla_la_acreditacion_se_devuelve_el_cobro(client, as_user, db_session, gateway, monkeypatch):
    async def broken_complete(*args, **kwargs):
        raise RuntimeError("se cayó la base justo al acreditar")

    monkeypatch.setattr(payment_saga, "_complete", broken_complete)

    response = await buy(client, as_user)

    assert response.status_code == 503
    assert response.json()["code"] == "purchase_refunded"
    assert len(gateway.refunds) == 1
    purchase = (await db_session.execute(select(Payment))).scalar_one()
    assert purchase.status == "refunded"
    assert purchase.payment_reference == gateway.refunds[0]
    assert await db_session.get(Wallet, "u1") is None
    assert list((await db_session.execute(select(OutboxEvent.event_type))).scalars()) == ["payment.refunded"]


async def test_si_tampoco_se_puede_devolver_queda_pendiente_para_conciliar(
    client, as_user, db_session, gateway, monkeypatch
):
    async def broken_complete(*args, **kwargs):
        raise RuntimeError("se cayó la base")

    monkeypatch.setattr(payment_saga, "_complete", broken_complete)
    gateway.refund_fails = True

    response = await buy(client, as_user)

    assert response.status_code == 503
    assert response.json()["code"] == "payment_pending"
    purchase = (await db_session.execute(select(Payment))).scalar_one()
    assert purchase.status == "pending"


async def test_reintentar_una_compra_devuelta_responde_lo_mismo(client, as_user, gateway, monkeypatch):
    original = payment_saga._complete

    async def broken_complete(*args, **kwargs):
        raise RuntimeError("se cayó la base")

    monkeypatch.setattr(payment_saga, "_complete", broken_complete)
    await buy(client, as_user, key="k1")
    monkeypatch.setattr(payment_saga, "_complete", original)

    again = await buy(client, as_user, key="k1")

    assert again.status_code == 503
    assert again.json()["code"] == "purchase_refunded"
    assert gateway.charge_calls == 1


async def test_si_la_conciliacion_la_cerro_mientras_cobraba_se_devuelve_el_cobro(
    client, as_user, db_session, gateway, monkeypatch, sessions
):
    # El cobro tarda más que RECONCILE_AFTER: la conciliación no lo ve y da la compra por no cobrada; después la
    # pasarela aprueba. Antes respondía 201 con la compra `failed`, sin puntos y con el cobro hecho.
    approve = gateway.charge

    async def slow_charge(**kwargs):
        await payment_saga._fail(sessions, uuid.UUID(kwargs["idempotency_key"]), "not_charged")
        return await approve(**kwargs)

    monkeypatch.setattr(gateway, "charge", slow_charge)

    response = await buy(client, as_user)

    assert response.status_code == 503
    assert response.json()["code"] == "purchase_refunded"
    assert len(gateway.refunds) == 1
    purchase = (await db_session.execute(select(Payment))).scalar_one()
    assert purchase.status == "refunded"
    assert await db_session.get(Wallet, "u1") is None


async def test_si_acredito_pero_fallo_la_confirmacion_del_commit_no_se_devuelve(
    client, as_user, db_session, gateway, monkeypatch
):
    # El paso 3 se guardó pero el commit lanzó (se cortó la conexión antes del OK). Antes se devolvía el cobro y
    # el usuario se quedaba con los puntos y con la plata.
    original = payment_saga._complete

    async def commit_then_fail(*args, **kwargs):
        await original(*args, **kwargs)
        raise ConnectionError("se cortó la conexión al confirmar el commit")

    monkeypatch.setattr(payment_saga, "_complete", commit_then_fail)

    response = await buy(client, as_user)

    assert response.status_code == 201, response.text
    assert response.json()["purchase"]["status"] == "completed"
    assert response.json()["balance"] == 500
    assert gateway.refunds == []
    assert (await db_session.get(Wallet, "u1")).balance == 500


async def test_si_no_se_puede_leer_la_compra_no_se_devuelve_y_la_concilia_despues(
    client, as_user, db_session, gateway, monkeypatch, sessions
):
    original_lock = payment_saga._lock

    async def broken_complete(*args, **kwargs):
        raise RuntimeError("se cayó la base")

    async def broken_lock(*args, **kwargs):
        raise ConnectionError("la base sigue caída")

    monkeypatch.setattr(payment_saga, "_complete", broken_complete)
    monkeypatch.setattr(payment_saga, "_lock", broken_lock)

    response = await buy(client, as_user)

    assert response.status_code == 503
    assert response.json()["code"] == "payment_pending"
    assert gateway.refunds == []

    # Vuelve la base: la conciliación ve el cobro aprobado y acredita
    monkeypatch.undo()
    assert payment_saga._lock is original_lock
    await payment_saga.reconcile_pending_payments(sessions, gateway, now=LATER)
    assert (await db_session.get(Wallet, "u1")).balance == 500


# ── Conciliación de pagos pendientes ──


async def test_conciliar_acredita_una_compra_cobrada_que_no_se_llego_a_acreditar(sessions, db_session, gateway):
    purchase = await pending_purchase(sessions)
    result = await charge(gateway, purchase)

    closed = await payment_saga.reconcile_pending_payments(sessions, gateway, now=LATER)

    assert closed == 1
    purchase = await reload(db_session, purchase)
    assert (purchase.status, purchase.payment_reference) == ("completed", result.reference)
    assert (await db_session.get(Wallet, "u1")).balance == 500


async def test_conciliar_da_por_fallida_una_compra_que_nunca_se_cobro(sessions, db_session, gateway):
    purchase = await pending_purchase(sessions)

    await payment_saga.reconcile_pending_payments(sessions, gateway, now=LATER)

    purchase = await reload(db_session, purchase)
    assert (purchase.status, purchase.failure_reason) == ("failed", "not_charged")
    assert await db_session.get(Wallet, "u1") is None


async def test_conciliar_marca_fallida_una_compra_rechazada(sessions, db_session, gateway):
    purchase = await pending_purchase(sessions)
    await charge(gateway, purchase, card="4000000000009995")

    await payment_saga.reconcile_pending_payments(sessions, gateway, now=LATER)

    purchase = await reload(db_session, purchase)
    assert (purchase.status, purchase.failure_reason) == ("failed", "insufficient_funds")


async def test_conciliar_marca_devuelta_una_compra_cuyo_cobro_se_devolvio(sessions, db_session, gateway):
    purchase = await pending_purchase(sessions)
    result = await charge(gateway, purchase)
    await gateway.refund(result.reference)

    await payment_saga.reconcile_pending_payments(sessions, gateway, now=LATER)

    purchase = await reload(db_session, purchase)
    assert purchase.status == "refunded"
    assert await db_session.get(Wallet, "u1") is None


async def test_conciliar_no_toca_las_compras_recientes(sessions, db_session, gateway):
    purchase = await pending_purchase(sessions)
    await charge(gateway, purchase)

    closed = await payment_saga.reconcile_pending_payments(sessions, gateway)  # ahora: la compra es de recién

    assert closed == 0
    assert (await reload(db_session, purchase)).status == "pending"


async def test_conciliar_dos_veces_no_acredita_dos_veces(sessions, db_session, gateway):
    purchase = await pending_purchase(sessions)
    await charge(gateway, purchase)

    await payment_saga.reconcile_pending_payments(sessions, gateway, now=LATER)
    await payment_saga.reconcile_pending_payments(sessions, gateway, now=LATER)

    assert (await db_session.get(Wallet, "u1")).balance == 500
    assert await db_session.scalar(select(func.count()).select_from(PointTransaction)) == 1


async def test_si_la_pasarela_no_responde_la_compra_sigue_pendiente(sessions, db_session, gateway, monkeypatch):
    purchase = await pending_purchase(sessions)

    async def unavailable(_key):
        raise ConnectionError("la pasarela no responde")

    monkeypatch.setattr(gateway, "find_charge", unavailable)

    closed = await payment_saga.reconcile_pending_payments(sessions, gateway, now=LATER)

    assert closed == 0
    assert (await reload(db_session, purchase)).status == "pending"
