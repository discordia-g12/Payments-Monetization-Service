# ADR-001: SQLAlchemy async, Alembic y tests contra PostgreSQL

- **Estado:** Aceptado
- **Fecha:** 24/11/2026

## Contexto

Payments era un esqueleto sin persistencia. Cada servicio tiene su base en el RDS compartido (PostgreSQL 18), y
lo que mueve puntos depende de bloqueos de filas, `CHECK` e índices parciales.

## Decisión

- SQLAlchemy 2 async con asyncpg, como Auth-User y Server-Roles. El servicio y Alembic imponen el driver
  `postgresql+asyncpg` sobre lo que diga `DATABASE_URL`.
- Alembic async. La imagen corre `alembic upgrade head` antes de arrancar.
- Los `CHECK` y los índices parciales se escriben a mano en las migraciones. El CI corre `alembic check`.
- Los tests corren contra un PostgreSQL real, en CI y en Docker, con una base aparte de la de desarrollo.

## Alternativas descartadas

- **SQLite en los tests**, como Auth-User: no tiene `FOR UPDATE` ni índices parciales, y los `CHECK` se
  comportan distinto.

## Consecuencias

- Una migración rota deja el contenedor sin quedar sano y el deploy vuelve al tag anterior.
- Un compose que todavía diga `postgresql+psycopg2://` funciona igual.
- Los tests de negocio necesitan Docker o un PostgreSQL; sin `DATABASE_URL` se saltean.
