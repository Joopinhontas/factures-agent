"""
Entry point.
- FastAPI app exposing /health
- APScheduler: pipeline once daily at configured time
- Graceful SIGTERM shutdown
"""

import signal
import sys
import threading
from contextlib import asynccontextmanager
from datetime import datetime

import httpx

import structlog
import uvicorn
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from . import db
from .config import settings
from .pipeline import run_pipeline
from .reporter import send_alert, send_daily_report, send_pipeline_report


def _setup_logging():
    import logging
    import structlog as sl

    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    sl.configure(
        processors=[
            sl.stdlib.filter_by_level,
            sl.stdlib.add_log_level,
            sl.stdlib.add_logger_name,
            sl.processors.TimeStamper(fmt="iso"),
            sl.processors.JSONRenderer(ensure_ascii=False),
        ],
        wrapper_class=sl.stdlib.BoundLogger,
        context_class=dict,
        logger_factory=sl.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )
    logging.basicConfig(level=level, stream=sys.stdout)


_setup_logging()
log = structlog.get_logger(__name__)

_scheduler: BackgroundScheduler | None = None
_shutdown_event = threading.Event()
_last_run: dict = {"started_at": None, "status": "idle", "stats": None}



def _ping_healthchecks(suffix: str = "") -> None:
    url = settings.healthchecks_url
    if not url:
        return
    try:
        httpx.get(f"{url}{suffix}", timeout=5)
    except Exception as e:
        log.warning("healthchecks_ping_failed", error=str(e))


def _run_pipeline_job():
    global _last_run
    if _shutdown_event.is_set():
        return
    _last_run["started_at"] = datetime.now().isoformat()
    _last_run["status"] = "running"
    _ping_healthchecks("/start")
    try:
        stats = run_pipeline()
        _last_run["status"] = "ok"
        _last_run["stats"] = {
            "emails_scanned": stats.emails_scanned,
            "uploaded_ok": stats.uploaded_ok,
            "uploaded_failed": stats.uploaded_failed,
            "skipped": stats.skipped_duplicate,
            "ambiguous": stats.classified_ambiguous,
        }
        send_pipeline_report(stats)
        _ping_healthchecks()
    except Exception as e:
        _last_run["status"] = "error"
        _last_run["error"] = str(e)
        log.error("pipeline_job_error", error=str(e))
        _ping_healthchecks("/fail")
        send_alert(
            f"**Pipeline — unexpected error**\n`{str(e)[:400]}`\n\n"
            "**Debug:**\n"
            "```\ndocker logs factures-agent --tail 50\n```",
            level="error",
        )


def _run_report_job():
    if _shutdown_event.is_set():
        return
    try:
        send_daily_report()
    except Exception as e:
        log.error("report_job_error", error=str(e))


def _handle_sigterm(signum, frame):
    log.info("sigterm_received", msg="Waiting for current batch to finish...")
    _shutdown_event.set()
    if _scheduler:
        _scheduler.shutdown(wait=True)
    sys.exit(0)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _scheduler

    # Init DB
    db.init_db()
    log.info("db_initialized")

    # Start scheduler
    _scheduler = BackgroundScheduler(timezone="Europe/Paris")

    _scheduler.add_job(
        _run_pipeline_job,
        trigger=CronTrigger(
            hour=settings.pipeline_hour,
            minute=settings.pipeline_minute,
            timezone="Europe/Paris",
        ),
        id="pipeline",
        name="Invoice pipeline",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
    )

    _scheduler.start()
    log.info(
        "scheduler_started",
        pipeline_cron=f"{settings.pipeline_hour:02d}:{settings.pipeline_minute:02d}",
    )

    # Run pipeline immediately on startup
    threading.Thread(target=_run_pipeline_job, daemon=True, name="startup_pipeline").start()

    signal.signal(signal.SIGTERM, _handle_sigterm)
    signal.signal(signal.SIGINT, _handle_sigterm)

    yield

    # Shutdown
    log.info("shutdown_started")
    _shutdown_event.set()
    _scheduler.shutdown(wait=True)
    log.info("shutdown_complete")


app = FastAPI(title="factures-agent", lifespan=lifespan)


@app.get("/health")
def health():
    jobs = []
    if _scheduler:
        for job in _scheduler.get_jobs():
            next_run = job.next_run_time
            jobs.append({
                "id": job.id,
                "next_run": next_run.isoformat() if next_run else None,
            })

    return JSONResponse({
        "status": "ok",
        "dry_run": settings.dry_run,
        "last_run": _last_run,
        "jobs": jobs,
        "dougs_configured": settings.is_dougs_configured,
        "discord_configured": settings.is_discord_configured,
        "timestamp": datetime.now().isoformat(),
    })


@app.get("/status")
def status():
    """More detailed status — last 5 runs from DB."""
    from datetime import timedelta
    recent_runs = db.get_runs_since(datetime.now() - timedelta(days=7))
    return JSONResponse({
        "recent_runs": [
            {
                "id": r.run_id,
                "started": r.started_at.isoformat() if r.started_at else None,
                "emails_scanned": r.emails_scanned,
                "uploaded_ok": r.uploaded_ok,
                "uploaded_failed": r.uploaded_failed,
                "errors": r.errors[:3],
            }
            for r in recent_runs[:5]
        ]
    })


if __name__ == "__main__":
    uvicorn.run(
        "src.main:app",
        host="0.0.0.0",
        port=settings.health_port,
        log_level=settings.log_level.lower(),
        access_log=False,
    )
