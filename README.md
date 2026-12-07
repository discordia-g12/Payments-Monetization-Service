# Payments-Monetization-Service

Servicio de monetización de Discordia: billetera de puntos, compra de paquetes (con Mercado Pago o la pasarela
simulada), plan Premium y boosts de servidor con sus niveles. Cómo encaja con el resto:
[arquitectura del sistema](https://github.com/discordia-g12/discordia-orchestrator/blob/develop/docs/ARQUITECTURA.md).

## Stack

- **Lenguaje y framework:** Python 3.12, FastAPI (uvicorn).
- **Base de datos:** PostgreSQL, con SQLAlchemy 2 async (asyncpg) y Alembic.
- **Mensajería:** RabbitMQ (aio-pika), con Transactional Outbox.

```text
app/
├── main.py       app de FastAPI, health checks y jobs de fondo (conciliación, renovaciones, vencimientos)
├── api/          routers de /api/v1 y dependencias (usuario, Idempotency-Key)
├── services/     saga de pago, compra de puntos, Premium, boosts, niveles, catálogo y pasarela simulada
├── repositories/ consultas y bloqueos
├── models/, schemas/, db/, core/
├── clients/      cliente HTTP de Server-Roles
└── workers/      publicador del outbox
alembic/          migraciones
tests/
```

## Requisitos

- Docker con Compose. Alcanza para levantar la API, la base y los tests.
- Opcional, para trabajar desde el host: Python 3.12.
- Solo para boostear y ver niveles: [Server-Roles](https://github.com/discordia-g12/Server-Roles-Core-Service)
  (sin él responden `503`). Para publicar eventos: RabbitMQ. El `docker-compose.yml` de este repo no levanta
  ninguno de los dos; el sistema completo se levanta con
  [discordia-orchestrator](https://github.com/discordia-g12/discordia-orchestrator)
  (`deploy/docker-compose.yml`, profile `local`).

## Correr en local

```bash
git clone https://github.com/discordia-g12/Payments-Monetization-Service.git
cd Payments-Monetization-Service
docker compose up -d --build          # API en :8003 (migra al arrancar) y PostgreSQL en :5435
curl localhost:8003/readyz            # {"status":"ready"}
docker compose logs -f payments_api
docker compose down                   # con -v también borra los datos
```

El repo se monta en el contenedor y la API recarga al editar. Si cambian `requirements*.txt`, agregar `--build`.

Desde el host, con la base en Docker:

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
docker compose up -d payments_db
export DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5435/payments_db
alembic upgrade head
uvicorn app.main:app --reload --port 8003
```

Publicador del outbox (necesita `DATABASE_URL` y un RabbitMQ): `python -m app.workers.outbox_publisher`.

### Migraciones

```bash
alembic upgrade head                                     # aplicar
alembic revision --autogenerate -m "describe el cambio"  # crear una (revisar el archivo generado)
alembic downgrade -1                                     # deshacer la última
alembic check                                            # ¿los modelos coinciden con la base migrada?
```

Autogenerate no detecta los `CHECK` ni los índices parciales: se escriben a mano en la migración, con la
convención de nombres de `app/db/base.py`.

## Configuración

El servicio no lee `.env`: las variables van exportadas o en el compose.

| Variable | Default | Descripción |
|---|---|---|
| `DATABASE_URL` | — | URL de SQLAlchemy a PostgreSQL. Cualquier driver: siempre se usa asyncpg. Sin ella, `/readyz` responde `503` |
| `SERVER_ROLES_URL` | — | Base de Server-Roles, para verificar membresía. Sin ella, boostear y ver niveles responden `503` |
| `SERVER_ROLES_TIMEOUT_SECONDS` | `2.0` | Timeout de esa consulta |
| `RABBITMQ_URL` | — | Solo el publicador del outbox (`amqp://usuario:clave@host:5672/`). Sin ella no arranca |
| `RABBITMQ_EXCHANGE` | `payments.events` | Exchange (topic) donde publica |
| `OUTBOX_POLL_INTERVAL_SECONDS` | `2.0` | Cada cuánto busca eventos pendientes |
| `OUTBOX_BATCH_SIZE` | `50` | Eventos por tanda |
| `PAYMENT_GATEWAY` | `simulated` | `simulated` (tarjetas de prueba, ADR-004) o `mercadopago` (ADR-012). El compose del orquestador usa `mercadopago` |
| `MP_ACCESS_TOKEN` | — | Access Token del vendedor de prueba de Mercado Pago. Sin él, comprar con `mercadopago` responde `503` |
| `MP_WEBHOOK_SECRET` | — | Clave secreta de Webhooks del panel de MP. Sin ella, todo webhook responde `401` |
| `MP_ARS_PER_USD` | `1000` | Cotización para cobrar en ARS el catálogo en USD |
| `PUBLIC_API_URL` | — | URL pública de Kong, para la `notification_url` de las preferencias. Sin ella, solo llegan los webhooks del panel |
| `WEB_APP_URL` | `http://localhost:5173` | Adonde vuelve el comprador desde MP (`/?payment=<id>`) |
| `ENVIRONMENT`, `SERVICE_NAME` | `development`, `payments-service` | Definidas en `app/core/config.py`; hoy no se usan |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | `postgres`, `postgres`, `payments_db` | Solo el `docker-compose.yml` de este repo (base de desarrollo) |

## Tests

En Docker, contra un PostgreSQL 18 propio de los tests (en memoria, aparte de la base de desarrollo):

```bash
docker compose --profile test run --rm --build tests            # lo del CI: ruff, bandit, alembic check, pytest
docker compose --profile test run --rm tests pytest -v -k boost # un subconjunto
docker compose --profile test down
```

Desde el host:

```bash
ruff check .          # lint (pyproject.toml)
bandit -r app -ll     # análisis de seguridad
pytest -v             # sin DATABASE_URL se saltean los tests que usan la base
```

**Ojo:** los tests vacían las tablas y `tests/test_migrations.py` baja la base a cero. No exportar un
`DATABASE_URL` con datos que importen. No hay typecheck configurado.

## API

Swagger en `http://localhost:8003/docs` (contrato en `/openapi.json`).

| Método y ruta | Qué hace |
|---|---|
| `GET /livez`, `GET /readyz` | El proceso vive / la base responde |
| `GET /api/v1/points/packages` | Paquetes a la venta |
| `POST /api/v1/points/purchases` | Comprar un paquete. Exige `Idempotency-Key` |
| `GET /api/v1/points/wallet` | Saldo e historial (`?limit=&before=`) |
| `POST /api/v1/boosts/servers/{server_id}` | Boostear (500 puntos). Solo miembros; exige `Idempotency-Key` |
| `GET /api/v1/boosts/servers/{server_id}` | Nivel, beneficios y boosts que faltan. Solo miembros |
| `GET /api/v1/boosts/mine` | Mis boosts vigentes (`?server_id=`) |
| `DELETE /api/v1/boosts/{boost_id}` | Retirar un boost propio, sin reembolso |
| `GET /api/v1/payments/premium/plans` | Planes de Premium (mensual y anual) |
| `POST /api/v1/payments/premium/subscription` | Suscribirse (`plan`, `card_number`). Exige `Idempotency-Key` |
| `GET /api/v1/payments/premium/subscription` | Mi suscripción y si tengo Premium |
| `DELETE /api/v1/payments/premium/subscription` | Cancelar: no se renueva, sigue hasta el fin del período |
| `GET /api/v1/payments/premium/users/{user_id}` | Si un usuario tiene Premium y hasta cuándo (insignia) |

Las rutas de `/api/v1` necesitan el header `X-User-Id`, que en el sistema completo pone Kong al validar el token
(sin él, `401`). Los errores son `application/problem+json`, con un `code` estable en los de negocio y
validación.

Con `PAYMENT_GATEWAY=mercadopago` (ADR-012) comprar responde `202` con `checkout_url` y el resultado se consulta
en `GET /api/v1/payments/{payment_id}`; Premium pide `payer_email` en vez de `card_number`. El webhook es
`POST /api/v1/payments/webhooks/mercadopago`. Los tests no llaman a MP (`httpx.MockTransport`).

Con la pasarela simulada (el default), tarjetas de prueba: `4242 4242 4242 4242` (aprobada), `4000 0000 0000
0002` (`card_declined`) y `4000 0000 0000 9995` (`insufficient_funds`). Cualquier otra se rechaza. Con el compose
de este repo:

```bash
curl -s -X POST localhost:8003/api/v1/points/purchases \
  -H 'X-User-Id: u1' -H "Idempotency-Key: $(uuidgen)" -H 'Content-Type: application/json' \
  -d '{"package_id": "points_500", "card_number": "4242 4242 4242 4242"}'
curl -s localhost:8003/api/v1/points/wallet -H 'X-User-Id: u1'
```

### Eventos

No consume ninguno. Publica en el exchange `payments.events` (topic); la routing key es el tipo de evento:

| Evento | Cuándo |
|---|---|
| `payment.completed`, `payment.failed`, `payment.refunded` | Pago aplicado, rechazado (o nunca cobrado) o devuelto. Llevan `kind` |
| `premium.activated`, `premium.renewed` | Alta o renovación de Premium, con `premium_until` (hasta cuándo vale) |
| `points.purchased` | Se acreditaron puntos |
| `server.boosted`, `server.boost_removed` | Se dio o retiró un boost |
| `server.boost_level_changed` | El servidor subió o bajó de nivel. Lo consume Server-Roles |

## Modelo de datos

Los usuarios son el id de `X-User-Id` y los servidores, el id de Server-Roles. No hay claves foráneas a otros
servicios.

| Tabla | Qué guarda |
|---|---|
| `wallets` | Saldo de puntos por usuario (nunca negativo) |
| `point_transactions` | Historial de movimientos, solo de agregar |
| `payments` | Cada pago (`kind`: `points`, `premium`, `premium_renewal`) y el estado de su saga |
| `simulated_charges` | Cobros de la pasarela simulada (hacen de la base de la pasarela) |
| `server_boosts` | Un registro por boost; retirarlo pone `removed_at` |
| `server_boost_counters` | Boosts vigentes y nivel (0 a 3) por servidor |
| `idempotency_records` | Respuestas guardadas por `Idempotency-Key` al boostear |
| `outbox_events` | Eventos pendientes de publicar |
| `subscriptions` | Plan Premium: una viva por usuario, con su período y el token de la tarjeta |

## Deploy

[CI](.github/workflows/ci.yml), en push y PR a `main` y `develop`: ruff, bandit, `alembic upgrade head` +
`alembic check` y pytest. En push publica la imagen en `ghcr.io/discordia-g12/payments-service`. En push a `main`
la despliega en el nodo **infra** con el
[workflow del orquestador](https://github.com/discordia-g12/discordia-orchestrator/blob/main/.github/workflows/deploy.yml);
la imagen migra al arrancar y, si no queda sana, se vuelve a la anterior.

## Documentación

| ADR | Decisión |
|---|---|
| [001](docs/ADR-001-sqlalchemy-async-y-alembic.md) | SQLAlchemy async, Alembic y tests contra PostgreSQL |
| [002](docs/ADR-002-billetera-con-saldo-e-historial.md) | Billetera con saldo e historial, y bloqueo de filas |
| [003](docs/ADR-003-idempotency-key.md) | `Idempotency-Key` en lo que cobra o gasta |
| [004](docs/ADR-004-pasarela-de-pago-simulada.md) | Pasarela de pago simulada tras una interfaz |
| [005](docs/ADR-005-reglas-de-puntos-y-boosts.md) | Catálogo, costo del boost y niveles (reglas de producto) |
| [006](docs/ADR-006-outbox-con-worker-propio.md) | Eventos por outbox, publicados por un worker propio |
| [007](docs/ADR-007-membresia-por-http-a-server-roles.md) | Membresía consultada por HTTP a Server-Roles |
| [008](docs/ADR-008-beneficios-aplicados-por-cada-servicio.md) | Cada servicio aplica sus beneficios de boost |
| [009](docs/ADR-009-saga-de-compra-de-puntos.md) | Saga de compra y conciliación (reemplazado por 010) |
| [010](docs/ADR-010-saga-de-pago-unificada.md) | Una sola saga de pago para todo lo que se cobra |
| [011](docs/ADR-011-plan-premium.md) | Plan Premium: suscripción, renovación y beneficios |
| [012](docs/ADR-012-mercadopago.md) | Mercado Pago: Checkout Pro para puntos y suscripciones para Premium |
