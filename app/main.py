import asyncio
import logging
import os
from contextlib import asynccontextmanager

# Pin the main thread to the heavy CPUs first, so every thread started from
# here on (torch, executors) inherits that mask and the fast model keeps its own
# CPUs (SLOPTOTAL_FAST_RESERVED_CPUS, app/cpu_reservation.py).
from app import cpu_reservation

cpu_reservation.apply()

# Auto-detect hardware and configure before any model loading.
# Explicit env vars (e.g. for production) always override autoconfig.
from app.autoconfig import format_banner, get_device, run_autoconfig

_hw, _profile, _config = run_autoconfig()

import torch

torch.set_num_threads(int(os.getenv("SLOPTOTAL_TORCH_THREADS", "1")))
torch.set_num_interop_threads(1)

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import fast_first
from app.analyzer import (
    FAST_QUEUE,
    _max_fast,
    _max_full,
    _max_short,
    _max_snippet,
    get_engine_list,
    shutdown_analyzer,
    warm_fast_onnx,
)
from app.config import FIRST_PARTY_ORIGINS, STATIC_DIR, TEMPLATES_DIR
from app.database import (
    REPORT_RETENTION_DAYS,
    check_database_health,
    init_database,
    purge_expired_reports,
    purge_invalid_cached_reports,
)
from app.direct_quota import DirectQuotaMiddleware
from app.engine_status import get_health_summary, mark_failed, mark_loaded
from app.queue_manager import QueueManager
from app.routes.api import router as api_router
from app.routes.og import router as og_router
from app.routes.queue import router as queue_router
from app.routes.web import router as web_router

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("sloptotal")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan handler for startup and shutdown."""
    print(format_banner(_hw, _profile, _config))
    log.info(f"Starting SlopTotal (profile={_profile}, device={get_device()})...")
    await init_database()
    purged = await purge_invalid_cached_reports()
    if purged:
        log.info(f"Purged {purged} stale cached report(s) with engine load failures")

    # Enforce the configured retention window (no-op when SLOPTOTAL_RETENTION_DAYS=0), at boot and daily.
    expired = await purge_expired_reports()
    if expired:
        log.info(f"Purged {expired} report(s) older than {REPORT_RETENTION_DAYS} days")
    retention_task = asyncio.create_task(_retention_loop())

    _preload_models()
    warm_fast_onnx()

    queue_manager = QueueManager(
        max_snippet=_max_snippet,
        max_quick=_max_snippet,
        max_full=_max_full,
        max_short=_max_short,
        max_fast=_max_fast,
        fast_queue=FAST_QUEUE,
    )
    await queue_manager.start()
    app.state.queue_manager = queue_manager
    fast_first.attach(queue_manager)

    log.info("SlopTotal started")
    yield
    log.info("Shutting down SlopTotal...")
    retention_task.cancel()
    await queue_manager.stop()
    fast_first.shutdown()
    shutdown_analyzer()
    log.info("SlopTotal shutdown complete")


app = FastAPI(
    title="SlopTotal",
    description="VirusTotal for AI slop detection",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=FIRST_PARTY_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)
app.add_middleware(DirectQuotaMiddleware)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.state.templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
app.state.queue_manager = None  # set in lifespan

# Include routers
app.include_router(web_router)
app.include_router(api_router)
app.include_router(og_router)
app.include_router(queue_router)


STAR_LINE = (
    "SlopTotal is free and open source. If it helps you, a star helps others "
    "find it: https://github.com/pablocaeg/sloptotal"
)


def _quiet() -> bool:
    """SLOPTOTAL_QUIET=1 drops the one-line star invitation from the startup log."""
    return os.getenv("SLOPTOTAL_QUIET", "").strip().lower() in {"1", "true", "yes"}


async def _retention_loop():
    """Re-run the retention purge once a day for as long as the app is up.

    A cron entry on the host would not survive a container rebuild, and this
    process is already long-lived, so the schedule lives here. Errors are logged
    and swallowed: a failed purge must never take the API down.
    """
    while True:
        try:
            await asyncio.sleep(24 * 60 * 60)
            expired = await purge_expired_reports()
            if expired:
                log.info(
                    f"Purged {expired} report(s) older than {REPORT_RETENTION_DAYS} days"
                )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning(f"Retention purge failed: {e}")


def _preload_models():
    """Preload ML models in background thread."""
    import threading

    def _preload():
        loaders = [
            ("GPT-2 Medium", "app.engines.perplexity", "_load_model"),
            ("DistilGPT-2", "app.engines.cross_perplexity", "_load_distil_model"),
            ("OpenAI detector", "app.engines.classifier_openai", "_load_model"),
            ("ChatGPT detector", "app.engines.classifier_chatgpt", "_load_model"),
            ("ReMoDetect DeBERTa", "app.engines.classifier_remodetect", "_load_model"),
            ("Fakespot RoBERTa", "app.engines.classifier_fakespot", "_init_pool"),
            ("E5-Small LoRA", "app.engines.classifier_e5", "_init_pool"),
            ("TMR RoBERTa", "app.engines.classifier_tmr", "_init_pool"),
            ("BERT-tiny RAID", "app.engines.classifier_bert_raid", "_init_pool"),
            ("Desklib DeBERTa", "app.engines.classifier_desklib", "_load_model"),
            ("Gradient DeBERTa", "app.engines.classifier_gradient", "_load_model"),
            (
                "SuperAnnotate RoBERTa",
                "app.engines.classifier_superannotate",
                "_load_model",
            ),
            ("Chinese XLM-R", "app.engines.classifier_zh", "_load_model"),
        ]

        import importlib

        for name, module_path, func_name in loaders:
            try:
                mod = importlib.import_module(module_path)
                getattr(mod, func_name)()
                mark_loaded(module_path.rsplit(".", 1)[1])
                log.info(f"Preloaded {name}")
            except Exception as e:
                mark_failed(module_path.rsplit(".", 1)[1], e)
                log.warning(f"{name} preload failed: {e}")

        log.info("Model preloading complete — 25 engines ready")
        if not _quiet():
            log.info(STAR_LINE)

        # NOTE: GPT-2 Large (774M) is NOT pre-warmed here. It loads on-demand
        # for full analysis only. Loading it eagerly would add ~3-5s startup
        # and ~1.5GB RAM for signals that don't discriminate on scraped text.

    threading.Thread(target=_preload, daemon=True).start()


@app.get("/health")
async def health_check():
    """Health check endpoint for monitoring."""
    db_health = await check_database_health()
    resp = {
        "status": "healthy" if db_health["status"] == "healthy" else "degraded",
        "database": db_health,
        "engines": {
            "total": len(get_engine_list()),
            **get_health_summary(),
        },
    }
    if app.state.queue_manager:
        resp["queue"] = app.state.queue_manager.queue_status()
    # Whether web scans start fast-first here (SLOPTOTAL_WEB_FAST_FIRST), so
    # the switch can be checked without sending an analysis.
    resp["fast_first"] = fast_first.status()
    return resp


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=True)
