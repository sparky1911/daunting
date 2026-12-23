"""Unified FastAPI dashboard (Profile Updater, Job Scraper, Applier & Review, Dependencies, Settings)."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from bot.applier import run_applier_batch
from bot.config import (
    ensure_directories,
    get_settings_schema,
    get_settings_view,
    load_settings,
    save_settings_overrides,
)
from bot.health import collect_dependency_status, verify_naukri_login_live
from bot.job_filter import filter_pending_jobs
from bot.scraper import run_scraper
from bot.storage import BotStore
from bot.updater import run_updater_slot
from dashboard.tasks import DashboardTaskRunner


STATIC_DIR = Path(__file__).resolve().parent / "static"

boot_settings = load_settings()
ensure_directories(boot_settings)
task_runner = DashboardTaskRunner()

app = FastAPI(title="Final Naukri Bot Dashboard", version="2.2.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class ReviewSubmit(BaseModel):
    answer: str = ""
    dismiss: bool = False


class FlushJobsRequest(BaseModel):
    days: int = 3


class FilterRunRequest(BaseModel):
    strictness: int | None = None
    rescreen: bool = True


def _read_updater_runs() -> list[dict[str, Any]]:
    path = load_settings().log_dir / "runs.jsonl"
    rows: list[dict[str, Any]] = []
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return sorted(rows, key=lambda x: x.get("timestamp", ""), reverse=True)


def _start_or_conflict(name: str, fn: Any, detail: str = "") -> dict[str, Any]:
    started, snap = task_runner.start(name, fn, detail=detail)
    if not started:
        raise HTTPException(status_code=409, detail=f"Another task is already running: {snap.get('active_task')}")
    return {"ok": True, "task": snap}


@app.get("/", response_class=HTMLResponse)
def home() -> str:
    return (STATIC_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "timezone": "Asia/Kolkata"}


@app.get("/api/updater/runs")
def updater_runs() -> dict[str, Any]:
    rows = _read_updater_runs()
    return {
        "total": len(rows),
        "success": sum(1 for r in rows if r.get("status") == "success"),
        "failed": sum(1 for r in rows if r.get("status") in ("failed", "verification_required", "missed")),
        "runs": rows[:100],
    }


@app.get("/api/scraper")
def scraper_overview() -> dict[str, Any]:
    s = load_settings()
    with BotStore(s.db_path) as store:
        return store.get_scraper_overview(limit=400)


@app.get("/api/applier")
def applier_overview() -> dict[str, Any]:
    s = load_settings()
    with BotStore(s.db_path) as store:
        return store.get_applier_overview(limit=100)


@app.post("/api/review/{review_id}")
def resolve_review(review_id: int, body: ReviewSubmit) -> dict[str, Any]:
    s = load_settings()
    with BotStore(s.db_path) as store:
        updated = store.resolve_review_question(
            review_id=review_id,
            user_answer=body.answer,
            profile_path=s.profile_path,
            dismiss=body.dismiss,
        )
        if updated is None:
            raise HTTPException(status_code=404, detail="Review question not found")
        return {"ok": True, "resolved": updated}


@app.get("/api/settings")
def read_settings_endpoint() -> dict[str, Any]:
    return {**get_settings_view(), "_specs": get_settings_schema()}


@app.post("/api/settings")
def update_settings_endpoint(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    saved = save_settings_overrides(payload)
    return {"ok": True, "settings": {**saved, "_specs": get_settings_schema()}}


@app.get("/api/tasks/status")
def tasks_status() -> dict[str, Any]:
    return task_runner.snapshot()


@app.get("/api/dependencies")
def dependencies_overview(live: bool = False) -> dict[str, Any]:
    return collect_dependency_status(load_settings(), live_check=live)


@app.post("/api/actions/check-login")
def action_check_login() -> dict[str, Any]:
    return _start_or_conflict("login-check", lambda: verify_naukri_login_live(load_settings()))


@app.post("/api/actions/updater")
def action_run_updater() -> dict[str, Any]:
    return _start_or_conflict("updater", lambda: run_updater_slot(load_settings(), "manual"))


@app.post("/api/actions/scrape")
def action_run_scraper() -> dict[str, Any]:
    return _start_or_conflict("scraper", lambda: run_scraper(load_settings()))


@app.post("/api/actions/filter")
def action_run_filter(body: FilterRunRequest | None = None) -> dict[str, Any]:
    if body and body.strictness is not None:
        save_settings_overrides({"filter_strictness": body.strictness})
    rescreen = True if body is None else body.rescreen

    def _run_filter() -> dict[str, int]:
        s = load_settings()
        reset_count = 0
        if rescreen:
            with BotStore(s.db_path) as store:
                reset_count = store.requeue_unapplied_for_refilter()
        out = filter_pending_jobs(s)
        out["requeued"] = reset_count
        return out

    return _start_or_conflict("filter", _run_filter, detail=f"level={load_settings().filter_strictness}")


@app.post("/api/actions/apply")
def action_run_applier() -> dict[str, Any]:
    return _start_or_conflict("applier", lambda: run_applier_batch(load_settings()))


@app.post("/api/actions/rerun-failed")
def action_rerun_failed() -> dict[str, Any]:
    def _run_failed() -> dict[str, int]:
        s = load_settings()
        with BotStore(s.db_path) as store:
            requeued = store.requeue_failed_jobs()
        out = run_applier_batch(s)
        out["requeued_failed"] = requeued
        return out

    return _start_or_conflict("rerun-failed", _run_failed)


@app.post("/api/actions/applications/{app_id}/rerun")
def action_rerun_application(app_id: int) -> dict[str, Any]:
    s = load_settings()
    with BotStore(s.db_path) as store:
        app_row = store.get_application(app_id)
        if app_row is None or not app_row.get("job_url"):
            raise HTTPException(status_code=404, detail="Application not found")
        job_id = app_row.get("job_id")
        job_url = app_row["job_url"]
        label = app_row.get("job_title") or f"app #{app_id}"

    def _run_rerun() -> dict[str, int]:
        cur = load_settings()
        if job_id is not None:
            with BotStore(cur.db_path) as store:
                store.requeue_job(int(job_id))
        return run_applier_batch(cur, single_url=job_url)

    out = _start_or_conflict("rerun", _run_rerun, detail=label[:60])
    out["job_url"] = job_url
    return out


@app.post("/api/actions/flush-old-jobs")
def action_flush_old_jobs(body: FlushJobsRequest | None = None) -> dict[str, Any]:
    s = load_settings()
    days = s.job_retention_days if body is None else body.days
    if days <= 0:
        raise HTTPException(status_code=400, detail="days must be > 0")
    with BotStore(s.db_path) as store:
        deleted = store.flush_old_jobs(days=days)
    return {"ok": True, "deleted": deleted, "days": days}


@app.get("/api/log-tail")
def log_tail() -> dict[str, list[str]]:
    path = load_settings().log_dir / "automation.log"
    if not path.exists():
        return {"lines": []}
    return {"lines": path.read_text(encoding="utf-8", errors="replace").splitlines()[-120:]}


@app.get("/api/artifacts/{filename}")
def artifact(filename: str) -> FileResponse:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", filename):
        raise HTTPException(status_code=400, detail="Invalid artifact name")
    s = load_settings()
    for base in (s.artifacts_dir, s.log_dir):
        candidate = (base / filename).resolve()
        if candidate.parent == base.resolve() and candidate.is_file():
            media = "image/png" if candidate.suffix == ".png" else "text/html"
            return FileResponse(candidate, media_type=media, filename=filename)
    raise HTTPException(status_code=404, detail="Artifact not found")
