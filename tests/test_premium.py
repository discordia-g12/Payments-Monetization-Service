"""Historias: Suscribirse a Premium y Cancelar Premium (ADR-011), con renovación y vencimiento. Contra PostgreSQL."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from app.models import OutboxEvent, Payment, Subscription
from app.services import payment_saga, premium
from app.services.payment_gateway import PaymentGatewayError

APPROVED_CARD = "4242424242424242"
DECLINED_CARD = "4000000000000002"
SUBSCRIPTION = "/api/v1/payments/premium/subscription"
LATER = datetime.now(UTC) + timedelta(hours=1)


async def subscribe(client, as_user, user="u1", key="k1", plan="monthly", card=APPROVED_CARD):
    return await client.post(
        SUBSCRIPTION, json={"plan": plan, "card_number": card}, headers=as_user(user, idempotency_key=key)
    )


async def subscription_of(db_session, user="u1") -> Subscription:
    db_session.expire_all()
    return (await db_session.execute(select(Subscription).where(Subscription.user_id == user))).scalar_one()


async def move_period_end(db_session, end: datetime, user="u1") -> None:
    """Corre el fin del período (como si hubiera pasado el tiempo)."""
    await db_session.execute(
        update(Subscription)
        .where(Subscription.user_id == user)
        .values(current_period_start=end - timedelta(days=30), current_period_end=end)
    )
    await db_session.commit()


async def premium_events(db_session) -> list[OutboxEvent]:
    rows = await db_session.execute(
        select(OutboxEvent).where(OutboxEvent.event_type.like("premium.%")).order_by(OutboxEvent.created_at)
    )
    return list(rows.scalars())


# ── Suscribirse ──


async def test_suscribirse_cobra_y_activa_premium_por_un_periodo(client, as_user, db_session):
    response = await subscribe(client, as_user)

    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["plan"], body["status"], body["cancel_at_period_end"]) == ("monthly", "active", False)
    start = datetime.fromisoformat(body["current_period_start"])
    assert datetime.fromisoformat(body["current_period_end"]) - start == timedelta(days=30)

    payment = (await db_session.execute(select(Payment))).scalar_one()
    assert (payment.kind, payment.product_id, payment.price_cents, payment.status) == (
        "premium",
        "premium_monthly",
        999,
        "completed",
    )
    assert str(payment.subscription_id) == body["id"]
    subscription = await subscription_of(db_session)
    assert subscription.payment_method.startswith("pm_sim_")
    assert "4242" not in subscription.payment_method


async def test_el_alta_publica_premium_activated_con_premium_until(client, as_user, db_session):
    body = (await subscribe(client, as_user)).json()

    [event] = await premium_events(db_session)
    assert event.event_type == "premium.activated"
    assert event.payload["user_id"] == "u1"
    assert datetime.fromisoformat(event.payload["premium_until"]) == datetime.fromisoformat(
        body["current_period_end"]
    )


async def test_el_plan_anual_dura_un_anio(client, as_user):
    body = (await subscribe(client, as_user, plan="yearly")).json()
    start, end = (datetime.fromisoformat(body[k]) for k in ("current_period_start", "current_period_end"))
    assert end - start == timedelta(days=365)


async def test_pago_rechazado_no_activa_premium(client, as_user, db_session):
    response = await subscribe(client, as_user, card=DECLINED_CARD)

    assert response.status_code == 402
    assert response.json()["code"] == "payment_declined"
    assert await db_session.scalar(select(Subscription)) is None
    assert (await client.get(SUBSCRIPTION, headers=as_user("u1"))).json() == {"premium": False, "subscription": None}


async def test_con_premium_no_se_puede_suscribir_de_nuevo_ni_se_cobra(client, as_user, gateway):
    await subscribe(client, as_user, key="k1")

    response = await subscribe(client, as_user, key="k2")

    assert response.status_code == 409
    assert response.json()["code"] == "already_premium"
    assert gateway.charge_calls == 1


async def test_reintentar_el_alta_con_la_misma_clave_no_cobra_dos_veces(client, as_user, gateway):
    first = await subscribe(client, as_user, key="k1")
    again = await subscribe(client, as_user, key="k1")

    assert again.status_code == 201
    assert again.json()["id"] == first.json()["id"]
    assert gateway.charge_calls == 1


async def test_el_plan_tiene_que_existir(client, as_user):
    response = await subscribe(client, as_user, plan="weekly")
    assert response.status_code == 422


async def test_los_planes_son_los_de_la_web(client, as_user):
    plans = (await client.get("/api/v1/payments/premium/plans", headers=as_user("u1"))).json()["plans"]
    assert [(p["plan"], p["price_cents"], p["period_days"]) for p in plans] == [
        ("monthly", 999, 30),
        ("yearly", 9999, 365),
    ]


async def test_otro_usuario_ve_si_tiene_premium_para_la_insignia(client, as_user):
    body = (await subscribe(client, as_user, user="u1")).json()

    seen = (await client.get("/api/v1/payments/premium/users/u1", headers=as_user("u2"))).json()
    other = (await client.get("/api/v1/payments/premium/users/u3", headers=as_user("u2"))).json()

    assert seen["premium"] is True
    assert datetime.fromisoformat(seen["premium_until"]) == datetime.fromisoformat(body["current_period_end"])
    assert other == {"user_id": "u3", "premium": False, "premium_until": None}


# ── Cancelar (CA 1) ──


async def test_ca1_cancelar_no_renueva_pero_mantiene_premium_hasta_la_fecha_paga(
    client, as_user, db_session, sessions, gateway
):
    body = (await subscribe(client, as_user)).json()

    response = await client.delete(SUBSCRIPTION, headers=as_user("u1"))

    assert response.status_code == 200
    canceled = response.json()
    assert (canceled["status"], canceled["cancel_at_period_end"]) == ("canceled", True)
    assert canceled["current_period_end"] == body["current_period_end"]
    mine = (await client.get(SUBSCRIPTION, headers=as_user("u1"))).json()
    assert mine["premium"] is True

    # Al llegar al fin del período no se renueva: vence
    await move_period_end(db_session, datetime.now(UTC) - timedelta(minutes=1))
    assert await premium.renew_due_subscriptions(sessions, gateway) == 0
    assert gateway.charge_calls == 1
    assert await premium.expire_ended_subscriptions(sessions) == 1
    assert (await subscription_of(db_session)).status == "expired"
    assert (await client.get(SUBSCRIPTION, headers=as_user("u1"))).json()["premium"] is False


async def test_cancelar_dos_veces_responde_lo_mismo(client, as_user):
    await subscribe(client, as_user)
    first = await client.delete(SUBSCRIPTION, headers=as_user("u1"))
    again = await client.delete(SUBSCRIPTION, headers=as_user("u1"))

    assert again.status_code == 200
    assert again.json() == first.json()


async def test_cancelar_sin_premium_responde_404(client, as_user):
    response = await client.delete(SUBSCRIPTION, headers=as_user("u1"))
    assert response.status_code == 404
    assert response.json()["code"] == "not_premium"


async def test_cancelada_y_vigente_no_se_puede_suscribir_de_nuevo(client, as_user):
    await subscribe(client, as_user, key="k1")
    await client.delete(SUBSCRIPTION, headers=as_user("u1"))

    response = await subscribe(client, as_user, key="k2")

    assert response.status_code == 409


async def test_cuando_vence_la_cancelada_se_puede_suscribir_de_nuevo(client, as_user, db_session):
    await subscribe(client, as_user, key="k1")
    await client.delete(SUBSCRIPTION, headers=as_user("u1"))
    # Terminó el período, pero el job todavía no la venció: el alta la vence
    await move_period_end(db_session, datetime.now(UTC) - timedelta(minutes=1))

    response = await subscribe(client, as_user, key="k2")

    assert response.status_code == 201, response.text
    statuses = sorted((await db_session.execute(select(Subscription.status))).scalars())
    assert statuses == ["active", "expired"]


# ── Renovación ──


async def test_renueva_al_final_del_periodo_sin_hueco(client, as_user, db_session, sessions, gateway):
    await subscribe(client, as_user)
    end = datetime.now(UTC) + timedelta(minutes=30)  # vence dentro de RENEW_BEFORE
    await move_period_end(db_session, end)

    assert await premium.renew_due_subscriptions(sessions, gateway) == 1

    subscription = await subscription_of(db_session)
    assert subscription.status == "active"
    assert subscription.current_period_start == end
    assert subscription.current_period_end == end + timedelta(days=30)
    renewal = (await db_session.execute(select(Payment).where(Payment.kind == "premium_renewal"))).scalar_one()
    assert (renewal.status, renewal.price_cents, renewal.subscription_id) == ("completed", 999, subscription.id)
    renewed = (await premium_events(db_session))[-1]
    assert renewed.event_type == "premium.renewed"
    assert datetime.fromisoformat(renewed.payload["premium_until"]) == subscription.current_period_end

    # La vuelta siguiente ya no la ve vencida
    assert await premium.renew_due_subscriptions(sessions, gateway) == 0
    assert gateway.charge_calls == 2


async def test_no_renueva_las_que_no_vencen_todavia(client, as_user, sessions, gateway):
    await subscribe(client, as_user)
    assert await premium.renew_due_subscriptions(sessions, gateway) == 0
    assert gateway.charge_calls == 1


async def test_un_periodo_no_se_cobra_dos_veces_si_la_pasarela_no_respondio(
    client, as_user, db_session, sessions, gateway
):
    await subscribe(client, as_user)
    await move_period_end(db_session, datetime.now(UTC) + timedelta(minutes=30))
    gateway.unavailable = True
    await premium.renew_due_subscriptions(sessions, gateway)  # no se sabe si cobró: pendiente
    gateway.unavailable = False

    await premium.renew_due_subscriptions(sessions, gateway)  # la misma clave: no vuelve a cobrar
    assert gateway.charge_calls == 2  # el alta y el intento sin respuesta

    # La conciliación pregunta y, como nunca se cobró, la da por fallida; la próxima vuelta la intenta de nuevo
    await payment_saga.reconcile_pending_payments(sessions, gateway, now=LATER)
    renewal = (await db_session.execute(select(Payment).where(Payment.kind == "premium_renewal"))).scalar_one()
    assert (renewal.status, renewal.failure_reason) == ("failed", "not_charged")


async def test_renovacion_rechazada_mantiene_premium_hasta_el_fin_y_despues_vence(
    client, as_user, db_session, sessions, gateway
):
    await subscribe(client, as_user)
    end = datetime.now(UTC) + timedelta(minutes=30)
    await move_period_end(db_session, end)
    # La tarjeta guardada ahora se rechaza
    await db_session.execute(update(Subscription).values(payment_method="pm_sim_insufficient_funds_x"))
    await db_session.commit()

    assert await premium.renew_due_subscriptions(sessions, gateway) == 0

    assert (await subscription_of(db_session)).status == "past_due"
    assert (await client.get(SUBSCRIPTION, headers=as_user("u1"))).json()["premium"] is True
    assert await premium.renew_due_subscriptions(sessions, gateway) == 0  # no se reintenta
    assert await premium.expire_ended_subscriptions(sessions, now=end + timedelta(seconds=1)) == 1
    assert (await subscription_of(db_session)).status == "expired"


async def test_si_cancela_mientras_la_renovacion_esta_pendiente_se_devuelve_el_cobro(
    client, as_user, db_session, sessions, gateway, monkeypatch
):
    await subscribe(client, as_user)
    await move_period_end(db_session, datetime.now(UTC) + timedelta(minutes=30))
    # El cobro sale pero la respuesta no llega: la renovación queda pendiente
    approve = gateway.charge

    async def lost_response(**kwargs):
        await approve(**kwargs)
        raise PaymentGatewayError("se cortó la respuesta")

    monkeypatch.setattr(gateway, "charge", lost_response)
    await premium.renew_due_subscriptions(sessions, gateway)
    monkeypatch.undo()

    await client.delete(SUBSCRIPTION, headers=as_user("u1"))
    await payment_saga.reconcile_pending_payments(sessions, gateway, now=LATER)

    renewal = (await db_session.execute(select(Payment).where(Payment.kind == "premium_renewal"))).scalar_one()
    assert renewal.status == "refunded"
    assert gateway.refunds == [renewal.payment_reference]
    subscription = await subscription_of(db_session)
    assert subscription.status == "canceled"
    assert subscription.current_period_end < datetime.now(UTC) + timedelta(hours=1)  # no se corrió
