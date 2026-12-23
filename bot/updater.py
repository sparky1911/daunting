"""Daily Naukri profile maintenance module (09:00 AM primary, 21:00 PM fallback)."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import time
from typing import Any

from bot.config import Settings, browser_session_lock, setup_logger


def record_updater_run(
    settings: Settings,
    status: str,
    summary: str,
    screenshot: str | None = None,
    timestamp: str | None = None,
) -> None:
    row = {
        "timestamp": timestamp or datetime.now().astimezone().isoformat(timespec="seconds"),
        "status": status,
        "summary": summary,
        "screenshot": screenshot,
    }
    with (settings.log_dir / "runs.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(path)


def daily_paths(settings: Settings, day_key: str) -> dict[str, Path]:
    data = settings.data_dir
    return {
        "success": data / f"daily-{day_key}.success",
        "morning": data / f"daily-{day_key}.morning.json",
        "evening": data / f"daily-{day_key}.evening.json",
        "closed": data / f"daily-{day_key}.closed",
        "lock": data / f"daily-{day_key}.lock",
    }


def _save_failure_artifacts(page: Any, settings: Settings, label: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    png_name = f"{label}-{stamp}.png"
    try:
        page.screenshot(path=str(settings.log_dir / png_name), full_page=True)
    except Exception:
        png_name = ""
    try:
        (settings.log_dir / f"{label}-{stamp}.html").write_text(page.content(), encoding="utf-8")
    except Exception:
        pass
    return png_name


def _attempt_basic_login(page: Any, settings: Settings, log: Any) -> None:
    user = os.getenv("NAUKRI_USER_ID", "").strip()
    password = os.getenv("NAUKRI_PASSWORD", "")
    if not user or not password:
        log.info("No Naukri credentials configured; relying on persistent browser session.")
        return
    if "login" not in page.url.lower():
        return

    user_loc = page.locator(
        os.getenv("LOGIN_USER_SELECTOR", "").strip()
        or 'input[type="email"], input[name*="email" i], input[placeholder*="email" i], input[name*="username" i]'
    )
    pass_loc = page.locator(os.getenv("LOGIN_PASSWORD_SELECTOR", "").strip() or 'input[type="password"]')
    submit_loc = (
        page.locator(os.getenv("LOGIN_SUBMIT_SELECTOR", "").strip())
        if os.getenv("LOGIN_SUBMIT_SELECTOR", "").strip()
        else page.get_by_role("button", name=re.compile(r"login|sign in", re.I))
    )

    if not user_loc.count() or not pass_loc.count():
        raise RuntimeError("Login form not detected.")
    user_loc.first.fill(user, timeout=settings.action_timeout_ms)
    pass_loc.first.fill(password, timeout=settings.action_timeout_ms)
    if settings.updater_dry_run:
        log.info("DRY_RUN: credentials were not submitted.")
        return
    submit_loc.first.click(timeout=settings.action_timeout_ms)
    page.wait_for_timeout(5000)

    body = (page.locator("body").inner_text(timeout=settings.action_timeout_ms) or "").lower()
    if any(t in body for t in ("captcha", "verification code", "enter otp", "one-time password", "security check")):
        raise RuntimeError("Naukri requires OTP/CAPTCHA/security verification. Complete it manually in noVNC.")
    if "login" in page.url.lower():
        raise RuntimeError("Login did not complete.")


def _update_headline(page: Any, settings: Settings, log: Any) -> bool:
    if not settings.target_headline:
        return False
    edit_sel = os.getenv("HEADLINE_EDIT_SELECTOR", "").strip()
    input_sel = os.getenv("HEADLINE_INPUT_SELECTOR", "").strip()
    if not edit_sel or not input_sel:
        log.warning("TARGET_HEADLINE set, but HEADLINE_EDIT_SELECTOR / HEADLINE_INPUT_SELECTOR not configured.")
        return False
    try:
        page.locator(edit_sel).first.click(timeout=settings.action_timeout_ms)
        field = page.locator(input_sel).first
        field.wait_for(state="visible", timeout=settings.action_timeout_ms)
        field.fill(settings.target_headline, timeout=settings.action_timeout_ms)
        return True
    except Exception as exc:
        log.warning("Headline update skipped: %s", exc)
        return False


def _upload_resume(page: Any, settings: Settings, log: Any) -> bool:
    resume = settings.resume_path
    if not resume.is_file():
        log.info("No resume file at %s; skipping upload.", resume)
        return False

    custom = os.getenv("RESUME_FILE_INPUT_SELECTOR", "").strip()
    candidates = [page.locator(custom)] if custom else []
    candidates.extend([page.locator("#attachCV"), page.locator('input[type="file"]')])
    file_input = None
    for cand in candidates:
        try:
            if cand.count():
                file_input = cand.first
                break
        except Exception:
            continue
    if file_input is None:
        log.warning("Resume file input not found.")
        return False
    if settings.updater_dry_run:
        log.info("DRY_RUN: would upload %s", resume.name)
        return True
    file_input.set_input_files(str(resume), timeout=settings.action_timeout_ms)
    log.info("Selected resume file: %s", resume.name)
    return True


def _save_profile(page: Any, settings: Settings, log: Any) -> bool:
    if settings.updater_dry_run:
        return True
    custom = os.getenv("PROFILE_SAVE_SELECTOR", "").strip()
    candidates = [page.locator(custom)] if custom else []
    candidates += [
        page.get_by_role("button", name="Save", exact=True),
        page.get_by_role("button", name="Save Changes", exact=True),
        page.get_by_text("Save", exact=True),
    ]
    for loc in candidates:
        try:
            if loc.count() and loc.first.is_visible():
                loc.first.click(timeout=settings.action_timeout_ms)
                log.info("Clicked profile Save control.")
                return True
        except Exception:
            continue
    return False


def run_profile_maintenance(settings: Settings) -> None:
    """Execute one profile-update attempt under the shared browser lock."""
    log = setup_logger(settings, "naukri-updater")
    if not settings.auth_dir.exists():
        raise RuntimeError("Browser profile missing. Run `python main.py auth` first.")

    from playwright.sync_api import sync_playwright

    with browser_session_lock(settings):
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=str(settings.auth_dir),
                headless=settings.headless,
                viewport={"width": 1440, "height": 1000},
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(settings.action_timeout_ms)
            page.set_default_navigation_timeout(settings.navigation_timeout_ms)
            try:
                page.goto(settings.profile_url, wait_until="domcontentloaded")
                page.wait_for_timeout(4000)
                if "login" in page.url.lower():
                    _attempt_basic_login(page, settings, log)
                    page.goto(settings.profile_url, wait_until="domcontentloaded")
                    page.wait_for_timeout(5000)
                if "login" in page.url.lower():
                    _save_failure_artifacts(page, settings, "login-required")
                    raise RuntimeError("Naukri login required. Complete OTP/CAPTCHA manually in noVNC.")

                headline_changed = _update_headline(page, settings, log)
                resume_selected = _upload_resume(page, settings, log)
                if (headline_changed or resume_selected) and not settings.updater_dry_run:
                    _save_profile(page, settings, log)
                    page.wait_for_timeout(4000)

                final_status = "success" if (headline_changed or resume_selected) else "no_changes"
                record_updater_run(
                    settings,
                    final_status,
                    "Profile maintenance completed." if final_status == "success" else "No configured profile changes were made.",
                )
            except Exception as exc:
                label = "verification-required" if any(t in str(exc).lower() for t in ("otp", "captcha", "verification", "security")) else "failure"
                shot = _save_failure_artifacts(page, settings, label)
                record_updater_run(settings, "verification_required" if label == "verification-required" else "failed", str(exc), shot or None)
                raise
            finally:
                context.close()


def prune_old_history(settings: Settings) -> None:
    cutoff = datetime.now().astimezone() - timedelta(days=settings.log_retention_days)
    history = settings.log_dir / "runs.jsonl"
    if history.exists():
        kept = []
        for line in history.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
                ts = datetime.fromisoformat(row["timestamp"])
                if ts.tzinfo is None:
                    ts = ts.astimezone()
                if ts >= cutoff:
                    kept.append(row)
            except Exception:
                continue
        tmp = history.with_suffix(".jsonl.tmp")
        tmp.write_text("".join(json.dumps(r) + "\n" for r in kept), encoding="utf-8")
        tmp.replace(history)

    for path in settings.data_dir.glob("daily-20??-??-??.*"):
        try:
            day = datetime.fromisoformat(path.name[len("daily-") : len("daily-") + 10]).date()
            if day < cutoff.date():
                path.unlink(missing_ok=True)
        except Exception:
            continue


def reconcile_missed_days(settings: Settings) -> None:
    today = datetime.now().astimezone().date()
    started_marker = settings.data_dir / "updater_started.txt"
    if not started_marker.exists():
        started_marker.write_text(today.isoformat(), encoding="utf-8")
        return

    try:
        start_date = datetime.fromisoformat(started_marker.read_text(encoding="utf-8").strip()).date()
    except Exception:
        start_date = today
        started_marker.write_text(today.isoformat(), encoding="utf-8")

    for offset in range(settings.log_retention_days, 0, -1):
        day = today - timedelta(days=offset)
        if day < start_date:
            continue
        day_key = day.isoformat()
        paths = daily_paths(settings, day_key)
        if paths["success"].exists() or paths["closed"].exists():
            continue
        m_exists = paths["morning"].exists()
        e_exists = paths["evening"].exists()
        if not m_exists and not e_exists:
            reason = "No scheduled execution was recorded; laptop or Docker was likely unavailable."
        elif m_exists and not e_exists:
            try:
                if json.loads(paths["morning"].read_text(encoding="utf-8")).get("status") == "success":
                    continue
            except Exception:
                pass
            reason = "Morning run did not succeed and no evening fallback was recorded."
        else:
            reason = "Neither scheduled window produced a successful run."
        missed_ts = datetime.combine(day, datetime.min.time().replace(hour=23, minute=59)).astimezone().isoformat(timespec="seconds")
        record_updater_run(settings, "missed", f"{day_key}: {reason}", timestamp=missed_ts)
        write_json_atomic(
            paths["closed"],
            {"date": day_key, "status": "missed", "closed_at": datetime.now().astimezone().isoformat(), "reason": reason},
        )
    prune_old_history(settings)


def run_updater_slot(settings: Settings, slot: str) -> None:
    """Run morning (09:00), evening fallback (21:00), or manual UI trigger updater."""
    log = setup_logger(settings, "naukri-updater")
    reconcile_missed_days(settings)
    day_key = datetime.now().astimezone().date().isoformat()
    paths = daily_paths(settings, day_key)

    if slot != "manual":
        if paths["success"].exists():
            log.info("%s slot: already succeeded today; skipping.", slot)
            return
        if paths["closed"].exists():
            log.info("%s slot: daily cycle closed; skipping.", slot)
            return

    try:
        lock_fd = os.open(str(paths["lock"]), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        log.warning("%s slot: another updater run is active; skipping.", slot)
        return
    os.close(lock_fd)

    if slot == "manual":
        try:
            log.info("Manual updater run triggered for %s", day_key)
            run_profile_maintenance(settings)
            write_json_atomic(
                paths["success"],
                {"date": day_key, "slot": "manual", "attempts": 1, "finished_at": datetime.now().astimezone().isoformat()},
            )
            return
        finally:
            paths["lock"].unlink(missing_ok=True)
            prune_old_history(settings)

    state_path = paths[slot]
    state: dict[str, Any] = {"date": day_key, "slot": slot, "attempts": 0, "status": "in_progress"}
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    try:
        if state.get("status") in ("exhausted", "success", "verification_required"):
            return

        for attempt in range(int(state.get("attempts", 0)) + 1, settings.max_retries + 1):
            state["attempts"] = attempt
            state["last_attempt_at"] = datetime.now().astimezone().isoformat()
            state["status"] = "in_progress"
            write_json_atomic(state_path, state)
            log.info("%s slot attempt %d/%d for %s", slot, attempt, settings.max_retries, day_key)
            try:
                run_profile_maintenance(settings)
                state["status"] = "success"
                state["finished_at"] = datetime.now().astimezone().isoformat()
                write_json_atomic(state_path, state)
                write_json_atomic(paths["success"], {"date": day_key, "slot": slot, "attempts": attempt, "finished_at": state["finished_at"]})
                return
            except Exception as exc:
                state["last_error"] = str(exc)
                state["status"] = "failed"
                write_json_atomic(state_path, state)
                if any(t in str(exc).lower() for t in ("otp", "captcha", "verification", "security challenge")):
                    state["status"] = "verification_required"
                    write_json_atomic(state_path, state)
                    record_updater_run(settings, "verification_required", f"{slot} slot requires manual verification: {exc}")
                    return
                if attempt < settings.max_retries:
                    delay = min(settings.retry_base_seconds * (2 ** (attempt - 1)), 300)
                    time.sleep(delay)

        state["status"] = "exhausted"
        state["finished_at"] = datetime.now().astimezone().isoformat()
        write_json_atomic(state_path, state)
        record_updater_run(settings, "failed", f"{slot} slot exhausted all {settings.max_retries} attempts.")
        if slot == "evening":
            write_json_atomic(paths["closed"], {"date": day_key, "status": "failed", "closed_at": datetime.now().astimezone().isoformat()})
    finally:
        paths["lock"].unlink(missing_ok=True)
        prune_old_history(settings)
