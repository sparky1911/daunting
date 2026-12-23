"""Dependency & runtime readiness checks plus live Naukri login verification."""

from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Callable
import urllib.error
import urllib.request
from urllib.parse import urlsplit, urlunsplit

from bot.config import Settings, browser_session_lock
from bot.storage import BotStore


HttpGetJson = Callable[[str, dict[str, str] | None, int], dict[str, Any]]
_CHROME_EPOCH_OFFSET_SEC = 11644473600
_CLOUD_PROBE_CACHE: dict[str, Any] = {"checked_at": 0.0, "ok": None, "detail": ""}


def _default_http_get_json(url: str, headers: dict[str, str] | None = None, timeout: int = 3) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _item(
    dep_id: str,
    name: str,
    status: str,
    detail: str,
    hint: str = "",
) -> dict[str, str]:
    return {"id": dep_id, "name": name, "status": status, "detail": detail, "hint": hint}


def _check_naukri_session(settings: Settings) -> dict[str, str]:
    login_cache_path = settings.data_dir / "login_check.json"
    live_info: dict[str, Any] = {}
    if login_cache_path.exists():
        try:
            live_info = json.loads(login_cache_path.read_text(encoding="utf-8"))
        except Exception:
            live_info = {}

    if not settings.auth_dir.exists():
        return _item(
            "naukri_session",
            "Naukri Logged-In Session",
            "error",
            "Browser profile directory missing.",
            "Run `docker compose exec naukri-bot python /app/main.py auth` and log in via noVNC :6080.",
        )

    cookies_path = settings.auth_dir / "Default" / "Cookies"
    if not cookies_path.exists():
        return _item(
            "naukri_session",
            "Naukri Logged-In Session",
            "error",
            "Chromium Cookies DB not found yet.",
            "Run `docker compose exec naukri-bot python /app/main.py auth` and sign in on Naukri.",
        )

    try:
        size_kb = max(1, cookies_path.stat().st_size // 1024)
    except OSError:
        size_kb = 0

    if size_kb == 0:
        return _item(
            "naukri_session",
            "Naukri Logged-In Session",
            "error",
            "Chromium Cookies DB is empty.",
            "Sign in on Naukri via `main.py auth` + noVNC :6080.",
        )

    total_naukri = 0
    has_active_auth = False
    cookie_read_ok = False
    try:
        uri = f"file:{cookies_path}?mode=ro&immutable=1"
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            rows = conn.execute(
                "SELECT name, expires_utc FROM cookies WHERE host_key LIKE '%naukri.com'"
            ).fetchall()
            total_naukri = len(rows)
            now_chrome_us = int((time.time() + _CHROME_EPOCH_OFFSET_SEC) * 1_000_000)
            for cname, expires_utc in rows:
                low = (cname or "").lower()
                if low in ("nauk_at", "mynaukri") and (expires_utc == 0 or expires_utc > now_chrome_us):
                    has_active_auth = True
            cookie_read_ok = True
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        cookie_read_ok = False

    live_status = live_info.get("status")
    live_at = live_info.get("checked_at", "")
    if live_status == "login_required":
        return _item(
            "naukri_session",
            "Naukri Logged-In Session",
            "error",
            f"Live check ({live_at}): session expired / login required.",
            "Run `docker compose exec naukri-bot python /app/main.py auth` and sign in via noVNC :6080.",
        )
    if live_status == "logged_in":
        cookie_note = f"{total_naukri} Naukri cookies" if cookie_read_ok else f"Cookies DB {size_kb} KB"
        return _item(
            "naukri_session",
            "Naukri Logged-In Session",
            "ok",
            f"Verified logged in ({live_at}) · {cookie_note}",
        )
    if cookie_read_ok and has_active_auth:
        return _item(
            "naukri_session",
            "Naukri Logged-In Session",
            "ok",
            f"Active auth cookie found ({total_naukri} Naukri cookies, {size_kb} KB). Run 'Verify Login Live' to confirm.",
        )
    if cookie_read_ok and total_naukri == 0:
        return _item(
            "naukri_session",
            "Naukri Logged-In Session",
            "warn",
            f"Cookies DB exists ({size_kb} KB) but no naukri.com cookies found.",
            "Click 'Verify Login Live' or run `main.py auth` via noVNC :6080.",
        )
    return _item(
        "naukri_session",
        "Naukri Logged-In Session",
        "warn",
        f"Cookies DB present ({size_kb} KB); live session not verified yet.",
        "Click 'Verify Login Live' to confirm Naukri isn't asking for OTP/login.",
    )


def _check_profile(settings: Settings) -> dict[str, str]:
    if not settings.profile_path.exists():
        return _item(
            "profile",
            "Candidate Profile (profile.json)",
            "error",
            f"Missing at {settings.profile_path}",
            "Restore data/profile.json before running applier/filter.",
        )
    try:
        profile = json.loads(settings.profile_path.read_text(encoding="utf-8"))
        name = str(profile.get("name") or "").strip() or "Unnamed"
        exp = profile.get("total_experience_years", "?")
        faq_count = len(profile.get("faq_overrides") or {})
        return _item(
            "profile",
            "Candidate Profile (profile.json)",
            "ok",
            f"{name} · {exp} yrs · {faq_count} FAQ override(s)",
        )
    except Exception as exc:
        return _item(
            "profile",
            "Candidate Profile (profile.json)",
            "error",
            f"Invalid JSON: {exc}",
            "Fix JSON syntax in data/profile.json.",
        )


def _check_resume(settings: Settings) -> dict[str, str]:
    if not settings.resume_path.is_file():
        return _item(
            "resume",
            "Resume PDF",
            "error",
            f"Missing: {settings.resume_path.name}",
            "Place your resume PDF at RESUME_PATH so updater and RAG can read it.",
        )
    size_kb = max(1, settings.resume_path.stat().st_size // 1024)
    return _item("resume", "Resume PDF", "ok", f"{settings.resume_path.name} ({size_kb} KB)")


def _check_database(settings: Settings) -> dict[str, str]:
    if not settings.db_path.exists():
        return _item(
            "database",
            "SQLite Database (naukri.db)",
            "warn",
            "Fresh state — database will be created on first scrape/apply.",
            "Click 'Run Scraper' to populate today's jobs.",
        )
    try:
        with BotStore(settings.db_path) as store:
            jobs = store.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            pending = store.conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE application_type = 'NAUKRI_EASY_APPLY' AND apply_status = 'PENDING'"
            ).fetchone()[0]
            apps = store.conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0]
            reviews = store.conn.execute(
                "SELECT COUNT(*) FROM review_questions WHERE status = 'PENDING'"
            ).fetchone()[0]
        return _item(
            "database",
            "SQLite Database (naukri.db)",
            "ok",
            f"{jobs} jobs ({pending} pending) · {apps} applications · {reviews} review(s)",
        )
    except Exception as exc:
        return _item("database", "SQLite Database (naukri.db)", "error", f"DB error: {exc}")


def _check_cloud_llm(settings: Settings, live_check: bool, http_get_json: HttpGetJson) -> dict[str, str]:
    models_str = ", ".join(settings.cloud_models) or "none"
    if not settings.cloud_api_key:
        return _item(
            "cloud_llm",
            "Cloud LLM API (Gemini / Gemma)",
            "warn",
            f"No CLOUD_API_KEY / GEMINI_API_KEY set; falling back to local Ollama ({settings.ollama_model}).",
            "Set GEMINI_API_KEY in .env for fast cloud inference.",
        )

    now = time.monotonic()
    if live_check or (now - float(_CLOUD_PROBE_CACHE["checked_at"]) > 60.0):
        parts = urlsplit(settings.cloud_api_url)
        probe_url = urlunsplit((parts.scheme, parts.netloc, "/v1beta/models", "pageSize=5", ""))
        try:
            data = http_get_json(probe_url, {"x-goog-api-key": settings.cloud_api_key}, 4)
            cnt = len(data.get("models") or [])
            _CLOUD_PROBE_CACHE.update({"checked_at": now, "ok": True, "detail": f"Reachable ({cnt}+ models) · cascade: {models_str}"})
        except urllib.error.HTTPError as exc:
            _CLOUD_PROBE_CACHE.update({"checked_at": now, "ok": False, "detail": f"HTTP {exc.code} probing Gemini API"})
        except Exception as exc:
            _CLOUD_PROBE_CACHE.update({"checked_at": now, "ok": False, "detail": f"Unreachable ({exc})"})

    if _CLOUD_PROBE_CACHE["ok"] is True:
        return _item("cloud_llm", "Cloud LLM API (Gemini / Gemma)", "ok", str(_CLOUD_PROBE_CACHE["detail"]))
    if _CLOUD_PROBE_CACHE["ok"] is False:
        return _item(
            "cloud_llm",
            "Cloud LLM API (Gemini / Gemma)",
            "warn",
            f"{_CLOUD_PROBE_CACHE['detail']} · Ollama will act as fallback.",
            "Check internet connectivity or GEMINI_API_KEY in Google AI Studio.",
        )
    return _item("cloud_llm", "Cloud LLM API (Gemini / Gemma)", "ok", f"API key configured · cascade: {models_str}")


def _model_present(target: str, available: set[str]) -> bool:
    t = target.strip()
    if not t:
        return False
    if t in available or f"{t}:latest" in available:
        return True
    base = t.split(":", 1)[0]
    return any(m == base or m.startswith(f"{base}:") for m in available)


def _check_ollama(settings: Settings, http_get_json: HttpGetJson) -> dict[str, str]:
    parts = urlsplit(settings.ollama_url)
    tags_url = urlunsplit((parts.scheme, parts.netloc, "/api/tags", "", ""))
    try:
        data = http_get_json(tags_url, None, 2)
        names = {str(m.get("name") or "").strip() for m in (data.get("models") or []) if m.get("name")}
        has_chat = _model_present(settings.ollama_model, names)
        has_embed = _model_present(settings.ollama_embed_model, names)
        if has_chat and has_embed:
            return _item(
                "ollama",
                "Local Ollama (Host Fallback + Embed)",
                "ok",
                f"Online · chat: {settings.ollama_model} · embed: {settings.ollama_embed_model}",
            )
        missing = [m for ok, m in ((has_chat, settings.ollama_model), (has_embed, settings.ollama_embed_model)) if not ok]
        return _item(
            "ollama",
            "Local Ollama (Host Fallback + Embed)",
            "warn",
            f"Online, missing model(s): {', '.join(missing)}",
            f"Run on host: `ollama pull {missing[0]}`",
        )
    except Exception as exc:
        status = "warn" if settings.cloud_api_key else "error"
        return _item(
            "ollama",
            "Local Ollama (Host Fallback + Embed)",
            status,
            f"Not reachable at {parts.netloc} ({exc})",
            "Start Ollama on host (`ollama serve`) so fallback LLM & RAG embeddings work.",
        )


def _check_rag_cache(settings: Settings) -> dict[str, str]:
    if not settings.rag_cache_path.exists():
        return _item(
            "rag_cache",
            "RAG Profile Embeddings Cache",
            "warn",
            "Cache not built yet (auto-builds on first Applier run).",
        )
    try:
        raw = json.loads(settings.rag_cache_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            chunks = raw.get("vectors") if "vectors" in raw else raw.get("chunks")
        else:
            chunks = raw
        count = len(chunks) if isinstance(chunks, (list, dict)) else 0
        return _item("rag_cache", "RAG Profile Embeddings Cache", "ok", f"{count} embedded profile/resume chunk(s)")
    except Exception as exc:
        return _item("rag_cache", "RAG Profile Embeddings Cache", "warn", f"Unreadable cache ({exc}); will rebuild.")


def _check_playwright_env(settings: Settings) -> dict[str, str]:
    pw_ok = importlib.util.find_spec("playwright") is not None
    display = os.getenv("DISPLAY", "").strip()
    pw_path = Path(os.getenv("PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / ".cache" / "ms-playwright")))
    browsers_ok = pw_path.exists()

    lock_busy = False
    try:
        fd = settings.browser_lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
        except BlockingIOError:
            lock_busy = True
        finally:
            fd.close()
    except OSError:
        pass

    lock_txt = "browser lock: BUSY" if lock_busy else "browser lock: free"
    if not pw_ok:
        return _item(
            "playwright",
            "Playwright & Display",
            "error",
            "playwright package not installed in current Python.",
            "Run inside container via `docker compose up -d --build`.",
        )
    if not browsers_ok:
        return _item(
            "playwright",
            "Playwright & Display",
            "warn",
            f"Browsers dir not found at {pw_path} · DISPLAY={display or 'unset'} · {lock_txt}",
        )
    if not settings.headless and not display:
        return _item(
            "playwright",
            "Playwright & Display",
            "warn",
            f"HEADLESS=false but DISPLAY is unset · {lock_txt}",
            "Container sets DISPLAY=:99 via Xvfb.",
        )
    return _item(
        "playwright",
        "Playwright & Display",
        "ok",
        f"Playwright ready · DISPLAY={display or 'headless'} · {lock_txt}",
    )


def _check_cron() -> dict[str, str]:
    cron_file = Path("/etc/cron.d/naukri-bot")
    cron_running = False
    try:
        for proc_comm in Path("/proc").glob("[0-9]*/comm"):
            try:
                if proc_comm.read_text(encoding="utf-8").strip() in ("cron", "crond"):
                    cron_running = True
                    break
            except OSError:
                continue
    except OSError:
        pass

    if cron_file.exists() and cron_running:
        return _item(
            "cron",
            "Cron Scheduler (Asia/Kolkata)",
            "ok",
            "Active (09:00 Updater+Scraper · 21:00 Fallback · 00:00 Applier)",
        )
    if cron_file.exists():
        return _item("cron", "Cron Scheduler (Asia/Kolkata)", "warn", "Cron file present, daemon not detected.")
    return _item(
        "cron",
        "Cron Scheduler (Asia/Kolkata)",
        "warn",
        "Dashboard running outside container cron (manual buttons still work).",
    )


def collect_dependency_status(
    settings: Settings,
    live_check: bool = False,
    http_get_json: HttpGetJson | None = None,
) -> dict[str, Any]:
    """Inspect all runtime dependencies and return structured health summary."""
    getter = http_get_json or _default_http_get_json
    items = [
        _check_naukri_session(settings),
        _check_profile(settings),
        _check_resume(settings),
        _check_database(settings),
        _check_cloud_llm(settings, live_check=live_check, http_get_json=getter),
        _check_ollama(settings, http_get_json=getter),
        _check_rag_cache(settings),
        _check_playwright_env(settings),
        _check_cron(),
    ]
    ok_count = sum(1 for it in items if it["status"] == "ok")
    warn_count = sum(1 for it in items if it["status"] == "warn")
    error_count = sum(1 for it in items if it["status"] == "error")
    return {
        "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "ok": ok_count,
        "warn": warn_count,
        "error": error_count,
        "total": len(items),
        "ready": error_count == 0,
        "items": items,
    }


def verify_naukri_login_live(settings: Settings) -> dict[str, Any]:
    """Open Naukri profile page with persistent browser profile to confirm logged-in session."""
    if not settings.auth_dir.exists():
        raise RuntimeError("Browser profile missing. Run `docker compose exec naukri-bot python /app/main.py auth` first.")

    from playwright.sync_api import sync_playwright

    checked_at = datetime.now().astimezone().isoformat(timespec="seconds")
    result: dict[str, Any] = {"status": "login_required", "checked_at": checked_at, "url": "", "detail": ""}

    with browser_session_lock(settings):
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(settings.auth_dir),
                headless=settings.headless,
                viewport={"width": 1440, "height": 1000},
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_default_timeout(settings.action_timeout_ms)
            page.set_default_navigation_timeout(settings.navigation_timeout_ms)
            try:
                page.goto(settings.profile_url, wait_until="domcontentloaded", timeout=settings.navigation_timeout_ms)
                page.wait_for_timeout(3500)
                cur_url = page.url or ""
                result["url"] = cur_url
                login_btn_visible = False
                try:
                    login_btn_visible = page.locator("#login_Layer, a[title='Jobseeker Login']").first.is_visible()
                except Exception:
                    login_btn_visible = False

                if "login" in cur_url.lower() or login_btn_visible:
                    result["status"] = "login_required"
                    result["detail"] = "Redirected to Naukri login; sign in via `main.py auth` + noVNC :6080."
                else:
                    result["status"] = "logged_in"
                    result["detail"] = "Profile page loaded cleanly without login redirect."
            finally:
                ctx.close()

    cache_path = settings.data_dir / "login_check.json"
    tmp = cache_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(result, indent=2), encoding="utf-8")
    tmp.replace(cache_path)
    return result
