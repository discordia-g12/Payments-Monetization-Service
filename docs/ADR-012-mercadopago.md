# ADR-012: Mercado Pago: Checkout Pro para puntos y suscripciones para Premium

- **Estado:** Aceptado
- **Fecha:** 06/12/2026
- **Reemplaza en parte a:** [ADR-004](ADR-004-pasarela-de-pago-simulada.md) (la simulada queda para los tests)
- **Decisión general:** [ADR 0018 del orquestador](https://github.com/discordia-g12/discordia-orchestrator/blob/develop/docs/adr/0018-pagos-con-mercado-pago.md)
  (flujo entre servicios, ruta pública en Kong y clientes). Acá, lo interno de Payments

## Contexto

Hasta acá se cobraba con la pasarela simulada (ADR-004): el usuario escribía una tarjeta de prueba y el cobro se
resolvía en el pedido. Queremos que el pago pase por Mercado Pago, con dinero en cuenta o un medio de MP, sin
formulario de tarjeta en Discordia. ADR-004 ya avisaba que una pasarela que confirma por webhook necesita su ADR:
el cobro deja de ser parte del pedido.

## Decisión

- **Usuarios de prueba.** Un vendedor y un comprador de prueba de MP. Se usa el Access Token de producción del
  vendedor de prueba (`APP_USR-...`): no mueve dinero real.
- **Puntos → Checkout Pro.** Una preferencia por pago, con `external_reference` = id del pago, `back_urls` a la
  web (`/?payment=<id>`), `auto_return=approved` y vencimiento a la hora (`PENDING_TIMEOUT`).
- **Premium → suscripción de MP** (`/preapproval`, sin plan). MP cobra cada mes (o cada 12) y avisa por webhook.
  El alta se aplica cuando la suscripción queda `authorized`; cada cobro aprobado siguiente
  (`subscription_authorized_payment`) es una renovación. `renew_due_subscriptions` no toca estas suscripciones.
- **El POST no cobra.** Deja el pago `pending` y responde `202` con `checkout_url`. El pago se confirma por tres
  vías que terminan en el paso 3 de la saga (ADR-010): el webhook, la consulta de la web al volver
  (`GET /api/v1/payments/{id}`, que le pregunta a MP si sigue pendiente) y la conciliación (`checkout.reconcile`,
  cada minuto). El estado sale siempre de la API de MP, nunca del cuerpo del webhook. Repetir cualquiera no hace
  nada: lo frena el estado del pago.
- **Webhook público.** Kong lo deja pasar sin token (ruta `payments-mp-webhook`, sin headers de identidad y con
  límite por IP). Payments verifica la firma `x-signature` (HMAC-SHA256 con `MP_WEBHOOK_SECRET`); sin clave
  configurada rechaza todos. Si aplicar falla responde 200 igual: MP no reintenta en loop y lo termina la
  conciliación.
- **Sin SDK y sin columnas nuevas.** La API va con `httpx`. El id del cobro de MP queda en
  `payments.payment_reference` y la suscripción de MP en `payment_method` (`mp_preapproval_<id>`, como el token de
  la simulada): es lo que se usa para renovar o cancelar. Los pagos de Checkout Pro llevan `mp_checkout`.
- **Moneda.** El catálogo sigue en USD y MP Argentina cobra en ARS: se convierte con `MP_ARS_PER_USD` (fija).
- La simulada sigue (`PAYMENT_GATEWAY=simulated`, el default de la app): los tests y el CI no dependen de MP.

## Consecuencias

- Un cobro rechazado deja el pago `failed`. Si el comprador después paga en el mismo checkout, ese cobro llega a
  un pago cerrado y la saga lo devuelve (la compensación de ADR-010). Si paga dos veces el mismo pago, el segundo
  cobro se devuelve.
- El primer cobro de una suscripción no renueva: se renueva solo en la segunda mitad del período. Si MP cobra con
  más de medio período de atraso, ese cobro no renueva (shortcut en `premium.apply_authorized_payment`).
- Cancelar Premium cancela también la suscripción en MP; si MP no responde, no se cancela nada (503).
- La web ya no pide tarjeta: con `simulated` solo se compra por la API.
- `payer_email` tiene que ser el mail de la cuenta que autoriza la suscripción (en pruebas, el comprador de
  prueba); si no, MP la rechaza.
- Es la primera ruta pública que mueve plata: la protegen la firma y la consulta a MP, no Kong.

## Alternativas descartadas

- **SDK de Mercado Pago:** cuatro endpoints no lo justifican, y `httpx` ya está (y se prueba con `MockTransport`).
- **Premium con Checkout Pro y renovación nuestra:** MP no guarda la tarjeta para cobrarla después sin una
  integración de tarjetas (Checkout API), que vuelve a poner el formulario en Discordia.
- **Columnas `gateway_reference` y `mp_preapproval_id`:** duplicaban `payment_reference` y `payment_method`.
- **Pasar el catálogo a ARS:** cambia lo que muestran la web y los eventos; la cotización fija alcanza para pruebas.
