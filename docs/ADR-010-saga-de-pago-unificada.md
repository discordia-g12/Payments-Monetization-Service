# ADR-010: Una sola saga de pago para todo lo que se cobra

- **Estado:** Aceptado
- **Fecha:** 06/12/2026
- **Reemplaza a:** [ADR-009](ADR-009-saga-de-compra-de-puntos.md)
- **Actualizado por:** [ADR-012](ADR-012-mercadopago.md): con Mercado Pago el paso 2 (cobrar) lo hace el comprador
  en MP y el paso 3 corre cuando MP lo confirma (webhook, consulta o conciliación)

## Contexto

La saga de [ADR-009](ADR-009-saga-de-compra-de-puntos.md) era solo de la compra de puntos. Premium también
cobra (el alta y cada renovación), con los mismos riesgos: el cobro es externo y no entra en la transacción.
Copiar la saga por producto duplica la compensación y la conciliación, que es donde estaban los errores:

- Si la conciliación cerraba la compra mientras el cobro seguía en curso, la respuesta era 201 sin acreditar.
- Si el commit del paso 3 se guardaba pero fallaba su confirmación, se devolvía el cobro igual y el usuario se
  quedaba con los puntos y la plata.

## Decisión

Una saga de pago genérica (`app/services/payment_saga.py`), con su estado en la tabla `payments` (antes
`point_purchases`), que tiene un `kind` por tipo de pago:

1. Registrar el pago en `pending` y confirmar.
2. Cobrar con el id del pago como clave de idempotencia. Rechazado: `failed`. Sin respuesta: queda `pending`.
3. En una transacción: el efecto del tipo (acreditar puntos...), el pago `completed` y los eventos.
4. Si el cobro salió pero el pago no quedó `completed`, compensar: bloquear el pago y releerlo. Si está
   `completed`, no se devuelve nada; si está `pending` o `failed`, se devuelve el cobro y queda `refunded`. Si
   no se puede leer o la devolución falla, queda para la conciliación.

Toda respuesta sale del estado final del pago: un pago que no está `completed` nunca responde como exitoso.

Cada tipo aporta solo su efecto (`_effect`). La conciliación es la misma para todos: cada minuto toma los pagos
`pending` de más de 5 minutos y consulta a la pasarela.

La pasarela simulada guarda sus cobros en la base ([ADR-004](ADR-004-pasarela-de-pago-simulada.md)): la
conciliación los encuentra después de un reinicio.

## Alternativas descartadas

- **Una saga por producto:** cada una repite la compensación y la conciliación, y cada arreglo hay que hacerlo
  en todas.
- **Una tabla de pagos por producto:** la conciliación tendría que recorrer varias tablas.
- **No compensar y dejar todo a la conciliación:** el usuario recibe lo que pagó sin devolución, pero la
  compensación ya es parte de la saga y con la relectura deja de devolver cobros aplicados.
- **Saga en el boost:** no cobra nada externo; una transacción local alcanza (sigue igual).

## Consecuencias

- Premium usa la saga con dos tipos más ([ADR-011](ADR-011-plan-premium.md)).
- Un producto nuevo que cobra es un `kind`, sus columnas en `payments` (o una tabla propia que apunte al pago) y
  un efecto.
- La compensación bloquea el pago mientras devuelve el cobro: la conciliación no lo puede aplicar en el medio.
- Un pago que la conciliación cerró como `failed` y cuyo cobro aprobado después no se pudo devolver no se vuelve
  a mirar solo: queda en el log. Pasa solo si un cobro tarda más de 5 minutos y además falla la devolución.
- Los eventos `payment.*` llevan `payment_id`, `kind` y `product_id` (no hay consumidores todavía).
