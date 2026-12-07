# ADR-011: Plan Premium: suscripción, renovación y beneficios

- **Estado:** Aceptado
- **Fecha:** 07/12/2026

## Contexto

Premium es una tarifa periódica (mensual o anual) que da beneficios personales mientras está activo: adjuntos de
50 MB, emojis animados, emojis de cualquier servidor del que sea miembro e insignia. Cancelar no corta los
beneficios: duran hasta la fecha ya paga. Los beneficios se aplican en otros servicios (Chat-Engine,
Server-Roles, los clientes), como los de boost ([ADR-008](ADR-008-beneficios-aplicados-por-cada-servicio.md)).

## Decisión

- **Cobro:** el alta y cada renovación son pagos de la saga de pago
  ([ADR-010](ADR-010-saga-de-pago-unificada.md)), de tipo `premium` y `premium_renewal`. Su efecto crea la
  suscripción o corre su período. Si el efecto no se puede aplicar (dos altas a la vez, una renovación de una
  suscripción que se canceló mientras se cobraba), la saga devuelve el cobro.
- **Tarjeta guardada:** para renovar sin pedir la tarjeta, la pasarela la convierte en un token
  (`payment_method`), que es lo que se guarda y se cobra. La tarjeta nunca se guarda.
- **Vigencia:** Premium vale mientras `current_period_end` no pasó, sea cual sea el estado. Cancelar pasa la
  suscripción a `canceled` y solo evita la próxima renovación.
- **Una sola viva por usuario** (`active`, `past_due` o `canceled`), garantizado por un índice único. No se
  puede suscribir de nuevo hasta que termine el período actual.
- **Jobs**, cada minuto con la conciliación: renueva las `active` que vencen dentro de una hora (el período
  nuevo empieza donde terminaba el anterior, sin hueco), con la suscripción y el fin del período como clave de
  idempotencia. Rechazada: `past_due`, vale hasta el fin del período y no se reintenta. Vence (`expired`) las
  `canceled` y `past_due` cuyo período terminó.
- **Eventos:** `premium.activated` y `premium.renewed`, con `premium_until`. Cada consumidor guarda el mayor
  `premium_until` que vio y da Premium mientras no pasó: no hace falta un evento de cancelación ni de
  vencimiento, y los eventos viejos o repetidos no hacen daño.
- **Insignia:** `GET /api/v1/payments/premium/users/{user_id}` dice si un usuario tiene Premium y hasta cuándo.
- **Rutas bajo `/api/v1/payments/premium`:** Kong ya enruta ese prefijo a Payments, con el límite de escritura
  en POST y DELETE.

## Alternativas descartadas

- **Eventos de alta, cancelación y vencimiento con un flag `is_premium`:** el consumidor tiene que ordenarlos y
  un evento perdido deja el flag mal para siempre. Con `premium_until` el dato vence solo.
- **Cobrar la renovación justo al vencer:** entre el vencimiento y el evento de renovación los demás servicios
  ven al usuario sin Premium.
- **Reintentar las renovaciones rechazadas:** suma estados y un calendario de reintentos que ninguna historia
  pide.

## Consecuencias

- Una tarjeta rechazada en la renovación corta Premium al fin del período; para volver hay que suscribirse de
  nuevo.
- Los períodos son de 30 y 365 días fijos, no meses de calendario.
- Si la renovación queda pendiente más de una hora (la pasarela no responde), los consumidores ven a Premium
  vencido hasta que la conciliación la termine.
- Cada consumidor de los beneficios tiene que atar su cola a `premium.*` antes de que se publique el primer
  evento: RabbitMQ descarta lo que llega a un exchange sin colas.
