# ADR-002: Billetera con saldo e historial, y bloqueo de filas

- **Estado:** Aceptado
- **Fecha:** 24/11/2026

## Contexto

Los puntos se compran con dinero y se gastan en boosts. Dos operaciones simultáneas no pueden dejar el saldo
negativo ni detectar dos veces que un servidor cruzó un umbral de nivel.

## Decisión

- `wallets` guarda el saldo, con `CHECK (balance >= 0)`. `point_transactions` es un libro que solo se agrega,
  con el saldo que quedó en cada fila. Saldo y movimiento se escriben en la misma transacción.
- Una compra rechazada no mueve puntos: queda en `point_purchases`, no en el historial.
- Todo lo que mueve puntos bloquea la billetera con `SELECT ... FOR UPDATE`.
- `server_boost_counters` tiene una fila por servidor (boosts vigentes y nivel), que se bloquea al boostear o
  retirar.
- Cuando hacen falta las dos filas, el orden es billetera y después contador, para evitar deadlocks.
- Aislamiento `READ COMMITTED`, el default de PostgreSQL.

## Alternativas descartadas

- **Calcular el saldo sumando el historial:** no hay fila que bloquear; obliga a `SERIALIZABLE` o a advisory
  locks.
- **Bloqueo optimista** (columna `version` y reintento): obliga a reintentar en el código. `FOR UPDATE` es más
  simple y la espera es corta.
- **Advisory locks por servidor** en vez del contador: no dejan una fila para leer el nivel sin contar boosts.
- **`SERIALIZABLE`:** obliga a reintentar por errores de serialización.

## Consecuencias

- El historial se muestra sin recalcular saldos y el nivel se lee sin contar boosts.
- El saldo y el contador están duplicados respecto del historial: solo son correctos si toda escritura pasa por
  la misma transacción.
- Las operaciones de un mismo usuario o servidor se serializan.
