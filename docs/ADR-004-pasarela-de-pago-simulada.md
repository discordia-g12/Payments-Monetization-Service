# ADR-004: Pasarela de pago simulada tras una interfaz

- **Estado:** Reemplazado en parte por [ADR-012](ADR-012-mercadopago.md) (la simulada queda para tests y CI)
- **Fecha:** 24/11/2026

## Contexto

Comprar puntos requiere cobrar, y el proyecto no mueve dinero real.

## Decisión

El servicio cobra a través de la interfaz `PaymentGateway` (`charge`, `refund`, `find_charge`), con una sola
implementación simulada que decide según tarjetas de prueba como las del modo test de Stripe. Solo aprueba la de
éxito. El número de tarjeta no se guarda ni se loguea.

## Alternativas descartadas

- **Pasarela real ya (Mercado Pago o Stripe sandbox):** requiere cuentas y credenciales, y en Mercado Pago el
  pago se confirma por webhook, lo que suma un estado pendiente a todas las compras.

## Consecuencias

- Cambiar de pasarela es otra implementación de la interfaz. Una que confirme por webhook necesita otro ADR.
- La simulada guarda sus cobros en la tabla `simulated_charges`, en transacciones propias (no en las de la
  saga). Antes los guardaba en memoria: después de un reinicio la conciliación daba por no cobradas compras que
  sí se habían cobrado ([ADR-010](ADR-010-saga-de-pago-unificada.md)).
- Si la base falla, la simulada responde como una pasarela caída (`PaymentGatewayError`): no se sabe si cobró.
