import asyncio
import os
from contextlib import asynccontextmanager

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api import (
    account,
    admin,
    alerts,
    assistant,
    buildings,
    compatibility,
    evidence_copilot,
    data_health,
    decision_os,
    discovery,
    energy,
    equipment,
    engineering,
    engineering_acceptance,
    fdd,
    gateways,
    gcc,
    health,
    ingest,
    jci,
    ml,
    modules,
    points,
    protocols,
    recommendations,
    refrigeration,
    reports,
    review,
    savings,
    semantic,
    spatial_core,
    sessions,
    site,
    telemetry,
)
from app.middleware.request_id import RequestIdMiddleware
from app.config import get_settings
from app.services.bms_auto_connect import run_bms_auto_connect
from app.services.connection_store import connection_store
from app.services.log_handler import install_log_handler, log_event
from app.services.pipeline import run_fdd_cycle, run_metasys_keepalive, run_ml_cycle, run_poll_cycle, run_prayer_sync, run_tariff_update
from app.services.pipeline_tracker import seed_demo_jobs
from app.services.telemetry_store import (
    TelemetryStoreUnavailableError,
    get_telemetry_store_status,
)


scheduler = AsyncIOScheduler()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    install_log_handler()
    await connection_store.load_metasys_from_supabase()
    if connection_store.has_saved_metasys() and not settings.demo_mode:
        asyncio.create_task(run_bms_auto_connect(merge=True))

    if settings.app_env.lower() in ("production", "prod") and not settings.ingest_api_key:
        log_event(
            "warning",
            "INGEST_API_KEY unset in production — ingest endpoint will reject requests",
            "مفتاح INGEST_API_KEY غير مُعد في الإنتاج",
        )

    telemetry_status = get_telemetry_store_status()
    if telemetry_status["required"] and telemetry_status["status"] == "not_configured":
        log_event(
            "error",
            f"Telemetry registry not configured: {telemetry_status.get('message')}",
            "سجل القياس الدائم غير مُعد — مطلوب SUPABASE_SERVICE_KEY",
        )
    elif telemetry_status["backend"] == "supabase":
        log_event("info", "Telemetry registry: durable Supabase backend", "سجل القياس: Supabase دائم")

    if settings.demo_mode:
        seed_demo_jobs()

    scheduler.add_job(
        run_poll_cycle,
        "interval",
        seconds=settings.poll_interval_seconds,
        id="poll_building_data",
    )
    scheduler.add_job(run_fdd_cycle, "interval", seconds=60, id="fdd_engine")
    scheduler.add_job(run_ml_cycle, "interval", minutes=5, id="ml_anomaly")
    scheduler.add_job(run_tariff_update, "interval", hours=1, id="dewa_tariff")
    scheduler.add_job(run_prayer_sync, "interval", hours=24, id="prayer_sync")
    scheduler.add_job(run_metasys_keepalive, "interval", minutes=10, id="metasys_keepalive")
    scheduler.start()

    log_event("info", "BuildOpt pipeline started", "تم تشغيل خط أنابيب BuildOpt")

    async def _bootstrap_pipeline() -> None:
        try:
            await run_poll_cycle()
            await run_fdd_cycle()
        except Exception as exc:
            log_event("error", f"Bootstrap pipeline failed: {exc}", "فشل تشغيل خط الأنابيب الأولي")

    asyncio.create_task(_bootstrap_pipeline())
    yield
    if scheduler.running:
        scheduler.shutdown(wait=False)


app = FastAPI(
    title="BuildOpt AI Backend",
    description="Smart building optimization API for GCC markets",
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(TelemetryStoreUnavailableError)
async def telemetry_store_unavailable_handler(_request, exc: TelemetryStoreUnavailableError):
    return JSONResponse(
        status_code=503,
        content={
            "detail": {
                "en": str(exc),
                "ar": "سجل القياس الدائم غير مُعد في الإنتاج",
                "telemetry_store": "not_configured",
            }
        },
    )


settings = get_settings()
app.add_middleware(RequestIdMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_origin_regex=r"https://.*\.(lovable\.app|lovableproject\.com)$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

api_prefix = "/api/v1"
app.include_router(health.router, prefix=api_prefix)
app.include_router(buildings.router, prefix=api_prefix)
app.include_router(compatibility.router, prefix=api_prefix)
app.include_router(decision_os.router, prefix=api_prefix)
app.include_router(evidence_copilot.router, prefix=api_prefix)
app.include_router(engineering_acceptance.router, prefix=api_prefix)
app.include_router(engineering.router, prefix=api_prefix)
app.include_router(energy.router, prefix=api_prefix)
app.include_router(spatial_core.router, prefix=api_prefix)
app.include_router(equipment.router, prefix=api_prefix)
app.include_router(alerts.router, prefix=api_prefix)
app.include_router(ml.router, prefix=api_prefix)
app.include_router(jci.router, prefix=api_prefix)
app.include_router(refrigeration.router, prefix=api_prefix)
app.include_router(gcc.router, prefix=api_prefix)
app.include_router(protocols.router, prefix=api_prefix)
app.include_router(ingest.router, prefix=api_prefix)
app.include_router(modules.router, prefix=api_prefix)
app.include_router(sessions.router, prefix=api_prefix)
app.include_router(site.router, prefix=api_prefix)
app.include_router(account.router, prefix=api_prefix)
app.include_router(admin.router, prefix=api_prefix)
app.include_router(data_health.router, prefix=api_prefix)
app.include_router(savings.router, prefix=api_prefix)
app.include_router(recommendations.router, prefix=api_prefix)
app.include_router(assistant.router, prefix=api_prefix)
app.include_router(telemetry.router, prefix=api_prefix)
app.include_router(gateways.router, prefix=api_prefix)
app.include_router(discovery.router, prefix=api_prefix)
app.include_router(points.router, prefix=api_prefix)
app.include_router(semantic.router, prefix=api_prefix)
app.include_router(fdd.router, prefix=api_prefix)
app.include_router(reports.router, prefix=api_prefix)
app.include_router(review.router, prefix=api_prefix)


@app.get("/")
async def root() -> dict:
    return {
        "service": "BuildOpt AI Backend",
        "docs": "/docs",
        "health": f"{api_prefix}/health",
        "demo_mode": settings.demo_mode,
    }


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("app.main:app", host="0.0.0.0", port=port, reload=settings.app_env == "development")
