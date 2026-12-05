# ADR-005: Catálogo de puntos, costo del boost y niveles

- **Estado:** Aceptado
- **Fecha:** 24/11/2026

> **A revisar:** son reglas de producto (consigna y valores elegidos por el grupo) más que una decisión de diseño.

## Contexto

La consigna pide comprar paquetes de puntos y gastarlos en boosts permanentes, retirables sin reembolso, con
niveles a los 5, 15 y 30 boosts que se pierden al quedar debajo. El costo del boost lo define el grupo.

## Decisión

- Paquetes fijos en código, con los precios que ya mostraba la web: 500 puntos (USD 4.99), 1.000 (USD 9.49),
  2.500 (USD 21.99) y 5.000 (USD 39.99). El cliente manda el id del paquete, nunca precio ni puntos.
- Un boost cuesta 500 puntos y cada uno guarda lo que costó.
- Un miembro puede dar varios. Solo quien lo dio puede retirarlo, aunque ya no sea miembro.
- El nivel (0 a 3) se recalcula en la misma transacción que boostea o retira, sin saga: no hay nada externo que
  compensar.

## Alternativas descartadas

> Pendiente: completar.

## Consecuencias

- El paquete más chico alcanza para un boost; llegar al nivel 3 cuesta 15.000 puntos entre todos.
- Cambiar precios o costo es un deploy; lo ya comprado o gastado conserva su valor.
