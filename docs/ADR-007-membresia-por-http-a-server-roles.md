# ADR-007: Membresía consultada por HTTP a Server-Roles

- **Estado:** Aceptado
- **Fecha:** 24/11/2026

## Contexto

Solo los miembros de un servidor pueden boostearlo o ver sus niveles. La membresía es de Server-Roles, que corre
en el nodo edge; Payments corre en infra.

## Decisión

Payments consulta `GET /internal/servers/{id}/member-ids` en Server-Roles, como Chat y Notification, con timeout
de 2 s. Si Server-Roles no responde, devuelve `503`: nunca se deja pasar sin verificar.

## Alternativas descartadas

- **Copia local por eventos** (`member.*`): evita la regla de red, pero duplica datos y la copia puede estar
  atrasada justo cuando alguien entra y boostea.

## Consecuencias

- Si Server-Roles está caído no se puede boostear. Comprar puntos no depende de nadie.
- Requiere abrir el puerto 8002 de edge al nodo infra (`infra/terraform/security.tf` del orquestador).
