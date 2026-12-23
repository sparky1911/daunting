"""Playwright Naukri job applier orchestrating side-pane questions and 3-band review logging."""

from __future__ import annotations

from datetime import datetime, timezone
import random
import time
from typing import Any

from bot.config import Settings, browser_session_lock, setup_logger
from bot.job_filter import filter_pending_jobs
from bot.naukri_drawer import (
    CHATBOT_ERROR_MARKERS,
    apply_widget_answer,
    click_drawer_advance,
    find_visible_drawer,
    inspect_drawer_now,
    is_application_confirmed,
    is_drawer_completion_text,
    page_has_captcha_or_login,
    wait_for_drawer_ready,
)
from bot.rag import LocalProfileRAG
from bot.scraper import _goto_with_retry, is_network_error
from bot.solver import QuestionInput, QuestionSolver, load_profile
from bot.storage import BotStore


def _save_artifacts(page: Any, settings: Settings, app_id: int, label: str, drawer: Any = None) -> tuple[str, str]:
    settings.artifacts_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    shot_path = settings.artifacts_dir / f"app_{app_id}_{label}_{stamp}.png"
    dom_path = settings.artifacts_dir / f"app_{app_id}_{label}_{stamp}.html"

    shot_str = ""
    try:
        page.screenshot(path=str(shot_path), full_page=False)
        shot_str = shot_path.name
    except Exception:
        pass

    dom_str = ""
    if drawer is not None:
        try:
            html = drawer.evaluate("el => el.outerHTML")
            dom_path.write_text(html, encoding="utf-8")
            dom_str = dom_path.name
        except Exception:
            pass
    return shot_str, dom_str


def _find_apply_button(page: Any) -> Any | None:
    for cand in (
        page.locator("#apply-button").first,
        page.get_by_role("button", name="Apply", exact=True).first,
    ):
        try:
            if cand.count() > 0 and cand.is_visible():
                return cand
        except Exception:
            continue
    return None


def _wait_after_apply_click(page: Any, apply_btn: Any | None = None) -> tuple[Any | None, bool]:
    for step in range(16):
        page.wait_for_timeout(500)
        drawer = find_visible_drawer(page)
        if drawer is not None:
            return drawer, False
        if is_application_confirmed(page):
            return None, True
        if step == 7 and apply_btn is not None:
            try:
                if apply_btn.is_visible() and apply_btn.is_enabled():
                    apply_btn.click()
            except Exception:
                pass
    return None, False


def _solve_drawer_loop(
    page: Any,
    settings: Settings,
    store: BotStore,
    solver: QuestionSolver,
    app_id: int,
    job_id: int | None,
    job_url: str,
    job_title: str,
    company: str,
    jd_context: str,
    dry_run: bool,
    interactive: bool,
    max_questions: int,
    log: Any,
) -> str:
    last_q_seen = ""
    same_q_repeats = 0
    questions_answered = 0
    rule_count = 0
    llm_count = 0

    def _finish(status: str, category: str = "", msg: str = "", shot: str = "", dom: str = "") -> str:
        return store.finish_application(
            app_id=app_id,
            job_id=job_id,
            status=status,
            failure_category=category,
            error_message=msg,
            screenshot_path=shot,
            dom_dump_path=dom,
            job_title=job_title,
            company=company,
        )

    def _finish_after_drawer() -> str:
        if questions_answered > 0:
            log.info("  QA summary: %d answered (%d deterministic rule, %d LLM)", questions_answered, rule_count, llm_count)
            return _finish("APPLIED_QA")
        if is_application_confirmed(page):
            return _finish("DIRECT_APPLIED")
        shot, _ = _save_artifacts(page, settings, app_id, "drawer_closed_unconfirmed")
        return _finish("FAILED", "UNCONFIRMED_APPLY", "Drawer closed with 0 questions answered and no Applied confirmation", shot)

    for _step in range(max_questions):
        if is_application_confirmed(page):
            return _finish_after_drawer()

        drawer = find_visible_drawer(page)
        if drawer is None:
            return _finish_after_drawer()

        inspected = wait_for_drawer_ready(page)
        if inspected is None:
            return _finish_after_drawer()

        wtype = inspected.get("widgetType", "unknown")
        q_text = (inspected.get("questionText") or "").strip()
        options = tuple(inspected.get("options") or ())

        if wtype == "unknown" or not q_text:
            if is_drawer_completion_text(q_text):
                for _ in range(6):
                    page.wait_for_timeout(500)
                    if is_application_confirmed(page) or find_visible_drawer(page) is None:
                        break
                return _finish_after_drawer()
            if is_application_confirmed(page):
                return _finish_after_drawer()
            shot, dom = _save_artifacts(page, settings, app_id, "unsupported_widget", drawer=drawer)
            return _finish("FAILED", "UNSUPPORTED_WIDGET", f"Unsupported widget={wtype!r} question={q_text[:80]!r}", shot, dom)

        q_low = q_text.lower()
        if any(err in q_low for err in CHATBOT_ERROR_MARKERS):
            shot, dom = _save_artifacts(page, settings, app_id, "chatbot_error", drawer=drawer)
            return _finish("FAILED", "CHATBOT_ERROR", f"Naukri chatbot displayed error: {q_text}", shot, dom)

        if q_text == last_q_seen:
            same_q_repeats += 1
            if same_q_repeats >= 3:
                shot, dom = _save_artifacts(page, settings, app_id, "question_stuck", drawer=drawer)
                return _finish("FAILED", "QUESTION_STUCK", f"Drawer stayed on same question: {q_text[:80]}", shot, dom)
            page.wait_for_timeout(1200)
            continue
        same_q_repeats = 0
        last_q_seen = q_text

        q_input = QuestionInput(q_text, wtype, options, job_context=jd_context)
        ans = solver.answer_question(q_input)
        used_model = ans.model_used or solver.model
        source_tag = "DETERMINISTIC_RULE" if ans.source == "rule" else f"LLM ({used_model})"
        reason_for_log = ans.reason if ans.source == "rule" else f"[{used_model}] {ans.reason}"

        log.info("  Q (%s): %s -> A [%s | conf=%.2f | %s]: %s", wtype, q_text, source_tag, ans.confidence, ans.reason, ans.answer_text)
        store.log_qa(
            app_id, q_text, wtype, options, ans.source, ans.option_index,
            ans.answer_text, ans.confidence, ans.needs_human, ans.flagged_for_review, reason_for_log,
        )

        if ans.flagged_for_review:
            store.add_review_question(
                app_id=app_id, job_url=job_url, job_title=job_title,
                question_text=q_text, widget_type=wtype, options=options,
                suggested_answer=ans.answer_text, confidence=ans.confidence,
            )

        if ans.needs_human:
            shot, dom = _save_artifacts(page, settings, app_id, "needs_human", drawer=drawer)
            return _finish("NEEDS_HUMAN", "LOW_CONFIDENCE_OR_CONSTRAINT", f"Q: {q_text} | Reason: {ans.reason}", shot, dom)

        if dry_run and not interactive:
            shot, _ = _save_artifacts(page, settings, app_id, "dry_run_preview", drawer=drawer)
            return _finish("DRY_RUN_READY", "", "Stopped before clicking widget in --dry-run", shot)

        if not apply_widget_answer(drawer, inspected, ans.option_index, ans.answer_text):
            shot, dom = _save_artifacts(page, settings, app_id, "apply_widget_failed", drawer=drawer)
            return _finish("FAILED", "WIDGET_INTERACTION_FAILED", f"Could not fill widget={wtype}", shot, dom)

        questions_answered += 1
        if ans.source == "rule":
            rule_count += 1
        else:
            llm_count += 1

        page.wait_for_timeout(1200)
        if is_application_confirmed(page) or find_visible_drawer(page) is None:
            return _finish_after_drawer()

        after_inspected = inspect_drawer_now(page)
        if after_inspected is None or is_application_confirmed(page):
            return _finish_after_drawer()
        after_q = (after_inspected.get("questionText") or "").strip()
        if after_q and after_q != q_text:
            continue

        if interactive:
            print(f"  Q: {q_text}\n  A ({ans.source}, conf={ans.confidence:.2f}): {ans.answer_text}")
            if input("  Press Enter to click Save (or 'q' to stop): ").strip().lower() == "q":
                shot, _ = _save_artifacts(page, settings, app_id, "interactive_stopped", drawer=drawer)
                return _finish("DRY_RUN_READY", "", "User aborted in interactive review", shot)

        if not click_drawer_advance(drawer):
            if is_application_confirmed(page) or find_visible_drawer(page) is None:
                return _finish_after_drawer()
            shot, dom = _save_artifacts(page, settings, app_id, "save_button_not_enabled", drawer=drawer)
            return _finish("FAILED", "SAVE_BUTTON_DISABLED", "Filled widget but Save button stayed disabled", shot, dom)

        page.wait_for_timeout(1500)

    shot, dom = _save_artifacts(page, settings, app_id, "max_questions_exceeded", drawer=find_visible_drawer(page))
    return _finish("FAILED", "MAX_QUESTIONS_EXCEEDED", f"Exceeded {max_questions} steps", shot, dom)


def process_job_url(
    page: Any,
    settings: Settings,
    job_url: str,
    solver: QuestionSolver,
    store: BotStore,
    job_id: int | None = None,
    job_title: str = "",
    company: str = "",
    job_description: str = "",
    dry_run: bool = False,
    interactive: bool = False,
    max_questions: int = 20,
) -> str:
    """Open a Naukri job page, detect direct vs. side-pane apply, and solve questions."""
    log = setup_logger(settings, "naukri-applier")
    try:
        _goto_with_retry(page, job_url, timeout_ms=settings.navigation_timeout_ms, log=log)
    except Exception as nav_exc:
        if is_network_error(nav_exc):
            log.warning("Network error navigating to %s (leaving queued): %s", job_url, nav_exc)
            return "NETWORK_SKIPPED"
        app_id = store.create_application(job_url=job_url, job_title=job_title, company=company, job_id=job_id)
        shot, _ = _save_artifacts(page, settings, app_id, "unexpected_error")
        return store.finish_application(
            app_id=app_id, job_id=job_id, status="FAILED", failure_category="EXCEPTION",
            error_message=str(nav_exc), screenshot_path=shot, job_title=job_title, company=company,
        )

    app_id = store.create_application(job_url=job_url, job_title=job_title, company=company, job_id=job_id)

    def _finish(status: str, category: str = "", msg: str = "", shot: str = "", dom: str = "") -> str:
        return store.finish_application(
            app_id=app_id, job_id=job_id, status=status, failure_category=category,
            error_message=msg, screenshot_path=shot, dom_dump_path=dom,
            job_title=job_title, company=company,
        )

    try:
        page.wait_for_timeout(2000)

        if not job_title:
            try:
                job_title = page.locator("h1").first.inner_text(timeout=2000).strip()
            except Exception:
                pass

        if page_has_captcha_or_login(page):
            shot, _ = _save_artifacts(page, settings, app_id, "auth_or_captcha")
            return _finish("NEEDS_HUMAN", "CAPTCHA_OR_AUTH", "Login prompt or CAPTCHA detected", shot)

        company_site_btn = page.get_by_role("button", name="Apply on company site").first
        if company_site_btn.count() > 0 and company_site_btn.is_visible():
            return _finish("SKIPPED_COMPANY_SITE")

        applied_badge = page.get_by_text("Applied", exact=True).first
        if applied_badge.count() > 0 and applied_badge.is_visible():
            return _finish("ALREADY_APPLIED")

        apply_btn = _find_apply_button(page)
        if apply_btn is None:
            try:
                body_low = page.locator("body").inner_text(timeout=2000).lower()
            except Exception:
                body_low = ""
            if any(tok in body_low for tok in ("no longer accepting", "job expired", "this job is closed")):
                return _finish("EXPIRED_OR_CLOSED", "EXPIRED", "Job posting is expired or closed")
            shot, _ = _save_artifacts(page, settings, app_id, "no_apply_button")
            return _finish("FAILED", "APPLY_BUTTON_MISSING", "Could not find visible Apply button", shot)

        apply_btn.scroll_into_view_if_needed()
        apply_btn.click()
        drawer, confirmed = _wait_after_apply_click(page, apply_btn=apply_btn)
        if drawer is None:
            if confirmed:
                return _finish("DIRECT_APPLIED")
            shot, _ = _save_artifacts(page, settings, app_id, "no_drawer_after_apply")
            return _finish("FAILED", "DRAWER_NOT_DETECTED", "Neither Applied confirmation nor side pane appeared", shot)

        jd_context = f"{job_title} @ {company}\n{job_description}".strip()
        return _solve_drawer_loop(
            page=page, settings=settings, store=store, solver=solver,
            app_id=app_id, job_id=job_id, job_url=job_url, job_title=job_title,
            company=company, jd_context=jd_context, dry_run=dry_run,
            interactive=interactive, max_questions=max_questions, log=log,
        )
    except Exception as exc:
        if is_network_error(exc):
            log.warning("Network error during apply on %s (leaving queued): %s", job_url, exc)
            store.delete_application(app_id)
            return "NETWORK_SKIPPED"
        shot, _ = _save_artifacts(page, settings, app_id, "unexpected_error")
        return _finish("FAILED", "EXCEPTION", str(exc), shot)


def build_solver(settings: Settings) -> QuestionSolver:
    profile = load_profile(settings.profile_path)
    rag = LocalProfileRAG(
        profile=profile,
        embed_url=settings.ollama_embed_url,
        embed_model=settings.ollama_embed_model,
        cache_path=settings.rag_cache_path,
        resume_pdf=settings.resume_path,
    )
    return QuestionSolver(
        profile=profile,
        model=settings.ollama_model,
        ollama_url=settings.ollama_url,
        cloud_api_url=settings.cloud_api_url,
        cloud_api_key=settings.cloud_api_key,
        cloud_models=settings.cloud_models,
        cloud_timeout_seconds=settings.cloud_timeout_seconds,
        auto_submit_threshold=settings.confidence_auto_submit,
        min_plausible_threshold=settings.confidence_min_plausible,
        rag=rag,
    )


def run_applier_batch(
    settings: Settings,
    single_url: str | None = None,
    dry_run: bool | None = None,
    interactive: bool = False,
) -> dict[str, int]:
    """Process queued NAUKRI_EASY_APPLY jobs newest-first after screening irrelevant ones."""
    log = setup_logger(settings, "naukri-applier")
    if not settings.auth_dir.exists():
        raise RuntimeError("Browser profile missing. Run `python main.py auth` first.")

    effective_dry_run = settings.applier_dry_run if dry_run is None else dry_run
    if not single_url:
        filter_pending_jobs(settings)

    solver = build_solver(settings)
    summary: dict[str, int] = {}

    with BotStore(settings.db_path) as store:
        daily_cap = 0 if single_url else settings.daily_apply_limit
        applied_today = store.count_applied_today() if daily_cap > 0 else 0
        if daily_cap > 0 and applied_today >= daily_cap:
            log.info("Daily apply limit already reached (%d/%d today); skipping batch.", applied_today, daily_cap)
            return summary

        if single_url:
            existing_job = store.get_job_by_url(single_url)
            jobs = [
                existing_job
                if existing_job is not None
                else {"id": None, "url": single_url, "title": "", "company": "", "job_description": ""}
            ]
        else:
            # Ordered highest fit_score first so top jobs always consume today's daily quota first.
            jobs = store.list_pending_easy_apply_jobs(limit=0)
        if not jobs:
            log.info("No pending NAUKRI_EASY_APPLY jobs in queue.")
            return summary

        from playwright.sync_api import sync_playwright

        deadline = time.monotonic() + (settings.max_apply_minutes * 60.0) if settings.max_apply_minutes > 0 else None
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
                    consecutive_network_errors = 0
                    submitted_this_run = 0
                    for idx, job in enumerate(jobs, start=1):
                        if not single_url and settings.max_applications_per_run > 0 and idx > settings.max_applications_per_run:
                            log.info("Reached MAX_APPLICATIONS_PER_RUN=%d; leaving remaining jobs queued.", settings.max_applications_per_run)
                            break
                        if daily_cap > 0 and (applied_today + submitted_this_run) >= daily_cap:
                            log.info("Reached daily limit (%d/%d applications today); remaining lower-score jobs stay queued.", applied_today + submitted_this_run, daily_cap)
                            break
                        if deadline is not None and time.monotonic() >= deadline:
                            log.info("Reached MAX_APPLY_MINUTES=%d; leaving remaining jobs queued.", settings.max_apply_minutes)
                            break
                        status = process_job_url(
                            page=page, settings=settings, job_url=job["url"],
                            solver=solver, store=store, job_id=job.get("id"),
                            job_title=job.get("title", ""), company=job.get("company", ""),
                            job_description=job.get("job_description", ""),
                            dry_run=effective_dry_run, interactive=interactive,
                        )
                        summary[status] = summary.get(status, 0) + 1
                        if status in ("DIRECT_APPLIED", "APPLIED_QA"):
                            submitted_this_run += 1
                        log.info("[%d/%d] (fit=%s) %s: %s", idx, len(jobs), job.get("fit_score", "-"), status, job["url"])
                        if status == "NETWORK_SKIPPED":
                            consecutive_network_errors += 1
                            if consecutive_network_errors >= 5:
                                log.error(
                                    "Aborting apply batch after %d consecutive network failures; remaining jobs stay queued.",
                                    consecutive_network_errors,
                                )
                                break
                        else:
                            consecutive_network_errors = 0
                        if idx < len(jobs):
                            time.sleep(random.uniform(4.0, 9.0))
                finally:
                    ctx.close()

    log.info("Apply batch finished: %s", summary)
    return summary
