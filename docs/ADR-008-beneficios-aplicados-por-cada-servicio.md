# ADR-008: Cada servicio aplica sus beneficios de boost

- **Estado:** Aceptado
- **Fecha:** 24/11/2026

## Contexto

Cada nivel desbloquea beneficios para todos los miembros (emojis, ícono animado, banner, adjuntos de 25 MB,
invitación propia, insignia), sobre recursos que pertenecen a otros servicios.

## Decisión

- Payments decide el nivel y publica `server.boost_level_changed`.
- Server-Roles lo consume, guarda el nivel en el servidor y lo devuelve en sus respuestas.
- Cada dueño aplica lo suyo: Server-Roles los emojis, el ícono, el banner y la invitación propia; Chat-Engine el
  límite de adjuntos, leyendo el nivel de la consulta de acceso al canal que ya hacía; los clientes, la insignia.
- Al bajar de nivel no se borra lo ya cargado, pero no se puede cambiar ni agregar. La invitación propia se
  libera.

## Alternativas descartadas

- **Beneficios consultados a Payments en cada operación:** cada subida de banner o adjunto dependería de que
  Payments responda.

## Consecuencias

- Los clientes ven el nivel sin llamar a Payments y los beneficios no dependen de que esté arriba.
- El nivel llega con demora (consistencia eventual) y el consumidor tiene que ignorar eventos viejos.
- Los ids de beneficio (`emoji_slots_20`, `attachments_25mb`, etc.) son un contrato entre servicios.
- Premium sigue el mismo modelo con su propio evento ([ADR-011](ADR-011-plan-premium.md)). El límite de adjuntos
  con Premium queda pendiente hasta que Chat-Engine lo consuma.
