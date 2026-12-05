# ADR-004: Pasarela de pago simulada tras una interfaz

- **Estado:** Aceptado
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
- La simulada guarda los cobros en memoria: si el servicio se reinicia los olvida y la conciliación da por no
  cobradas las compras a medias.
- Por eso la conciliación corre dentro del proceso de la API ([ADR-009](ADR-009-saga-de-compra-de-puntos.md)).
