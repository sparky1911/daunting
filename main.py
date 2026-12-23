#!/usr/bin/env python3
"""Unified CLI orchestrator for Final Naukri Bot (updater, scraper, applier, auth, review)."""

from __future__ import annotations

import argparse
import json
import time

from bot.applier import run_applier_batch
from bot.config import Settings, browser_session_lock, load_settings, setup_logger
from bot.job_filter import filter_pending_jobs
from bot.scraper import run_scraper
from bot.storage import BotStore
from bot.updater import reconcile_missed_days, run_updater_slot


def run_auth_session(settings: Settings) -> None:
    """Open persistent Chromium browser for manual Naukri login (use noVNC :6080 in Docker)."""
    log = setup_logger(settings, "naukri-auth")
    from playwright.sync_api import sync_playwright

    with browser_session_lock(settings):
        settings.auth_dir.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(settings.auth_dir),
                headless=False,
                viewport={"width": 1440, "height": 1000},
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://www.naukri.com/", wait_until="domcontentloaded")
            log.info("If in Docker, open http://127.0.0.1:6080/vnc.html and complete login/OTP/CAPTCHA.")
            try:
                input("Press ENTER after Naukri login is complete...")
            except EOFError:
                while True:
                    time.sleep(30)
            ctx.close()
    log.info("Saved persistent browser profile at %s", settings.auth_dir)


def run_cli_review(settings: Settings) -> None:
    """Interactive terminal prompt to resolve pending uncertain questions into profile.json."""
    with BotStore(settings.db_path) as store:
        pending = store.list_review_questions("PENDING")
        if not pending:
            print("No pending review questions.")
            return
        print(f"Found {len(pending)} pending review question(s):\n")
        for item in pending:
            print(f"[{item['id']}] Job: {item['job_title']} ({item['job_url']})")
            print(f"  Question : {item['question_text']}")
            if item["options_json"] != "[]":
                print(f"  Options  : {item['options_json']}")
            print(f"  Suggested: {item['suggested_answer']} (conf={item['confidence']:.2f})")
            ans = input("  Enter canonical answer (or Enter to accept suggested, 's' to skip, 'd' to dismiss): ").strip()
            if ans.lower() == "s":
                continue
            if ans.lower() == "d":
                store.resolve_review_question(item["id"], "", dismiss=True)
                print("  Dismissed.\n")
                continue
            final_ans = ans or item["suggested_answer"]
            store.resolve_review_question(item["id"], final_ans, profile_path=settings.profile_path)
            print(f"  Saved to profile.json faq_overrides: {final_ans}\n")


def print_report(settings: Settings) -> None:
    with BotStore(settings.db_path) as store:
        scraper_data = store.get_scraper_overview(limit=10)
        applier_data = store.get_applier_overview(limit=20)
        print("=== Scraper Overview ===")
        print(json.dumps(scraper_data["by_type"], indent=2))
        print(json.dumps(scraper_data["by_apply_status"], indent=2))
        print("\n=== Applier Overview ===")
        print(json.dumps(applier_data["counts"], indent=2))
        print(f"Pending review questions: {len(applier_data['pending_reviews'])}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Final Naukri Bot CLI")
    parser.add_argument(
        "command",
        choices=["auth", "morning", "evening", "reconcile", "scrape", "filter", "apply", "scrape-and-apply", "flush", "review", "report"],
    )
    parser.add_argument("--url", help="Single job URL for `apply`")
    parser.add_argument("--days", type=int, default=None, help="Retention age in days for `flush` (default from JOB_RETENTION_DAYS)")
    parser.add_argument("--dry-run", action="store_true", help="Do not click final widgets on `apply`")
    parser.add_argument("--interactive", action="store_true", help="Confirm each Save step in `apply`")
    parser.add_argument("--recommended-only", action="store_true", help="Only scrape Recommended Jobs tabs")
    parser.add_argument("--search-only", action="store_true", help="Only scrape search URL pages")
    args = parser.parse_args(argv)

    settings = load_settings()
    if args.command == "auth":
        run_auth_session(settings)
    elif args.command == "morning":
        run_updater_slot(settings, "morning")
    elif args.command == "evening":
        run_updater_slot(settings, "evening")
    elif args.command == "reconcile":
        reconcile_missed_days(settings)
    elif args.command == "scrape":
        include_search = not args.recommended_only
        include_rec = None if not args.search_only else False
        run_scraper(settings, include_search=include_search, include_recommended=include_rec)
    elif args.command == "filter":
        print(json.dumps(filter_pending_jobs(settings), indent=2))
    elif args.command == "apply":
        run_applier_batch(
            settings,
            single_url=args.url,
            dry_run=True if args.dry_run else None,
            interactive=args.interactive,
        )
    elif args.command == "scrape-and-apply":
        run_scraper(settings)
        run_applier_batch(settings, dry_run=True if args.dry_run else None, interactive=args.interactive)
    elif args.command == "flush":
        days = settings.job_retention_days if args.days is None else args.days
        with BotStore(settings.db_path) as store:
            deleted = store.flush_old_jobs(days=days)
        print(json.dumps({"flushed_jobs": deleted, "retention_days": days}))
    elif args.command == "review":
        run_cli_review(settings)
    elif args.command == "report":
        print_report(settings)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
