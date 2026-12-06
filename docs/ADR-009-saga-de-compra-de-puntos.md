# ADR-009: Saga de compra de puntos y conciliación

- **Estado:** Reemplazado por [ADR-010](ADR-010-saga-de-pago-unificada.md)
- **Fecha:** 24/11/2026

## Contexto

El cobro es externo y no entra en la transacción de la base. Si se aprueba y después falla la escritura, el
usuario paga y no recibe los puntos.

## Decisión

Una saga chica dentro de Payments, con su estado en `point_purchases`:

1. Registrar la compra en `pending` y confirmar.
2. Cobrar, con el id de la compra como clave de idempotencia. Rechazado: `failed`. Sin respuesta: queda
   `pending`.
3. Acreditar puntos, movimiento, estado `completed` y eventos en una sola transacción.
4. Si el paso 3 falla, devolver el cobro y marcar `refunded`. Si la devolución falla, queda `pending`.

Cada minuto, una conciliación toma las compras `pending` de más de 5 minutos y consulta a la pasarela: aprobado
se acredita, devuelto queda `refunded`, rechazado o inexistente queda `failed`. Corre en el proceso de la API
porque la pasarela simulada guarda los cobros en memoria ([ADR-004](ADR-004-pasarela-de-pago-simulada.md)).

## Alternativas descartadas

- **Cobrar y acreditar sin registrar antes la compra:** una caída en el medio no deja rastro del cobro.
- **Saga en todas las operaciones** (boostear, beneficios): agrega estados y compensaciones a lo que una
  transacción local ya resuelve.

## Consecuencias

- Un cobro no se pierde ante una falla de escritura, y acreditar es idempotente.
- Una compra puede quedar pendiente unos minutos (`503 payment_pending`).
- Con una pasarela real la conciliación puede pasar a un worker propio.
