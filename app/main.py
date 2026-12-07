import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response, status
from sqlalchemy import text

from app.api.deps import get_mercadopago, get_payment_gateway
from app.api.v1 import boosts, payments, points, premium
from app.core.config import get_settings
from app.core.errors import register_error_handlers
from app.db.session import DatabaseNotConfiguredError, get_engine, get_sessionmaker
from app.services import checkout
from app.services.payment_saga import reconcile_pending_payments
from app.services.premium import expire_ended_subscriptions, renew_due_subscriptions

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("payments")

READYZ_TIMEOUT_SECONDS = 3
RECONCILE_INTERVAL_SECONDS = 60


async def background_jobs_forever() -> None:
    """
    Cada minuto, en el proceso de la API: conciliación de pagos a medias (ADR-010; los de Mercado Pago, ADR-012),
    renovación de Premium y vencimiento de las suscripciones terminadas (ADR-011). Cada job falla por su cuenta.
    """
    jobs = {
        "pagos conciliados": lambda: reconcile_pending_payments(get_sessionmaker(), get_payment_gateway()),
        "pagos de Mercado Pago conciliados": _reconcile_mercadopago,
        "suscripciones renovadas": lambda: renew_due_subscriptions(get_sessionmaker(), get_payment_gateway()),
        "suscripciones vencidas": lambda: expire_ended_subscriptions(get_sessionmaker()),
    }
    while True:
        await asyncio.sleep(RECONCILE_INTERVAL_SECONDS)
        for name, job in jobs.items():
            try:
                if count := await job():
                    logger.info("%s: %s", name, count)
            except Exception:
                logger.exception("Falló el job de %s; se reintenta en %ss", name, RECONCILE_INTERVAL_SECONDS)


async def _reconcile_mercadopago() -> int:
    mp = get_mercadopago()
    return await checkout.reconcile(get_sessionmaker(), mp) if mp else 0


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """
    Tarea de fondo del proceso: conciliación, renovaciones y vencimientos. El publicador del outbox NO corre
    acá: es su propio contenedor (`python -m app.workers.outbox_publisher`, ADR-006), como en Auth y
    Server-Roles.
    """
    task = asyncio.create_task(background_jobs_forever()) if get_settings().database_url else None
    yield
    if task:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


app = FastAPI(title="Payments & Monetization Service", lifespan=lifespan)
register_error_handlers(app)
app.include_router(points.router)
app.include_router(boosts.router)
app.include_router(premium.router)
app.include_router(payments.router)


@app.get("/")
def read_root():
    return {"message": "Welcome to Payments & Monetization Service"}


@app.get("/livez", tags=["Health"])
def livez():
    return {"status": "alive"}


@app.get("/readyz", tags=["Health"])
async def readyz(response: Response):
    try:
        engine = get_engine()
    except DatabaseNotConfiguredError as exc:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "not ready", "error": str(exc)}
    try:
        async with asyncio.timeout(READYZ_TIMEOUT_SECONDS):
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        return {"status": "ready"}
    except Exception as exc:
        # El detalle va al log, no a la respuesta (puede tener el host de la base)
        logger.warning("readyz: la base no responde: %s", exc)
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "not ready", "error": "database unreachable"}
