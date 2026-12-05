# ADR-006: Eventos por outbox, publicados por un worker propio

- **Estado:** Aceptado
- **Fecha:** 24/11/2026

## Contexto

Los eventos entre servicios van por RabbitMQ con Transactional Outbox. El nodo infra tiene 1 GB de memoria y los
límites de sus contenedores ya sumaban ese total.

## Decisión

- El evento se guarda en `outbox_events` en la misma transacción que el cambio y se publica en el exchange
  `payments.events` (topic, durable), con el tipo de evento como routing key.
- Entrega al menos una vez: se marca publicado cuando RabbitMQ lo confirma. El consumidor deduplica por
  `message_id`.
- En orden de creación: si una publicación falla, la tanda se corta. Se toma con `FOR UPDATE SKIP LOCKED`.
- El publicador corre en su propio contenedor, con la misma imagen que la API, como en Auth-User y Server-Roles.
  Sin `DATABASE_URL` o `RABBITMQ_URL` no arranca.

## Alternativas descartadas

- **Publicar desde el proceso de la API**, para no sumar un contenedor: un límite de memoria es un tope, no el
  consumo. Medido el 26/11/2026, el nodo tenía 264 MB disponibles y el worker usa unos 50 a 70 MB.

## Consecuencias

- La API y la publicación se caen y se reinician por separado.
- Los consumidores tienen que tolerar duplicados.
- El nodo infra queda ajustado de memoria.
