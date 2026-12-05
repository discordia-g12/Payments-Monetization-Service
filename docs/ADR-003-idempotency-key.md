# ADR-003: `Idempotency-Key` en lo que cobra o gasta puntos

- **Estado:** Aceptado
- **Fecha:** 24/11/2026

## Contexto

Un reintento de red al comprar o boostear no puede cobrar ni gastar dos veces.

## Decisión

- Comprar y boostear exigen el header `Idempotency-Key`, que el cliente genera por intento. La clave es por
  usuario.
- En una compra la clave vive en la propia fila de `point_purchases` ([ADR-009](ADR-009-saga-de-compra-de-puntos.md)).
  Para boostear se guarda en `idempotency_records` con un hash del pedido.
- Misma clave y pedido: se devuelve el resultado anterior. Misma clave con otro pedido: `422`.
- Mientras el primero sigue en curso: una compra responde `409`; un boost espera y recibe la misma respuesta.
- Al boostear solo se guardan las respuestas exitosas, así un reintento después de comprar puntos se ejecuta.
- Los registros de `idempotency_records` vencen a las 24 h.

## Alternativas descartadas

> Pendiente: completar.

## Consecuencias

- Reintentar es seguro.
- Todo cliente tiene que generar y conservar la clave entre reintentos.
- Hay dos mecanismos distintos: la fila de la compra y la tabla genérica.
