"""Pasarela de pago simulada (ADR-004). Contra PostgreSQL: guarda sus cobros en la base."""

import pytest
from sqlalchemy.exc import SQLAlchemyError

from app.services.payment_gateway import PaymentGatewayError, SimulatedPaymentGateway

APPROVED = "4242 4242 4242 4242"


@pytest.fixture
def new_gateway(sessions):
    """Una pasarela nueva sobre la base del test: dos llamadas son como el mismo servicio antes y después de
    reiniciar."""
    return lambda: SimulatedPaymentGateway(lambda: sessions)


async def charge(gateway: SimulatedPaymentGateway, card: str, key: str = "k1"):
    token = await gateway.tokenize(card)
    return await gateway.charge(amount_cents=499, currency="USD", payment_method=token, idempotency_key=key)


async def test_la_tarjeta_4242_se_aprueba_con_un_comprobante_unico(new_gateway):
    gateway = new_gateway()
    first = await charge(gateway, APPROVED, "k1")
    second = await charge(gateway, APPROVED, "k2")

    assert first.approved and second.approved
    assert first.reference.startswith("sim_")
    assert first.reference != second.reference
    assert first.decline_reason is None


@pytest.mark.parametrize(
    "card, reason", [("4000000000000002", "card_declined"), ("4000 0000 0000 9995", "insufficient_funds")]
)
async def test_las_tarjetas_de_rechazo_se_rechazan_con_su_motivo(new_gateway, card, reason):
    result = await charge(new_gateway(), card)

    assert not result.approved
    assert result.status == "declined"
    assert result.reference is None
    assert result.decline_reason == reason


async def test_una_tarjeta_desconocida_se_rechaza(new_gateway):
    result = await charge(new_gateway(), "5555555555554444")
    assert result.status == "declined"
    assert result.decline_reason == "card_declined"


async def test_la_misma_clave_no_cobra_dos_veces(new_gateway):
    gateway = new_gateway()
    first = await charge(gateway, APPROVED, "compra-1")
    # Aunque cambie la tarjeta, con la misma clave devuelve el primer resultado
    again = await charge(gateway, "4000000000000002", "compra-1")
    assert again == first


async def test_devolver_un_cobro_lo_deja_devuelto(new_gateway):
    gateway = new_gateway()
    result = await charge(gateway, APPROVED, "compra-1")

    await gateway.refund(result.reference)

    found = await gateway.find_charge("compra-1")
    assert found.status == "refunded"
    assert found.reference == result.reference


async def test_devolver_un_cobro_que_no_existe_falla(new_gateway):
    with pytest.raises(PaymentGatewayError):
        await new_gateway().refund("sim_no_existe")


async def test_find_charge_sin_cobro_devuelve_none(new_gateway):
    assert await new_gateway().find_charge("nunca-cobrada") is None


async def test_el_token_no_tiene_el_numero_de_tarjeta_y_se_puede_volver_a_cobrar(new_gateway):
    token = await new_gateway().tokenize(APPROVED)
    assert "4242" not in token

    # Otra instancia (como después de un reinicio) cobra el mismo token: es lo que hace una renovación
    first = await new_gateway().charge(amount_cents=999, currency="USD", payment_method=token, idempotency_key="p1")
    second = await new_gateway().charge(amount_cents=999, currency="USD", payment_method=token, idempotency_key="p2")
    assert first.approved and second.approved
    assert first.reference != second.reference


async def test_un_token_ajeno_se_rechaza(new_gateway):
    result = await new_gateway().charge(
        amount_cents=999, currency="USD", payment_method="pm_otra_pasarela", idempotency_key="p1"
    )
    assert (result.status, result.decline_reason) == ("declined", "card_declined")


async def test_el_numero_de_tarjeta_no_queda_en_el_resultado(new_gateway):
    result = await charge(new_gateway(), APPROVED)
    assert "4242" not in repr(result)
    assert "4242" not in (result.reference or "")


async def test_los_cobros_sobreviven_a_un_reinicio(new_gateway):
    # Antes vivían en memoria: después de un deploy la conciliación daba por no cobrada una compra cobrada
    result = await charge(new_gateway(), APPROVED, "compra-1")

    assert await new_gateway().find_charge("compra-1") == result


async def test_si_la_base_falla_es_un_error_de_pasarela():
    def broken_sessions():
        raise SQLAlchemyError("la base no responde")

    with pytest.raises(PaymentGatewayError):
        await charge(SimulatedPaymentGateway(broken_sessions), APPROVED)
