#!/usr/bin/env python3
"""Unit tests for final-naukri-bot storage, 3-band solver, review loop, and scraper URLs."""

from __future__ import annotations

from dataclasses import fields as dataclass_fields
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot.applier import process_job_url
from bot.config import (
    SETTING_SPECS,
    Settings,
    get_settings_schema,
    get_settings_view,
    load_settings,
    save_settings_overrides,
)
from bot.health import collect_dependency_status
from bot.job_filter import check_title_rejection, filter_pending_jobs
from bot.naukri_drawer import DRAWER_SELECTORS, INSPECT_DRAWER_JS, is_drawer_completion_text
from bot.scraper import (
    BLOCKED_SCRAPER_RESOURCE_TYPES,
    EXTRACT_RECOMMENDED_CARDS_JS,
    _goto_with_retry,
    _install_asset_blocker,
    clean_company_name,
    filter_listings_by_max_age,
    get_page_url,
    is_network_error,
    merge_unique_listings,
    normalize_job_identity,
    parse_posted_age_days,
)
from bot.solver import QuestionInput, QuestionSolver
from bot.storage import BotStore, _INITIALIZED_DBS
from bot.updater import daily_paths, reconcile_missed_days, run_updater_slot
from dashboard.tasks import DashboardTaskRunner


BASE_PROFILE = {
    "name": "Shashank Vikram Singh",
    "total_experience_years": 3.1,
    "notice_period_days": 0,
    "notice_period_label": "Immediate / Available now",
    "current_ctc_lpa": 18.4,
    "current_fixed_ctc_lpa": 14.0,
    "expected_ctc_lpa": 20.0,
    "min_fixed_ctc_lpa": 16.0,
    "employment_status_note": "Currently not employed; ready immediately.",
    "current_location": "Lucknow",
    "github_url": "https://github.com/sparky1911",
    "linkedin_url": "https://www.linkedin.com/in/shashankvikram/",
    "constraints": {
        "willing_to_relocate_outside_preferred": True,
        "willing_5_day_work_week": True,
        "willing_6_day_work_week": False,
        "willing_night_shifts": True,
    },
    "skills_years": {"go": 3.1, "python": 3.0},
    "faq_overrides": {},
}


class PipelineTests(unittest.TestCase):
    def test_scraper_pagination_url(self) -> None:
        base = "https://www.naukri.com/golang-jobs?k=golang&jobAge=1"
        self.assertEqual(get_page_url(base, 1), base)
        self.assertEqual(get_page_url(base, 3), "https://www.naukri.com/golang-jobs-3?k=golang&jobAge=1")
        self.assertEqual(
            get_page_url("https://www.naukri.com/golang-jobs-2?k=golang", 4),
            "https://www.naukri.com/golang-jobs-4?k=golang",
        )
        merged = merge_unique_listings(
            [{"title": "Rec1", "company": "A", "url": "https://naukri.com/1"}],
            [
                {"title": "SearchDup", "company": "A", "url": "https://naukri.com/1"},
                {"title": "Search2", "company": "B", "url": "https://naukri.com/2"},
            ],
        )
        self.assertEqual([m["title"] for m in merged], ["Rec1", "Search2"])

    def test_newest_first_queue_and_terminal_status_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = BotStore(Path(tmpdir) / "naukri.db")
            try:
                old_id = store.upsert_scraped_job(
                    "Old Easy Job", "Acme", "https://naukri.com/job-old",
                    "NAUKRI_EASY_APPLY", "JD old", scraped_at="2026-12-16T21:00:00+05:30",
                )
                store.upsert_scraped_job(
                    "Company Job", "WorkdayCo", "https://naukri.com/job-comp",
                    "COMPANY_SITE", "JD comp", scraped_at="2026-12-17T21:00:00+05:30",
                )
                new_id = store.upsert_scraped_job(
                    "New Easy Job", "Beta", "https://naukri.com/job-new",
                    "NAUKRI_EASY_APPLY", "JD new", scraped_at="2026-12-17T21:05:00+05:30",
                )
                pending = store.list_pending_easy_apply_jobs(limit=0)
                self.assertEqual([j["id"] for j in pending], [new_id, old_id])

                # Once applied, re-scraping the same URL must keep APPLIED_QA
                store.update_job_apply_status(new_id, "APPLIED_QA")
                store.upsert_scraped_job(
                    "New Easy Job", "Beta", "https://naukri.com/job-new",
                    "NAUKRI_EASY_APPLY", "JD new updated", scraped_at="2026-12-18T21:00:00+05:30",
                )
                pending_after = store.list_pending_easy_apply_jobs(limit=10)
                self.assertEqual([j["id"] for j in pending_after], [old_id])
            finally:
                store.close()

    def test_three_band_confidence_and_review_to_faq_override(self) -> None:
        def fake_transport(_url: str, payload: dict) -> dict:
            q = payload["messages"][1]["content"].lower()
            if "plausible" in q:
                ans = {"answer_text": "Yes, comfortable with on-call rotations.", "confidence": 0.60, "needs_human": False, "reason": "Plausible"}
            elif "uncertain" in q:
                ans = {"answer_text": "Unsure", "confidence": 0.30, "needs_human": False, "reason": "Too uncertain"}
            elif "years" in q:
                ans = {"answer_text": "Yes", "confidence": 0.90, "needs_human": False, "reason": "Bad yes"}
            else:
                ans = {"answer_text": "Built Go microservices at ICICI Securities.", "confidence": 0.92, "needs_human": False, "reason": "High conf"}
            return {"message": {"content": json.dumps(ans)}}

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            profile_path = tmp / "profile.json"
            profile_path.write_text(json.dumps(BASE_PROFILE), encoding="utf-8")
            store = BotStore(tmp / "naukri.db")
            try:
                solver = QuestionSolver(BASE_PROFILE, transport=fake_transport)

                # Deterministic 5-day WFO rule
                five_day = solver.answer_question(QuestionInput("Are you ready to work 5 days week in office?", "radio", ("Yes", "No")))
                self.assertEqual(five_day.source, "rule")
                self.assertEqual(five_day.option_index, 0)

                # Guardrail rejects 'Yes' on 'How many years...' text question
                bad_years = solver.answer_question(QuestionInput("How many years of experience do you have in Kafka?", "textarea"))
                self.assertTrue(bad_years.needs_human)

                # Band 1: >= 0.80 -> auto submit, not flagged
                high = solver.answer_question(QuestionInput("Describe your Go backend work?", "textarea"))
                self.assertFalse(high.needs_human)
                self.assertFalse(high.flagged_for_review)

                # Band 2: 0.45..0.79 -> submit plausible answer AND flag for review
                mid = solver.answer_question(QuestionInput("Are you okay with plausible on-call rotation?", "textarea"))
                self.assertFalse(mid.needs_human)
                self.assertTrue(mid.flagged_for_review)

                # Band 3: < 0.45 -> pause AND flag for review
                low = solver.answer_question(QuestionInput("An uncertain domain compliance question?", "textarea"))
                self.assertTrue(low.needs_human)
                self.assertTrue(low.flagged_for_review)

                # Save flagged mid-confidence question, resolve it, and verify profile.json rule picks it up
                rev_id = store.add_review_question(
                    None,
                    "https://naukri.com/job-1",
                    "Backend Engineer",
                    "Are you okay with plausible on-call rotation?",
                    "textarea",
                    (),
                    mid.answer_text,
                    mid.confidence,
                )
                store.resolve_review_question(rev_id, "Yes, comfortable with occasional on-call rotations.", profile_path=profile_path)
                self.assertEqual(len(store.list_review_questions("PENDING")), 0)

                updated_profile = json.loads(profile_path.read_text(encoding="utf-8"))
                reloaded_solver = QuestionSolver(updated_profile, transport=fake_transport)
                replay = reloaded_solver.answer_question(QuestionInput("Are you okay with plausible on-call rotation?", "textarea"))
                self.assertEqual(replay.source, "rule")
                self.assertEqual(replay.confidence, 1.0)
                self.assertEqual(replay.answer_text, "Yes, comfortable with occasional on-call rotations.")
            finally:
                store.close()

    def test_reconcile_does_not_backfill_before_start_date(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            s = Settings(
                root=root,
                data_dir=root / "data",
                log_dir=root / "logs",
                auth_dir=root / "auth" / "browser-profile",
                artifacts_dir=root / "artifacts",
                db_path=root / "data" / "naukri.db",
                profile_path=root / "data" / "profile.json",
                rag_cache_path=root / "data" / "rag_cache.json",
                browser_lock_path=root / "data" / "browser.lock",
            )
            s.data_dir.mkdir(parents=True, exist_ok=True)
            s.log_dir.mkdir(parents=True, exist_ok=True)
            reconcile_missed_days(s)
            self.assertTrue((s.data_dir / "updater_started.txt").exists())
            runs_file = s.log_dir / "runs.jsonl"
            self.assertFalse(runs_file.exists())

    def test_cloud_cascade_and_ollama_fallback(self) -> None:
        calls: list[str] = []

        def fake_cloud(_url: str, _key: str, payload: dict, _timeout: int) -> dict:
            m = payload["model"]
            calls.append(m)
            if m == "gemini-3.5-flash-lite":
                raise RuntimeError("HTTP 429 rate limited")
            if m == "gemma-4-31b-it":
                return {
                    "choices": [{
                        "message": {
                            "content": "```json\n{\"answer_text\": \"Built Go APIs on AWS.\", \"confidence\": 0.91, \"needs_human\": false, \"reason\": \"Gemma ok\"}\n```"
                        }
                    }]
                }
            raise RuntimeError("Unexpected model")

        def fake_ollama(_url: str, _payload: dict) -> dict:
            calls.append("qwen3.5:4b")
            return {
                "message": {
                    "content": json.dumps({"answer_text": "Ollama fallback.", "confidence": 0.85, "needs_human": False, "reason": "Local ok"})
                }
            }

        solver = QuestionSolver(
            BASE_PROFILE,
            cloud_api_key="test-key",
            cloud_models=("gemini-3.5-flash-lite", "gemma-4-31b-it"),
            cloud_transport=fake_cloud,
            transport=fake_ollama,
        )
        res = solver.answer_question(QuestionInput("Describe your cloud backend work.", "textarea"))
        self.assertEqual(res.model_used, "gemma-4-31b-it")
        self.assertEqual(res.answer_text, "Built Go APIs on AWS.")
        self.assertEqual(calls, ["gemini-3.5-flash-lite", "gemma-4-31b-it"])

        # When all cloud models fail, falls back cleanly to local Ollama
        calls.clear()

        def fail_all_cloud(_url: str, _key: str, payload: dict, _timeout: int) -> dict:
            calls.append(payload["model"])
            raise RuntimeError("Network down")

        solver_offline = QuestionSolver(
            BASE_PROFILE,
            cloud_api_key="test-key",
            cloud_models=("gemini-3.5-flash-lite", "gemma-4-31b-it"),
            cloud_transport=fail_all_cloud,
            transport=fake_ollama,
        )
        res2 = solver_offline.answer_question(QuestionInput("Describe your cloud backend work.", "textarea"))
        self.assertEqual(res2.model_used, "qwen3.5:4b")
        self.assertEqual(res2.answer_text, "Ollama fallback.")
        self.assertEqual(calls, ["gemini-3.5-flash-lite", "gemma-4-31b-it", "qwen3.5:4b"])

        # Transient HTTP 503 retries once on the same cloud model and succeeds
        calls.clear()
        attempts = 0

        def flaky_503(_url: str, _key: str, payload: dict, _timeout: int) -> dict:
            nonlocal attempts
            calls.append(payload["model"])
            attempts += 1
            if attempts == 1:
                raise urllib.error.HTTPError(_url, 503, "Service Unavailable", hdrs=None, fp=None)
            return {
                "choices": [{
                    "message": {
                        "content": json.dumps({"answer_text": "Recovered after 503.", "confidence": 0.9, "needs_human": False, "reason": "Retry ok"})
                    }
                }]
            }

        solver_retry = QuestionSolver(
            BASE_PROFILE,
            cloud_api_key="test-key",
            cloud_models=("gemini-3.5-flash-lite",),
            cloud_retry_delay=0.0,
            cloud_transport=flaky_503,
            transport=fake_ollama,
        )
        res3 = solver_retry.answer_question(QuestionInput("Describe your cloud backend work.", "textarea"))
        self.assertEqual(res3.model_used, "gemini-3.5-flash-lite")
        self.assertEqual(res3.answer_text, "Recovered after 503.")
        self.assertEqual(calls, ["gemini-3.5-flash-lite", "gemini-3.5-flash-lite"])

    def test_two_stage_job_relevance_filter(self) -> None:
        self.assertIsNotNone(check_title_rejection("Automation Test Engineer"))
        self.assertIsNotNone(check_title_rejection("Rust Systems Developer"))
        self.assertIsNotNone(check_title_rejection("SAP ABAP Consultant"))
        self.assertIsNone(check_title_rejection("Senior Backend Engineer - Go"))

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "data").mkdir(parents=True, exist_ok=True)
            (root / "logs").mkdir(parents=True, exist_ok=True)
            profile_path = root / "data" / "profile.json"
            profile_path.write_text(json.dumps(BASE_PROFILE), encoding="utf-8")
            db_path = root / "data" / "naukri.db"

            s = Settings(
                root=root,
                data_dir=root / "data",
                log_dir=root / "logs",
                auth_dir=root / "auth" / "browser-profile",
                artifacts_dir=root / "artifacts",
                db_path=db_path,
                profile_path=profile_path,
                rag_cache_path=root / "data" / "rag_cache.json",
                browser_lock_path=root / "data" / "browser.lock",
                cloud_api_key="test-key",
                cloud_models=("gemini-3.5-flash-lite",),
                relevance_batch_size=10,
            )

            store = BotStore(db_path)
            id_qa = store.upsert_scraped_job("Automation Test Engineer", "Infosys", "https://naukri.com/qa", "NAUKRI_EASY_APPLY", "Selenium QA")
            id_scala = store.upsert_scraped_job("Backend Engineer", "ScalaShop", "https://naukri.com/scala", "NAUKRI_EASY_APPLY", "Pure Scala + Akka + Spark")
            id_go = store.upsert_scraped_job("Backend Engineer - Go", "FinTech", "https://naukri.com/go", "NAUKRI_EASY_APPLY", "Go microservices, Redis, AWS")
            store.close()

            llm_batches: list[list[int]] = []

            def fake_filter_cloud(_url: str, _key: str, payload: dict, _timeout: int) -> dict:
                items = json.loads(payload["messages"][1]["content"].split("JOBS_TO_SCREEN:\n", 1)[1])
                llm_batches.append([it["id"] for it in items])
                decisions = []
                for it in items:
                    if it["id"] == id_scala:
                        decisions.append({"id": it["id"], "keep": False, "reason": "Pure Scala/Akka stack"})
                    else:
                        decisions.append({"id": it["id"], "keep": True, "reason": "Matches Go/AWS"})
                return {"choices": [{"message": {"content": json.dumps({"decisions": decisions})}}]}

            res = filter_pending_jobs(s, cloud_transport=fake_filter_cloud)
            self.assertEqual(res["skipped_title"], 1)
            self.assertEqual(res["skipped_llm"], 1)
            self.assertEqual(res["kept"], 1)
            self.assertEqual(llm_batches, [[id_go, id_scala]])

            store2 = BotStore(db_path)
            try:
                pending = store2.list_pending_easy_apply_jobs()
                self.assertEqual([j["id"] for j in pending], [id_go])
                # Running filter a second time makes 0 LLM calls because relevance_checked=1
                res_again = filter_pending_jobs(s, cloud_transport=fake_filter_cloud)
                self.assertEqual(res_again["checked"], 0)
                # Re-scraping the skipped URL preserves SKIPPED_IRRELEVANT
                store2.upsert_scraped_job("Automation Test Engineer", "Infosys", "https://naukri.com/qa", "NAUKRI_EASY_APPLY", "Selenium QA")
                self.assertEqual(store2.list_unfiltered_easy_apply_jobs(), [])
            finally:
                store2.close()

    def test_acid_rollback_on_profile_write_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db_path = tmp / "acid.db"
            bad_profile_dir = tmp / "not_a_file"
            bad_profile_dir.mkdir()
            (bad_profile_dir / "dummy").write_text("x", encoding="utf-8")

            with BotStore(db_path) as store:
                rev_id = store.add_review_question(
                    None, "https://naukri.com/j1", "Backend", "Some question?", "textarea", (), "Answer", 0.5
                )
                # Pointing profile_path to a directory triggers IsADirectoryError during read/write
                with self.assertRaises(IsADirectoryError):
                    store.resolve_review_question(rev_id, "Canonical", profile_path=bad_profile_dir)
                # SQLite update must have rolled back so review remains PENDING
                pending = store.list_review_questions("PENDING")
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0]["id"], rev_id)

    def test_scraper_helpers_and_non_apply_status_mapping(self) -> None:
        self.assertEqual(
            clean_company_name("Summit Consulting Services\nCompany rating\n3.3\n8 Reviews"),
            "Summit Consulting Services",
        )
        self.assertEqual(clean_company_name("   \n  Infosys  \n  3.9 "), "Infosys")
        self.assertTrue(is_network_error(RuntimeError("Page.goto: net::ERR_INTERNET_DISCONNECTED at https://naukri.com")))
        self.assertTrue(is_network_error(RuntimeError("Page.goto: net::ERR_NAME_NOT_RESOLVED at https://naukri.com")))
        self.assertFalse(is_network_error(TimeoutError("Locator.wait_for: Timeout 30000ms exceeded")))

        with tempfile.TemporaryDirectory() as tmpdir:
            with BotStore(Path(tmpdir) / "status.db") as store:
                store.upsert_scraped_job("Walk-in Drive", "Acme", "https://naukri.com/w1", "WALK_IN", "Venue details")
                store.upsert_scraped_job("Already Applied Role", "Beta", "https://naukri.com/a1", "ALREADY_APPLIED", "JD")
                store.upsert_scraped_job("Closed Role", "Gamma", "https://naukri.com/c1", "EXPIRED_OR_CLOSED", "Closed")

                rows = {
                    row["url"]: row["apply_status"]
                    for row in store.conn.execute("SELECT url, apply_status FROM jobs").fetchall()
                }
                self.assertEqual(rows["https://naukri.com/w1"], "SKIPPED_WALK_IN")
                self.assertEqual(rows["https://naukri.com/a1"], "ALREADY_APPLIED")
                self.assertEqual(rows["https://naukri.com/c1"], "EXPIRED_OR_CLOSED")
                self.assertTrue(store.is_job_scraped("https://naukri.com/w1"))
                self.assertTrue(store.is_job_scraped("https://naukri.com/a1"))
                self.assertTrue(store.is_job_scraped("https://naukri.com/c1"))
                self.assertEqual(store.list_pending_easy_apply_jobs(), [])

    def test_flush_old_jobs_and_requeue_preserves_applications(self) -> None:
        now = datetime.now(timezone.utc)
        old_ts = (now - timedelta(days=5)).isoformat(timespec="seconds")
        fresh_ts = (now - timedelta(days=1)).isoformat(timespec="seconds")

        with tempfile.TemporaryDirectory() as tmpdir:
            with BotStore(Path(tmpdir) / "flush.db") as store:
                old_id = store.upsert_scraped_job(
                    "Old Go Role", "OldCo", "https://naukri.com/old", "NAUKRI_EASY_APPLY", "JD", scraped_at=old_ts
                )
                fresh_id = store.upsert_scraped_job(
                    "Fresh Go Role", "NewCo", "https://naukri.com/fresh", "NAUKRI_EASY_APPLY", "JD", scraped_at=fresh_ts
                )
                app_id = store.create_application("https://naukri.com/old", "Old Go Role", "OldCo", job_id=old_id)
                store.finish_application(app_id, old_id, "FAILED", "EXCEPTION", "timeout")
                store.log_qa(app_id, "Notice period?", "text", (), "rule", None, "Immediate", 1.0, False, False, "Rule")

                self.assertIsNotNone(store.get_job_by_url("https://naukri.com/old"))
                self.assertTrue(store.requeue_job(old_id))
                requeued = store.get_job_by_url("https://naukri.com/old")
                self.assertEqual(requeued["apply_status"], "PENDING")
                self.assertEqual(requeued["apply_attempts"], 0)

                deleted = store.flush_old_jobs(days=3)
                self.assertEqual(deleted, 1)
                self.assertIsNone(store.get_job_by_url("https://naukri.com/old"))
                self.assertIsNotNone(store.get_job_by_url("https://naukri.com/fresh"))

                app_row = store.get_application(app_id)
                self.assertIsNotNone(app_row)
                self.assertIsNone(app_row["job_id"])
                qa_count = store.conn.execute("SELECT COUNT(*) FROM qa_logs").fetchone()[0]
                self.assertEqual(qa_count, 1)
                self.assertEqual(fresh_id, store.get_job_by_url("https://naukri.com/fresh")["id"])

    def test_dashboard_task_runner_single_flight(self) -> None:
        runner = DashboardTaskRunner()
        gate = threading.Event()
        entered = threading.Event()

        def slow_job() -> dict[str, int]:
            entered.set()
            gate.wait(timeout=2.0)
            return {"ok": 1}

        started, snap1 = runner.start("scraper", slow_job, detail="manual")
        self.assertTrue(started)
        self.assertEqual(snap1["status"], "running")
        self.assertTrue(entered.wait(timeout=1.0))

        started_second, snap2 = runner.start("applier", lambda: {"ok": 2})
        self.assertFalse(started_second)
        self.assertEqual(snap2["active_task"], "scraper")

        gate.set()
        if runner._thread is not None:
            runner._thread.join(timeout=2.0)
        final_snap = runner.snapshot()
        self.assertEqual(final_snap["status"], "idle")
        self.assertEqual(final_snap["last_task"], "scraper")
        self.assertEqual(final_snap["last_result"], {"ok": 1})
        self.assertEqual(final_snap["last_error"], "")

    def test_goto_with_retry_timeout_fallback_to_commit(self) -> None:
        calls: list[tuple[str, int]] = []

        class FakePage:
            def goto(self, url: str, wait_until: str, timeout: int) -> None:
                calls.append((wait_until, timeout))
                if wait_until == "domcontentloaded":
                    raise TimeoutError("Page.goto: Timeout 60000ms exceeded.")

        log = logging.getLogger("test-goto")
        with patch("bot.scraper.time.sleep"):
            _goto_with_retry(FakePage(), "https://www.naukri.com/mnjuser/recommendedjobs", 60000, log)
        self.assertEqual(calls, [("domcontentloaded", 60000), ("commit", 60000)])

    def test_dependency_health_and_manual_updater_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            for sub in ("data", "logs", "auth/browser-profile/Default", "artifacts"):
                (root / sub).mkdir(parents=True, exist_ok=True)
            profile_path = root / "data" / "profile.json"
            profile_path.write_text(json.dumps(BASE_PROFILE), encoding="utf-8")
            resume_path = root / "data" / "resume.pdf"
            resume_path.write_bytes(b"%PDF-1.4\n%test\n" + b"x" * 2048)
            rag_path = root / "data" / "rag_cache.json"
            rag_path.write_text(json.dumps({"digest": "abc", "vectors": [{"text": "go", "vec": [0.1]}]}), encoding="utf-8")

            cookies_db = root / "auth" / "browser-profile" / "Default" / "Cookies"
            conn = sqlite3.connect(cookies_db)
            conn.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, expires_utc INTEGER)")
            conn.execute("INSERT INTO cookies VALUES ('.naukri.com', 'nauk_at', 0)")
            conn.commit()
            conn.close()

            s = Settings(
                root=root,
                data_dir=root / "data",
                log_dir=root / "logs",
                auth_dir=root / "auth" / "browser-profile",
                artifacts_dir=root / "artifacts",
                db_path=root / "data" / "naukri.db",
                profile_path=profile_path,
                resume_path=resume_path,
                rag_cache_path=rag_path,
                browser_lock_path=root / "data" / "browser.lock",
                cloud_api_key="secret-test-key",
                cloud_models=("gemini-3.5-flash-lite",),
                ollama_model="qwen3.5:4b",
                ollama_embed_model="nomic-embed-text",
            )

            def fake_http_get(url: str, _headers: dict | None, _timeout: int) -> dict:
                if "generativelanguage" in url:
                    return {"models": [{"name": "models/gemini-3.5-flash-lite"}]}
                return {"models": [{"name": "qwen3.5:4b"}, {"name": "nomic-embed-text:latest"}]}

            report = collect_dependency_status(s, live_check=True, http_get_json=fake_http_get)
            by_id = {it["id"]: it for it in report["items"]}
            self.assertEqual(by_id["naukri_session"]["status"], "ok")
            self.assertEqual(by_id["profile"]["status"], "ok")
            self.assertEqual(by_id["resume"]["status"], "ok")
            self.assertEqual(by_id["cloud_llm"]["status"], "ok")
            self.assertEqual(by_id["ollama"]["status"], "ok")
            self.assertEqual(by_id["rag_cache"]["status"], "ok")
            self.assertNotIn("secret-test-key", json.dumps(report))

            # Verify manual updater slot still runs even if daily success marker already exists
            today_key = datetime.now().astimezone().date().isoformat()
            daily_paths(s, today_key)["success"].write_text("{}", encoding="utf-8")
            with patch("bot.updater.run_profile_maintenance") as mock_maint:
                run_updater_slot(s, "manual")
                self.assertEqual(mock_maint.call_count, 1)

    def test_settings_overrides_masking_and_four_stage_strictness(self) -> None:
        # Strictness title matrix (Level 2 keeps exact current rules)
        self.assertIsNone(check_title_rejection("Fullstack .NET + Python Developer", strictness=1))
        self.assertIsNotNone(check_title_rejection("Fullstack .NET + Python Developer", strictness=2))
        self.assertIsNone(check_title_rejection("Senior Java Microservices Engineer", strictness=2))
        self.assertIsNotNone(check_title_rejection("Senior Java Microservices Engineer", strictness=3))
        self.assertIsNone(check_title_rejection("Golang + Java Backend Engineer", strictness=4))

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            override_path = root / "settings.json"
            with patch.dict(os.environ, {}, clear=False):
                view1 = save_settings_overrides(
                    {
                        "cloud_api_key": "AIzaSyTestSecretKey9876",
                        "filter_strictness": 4,
                        "scrape_max_pages": 12,
                    },
                    settings_override_path=override_path,
                )
                self.assertTrue(view1["cloud_api_key_configured"])
                self.assertEqual(view1["cloud_api_key_masked"], "••••9876")
                self.assertNotIn("AIzaSyTestSecretKey9876", json.dumps(view1))
                self.assertEqual(stat.S_IMODE(override_path.stat().st_mode), 0o600)

                # Blank secret on subsequent save keeps existing key intact
                view2 = save_settings_overrides(
                    {"cloud_api_key": "", "filter_strictness": 3},
                    settings_override_path=override_path,
                )
                self.assertEqual(view2["cloud_api_key_masked"], "••••9876")
                self.assertEqual(view2["filter_strictness"], 3)
                loaded = load_settings(override_path)
                self.assertEqual(loaded.cloud_api_key, "AIzaSyTestSecretKey9876")
                self.assertEqual(loaded.filter_strictness, 3)
                self.assertEqual(loaded.scrape_max_pages, 12)
                self.assertEqual(get_settings_view(override_path)["filter_strictness"], 3)

            with BotStore(root / "refilter.db") as store:
                id_pend = store.upsert_scraped_job("Go Dev", "CoA", "https://naukri.com/p1", "NAUKRI_EASY_APPLY", "Go")
                id_skip = store.upsert_scraped_job("Java Dev", "CoB", "https://naukri.com/s1", "NAUKRI_EASY_APPLY", "Java")
                id_done = store.upsert_scraped_job("Backend", "CoC", "https://naukri.com/d1", "NAUKRI_EASY_APPLY", "Go")
                store.apply_relevance_decisions([(id_pend, True, "ok"), (id_skip, False, "old rule"), (id_done, True, "ok")])
                store.update_job_apply_status(id_done, "DIRECT_APPLIED")

                reset_count = store.requeue_unapplied_for_refilter()
                self.assertEqual(reset_count, 2)
                unfiltered_ids = sorted(j["id"] for j in store.list_unfiltered_easy_apply_jobs())
                self.assertEqual(unfiltered_ids, sorted([id_pend, id_skip]))
                self.assertEqual(store.get_job_by_url("https://naukri.com/d1")["apply_status"], "DIRECT_APPLIED")

    def test_recommended_age_filter_and_title_company_dedupe(self) -> None:
        self.assertEqual(parse_posted_age_days("Just Now"), 0)
        self.assertEqual(parse_posted_age_days("Few Hours Ago"), 0)
        self.assertEqual(parse_posted_age_days("Today"), 0)
        self.assertEqual(parse_posted_age_days("1 Day Ago"), 1)
        self.assertEqual(parse_posted_age_days("Yesterday"), 1)
        self.assertEqual(parse_posted_age_days("2 Days Ago"), 2)
        self.assertEqual(parse_posted_age_days("30+ Days Ago"), 31)
        self.assertIsNone(parse_posted_age_days(""))

        cards = [
            {"title": "Go Engineer", "company": "Acme", "url": "https://naukri.com/1", "posted_age": "Just Now"},
            {"title": "Python Dev", "company": "Beta", "url": "https://naukri.com/2", "posted_age": "1 Day Ago"},
            {"title": "Old Role", "company": "Gamma", "url": "https://naukri.com/3", "posted_age": "2 Days Ago"},
            {"title": "Ancient Role", "company": "Delta", "url": "https://naukri.com/4", "posted_age": "30+ Days Ago"},
        ]
        fresh, skipped = filter_listings_by_max_age(cards, max_age_days=1)
        self.assertEqual(skipped, 2)
        self.assertEqual([c["url"] for c in fresh], ["https://naukri.com/1", "https://naukri.com/2"])

        merged = merge_unique_listings(
            [{"title": "Fullstack Engineer", "company": "Coxvi Technologies", "url": "https://naukri.com/a"}],
            [
                {"title": "Fullstack Engineer!", "company": "Coxvi Technologies\n3.9", "url": "https://naukri.com/b"},
                {"title": "Backend Go Engineer", "company": "Coxvi Technologies", "url": "https://naukri.com/c"},
            ],
        )
        self.assertEqual([m["url"] for m in merged], ["https://naukri.com/a", "https://naukri.com/c"])

        with tempfile.TemporaryDirectory() as tmpdir:
            with BotStore(Path(tmpdir) / "dupes.db") as store:
                store.upsert_scraped_job("Go Backend", "FinTech", "https://naukri.com/orig", "NAUKRI_EASY_APPLY", "JD")
                idents = {
                    ident
                    for t, c in store.list_scraped_title_companies()
                    if (ident := normalize_job_identity(t, c)) is not None
                }
                self.assertIn(("go backend", "fintech"), idents)

    def test_applier_network_guard_completion_text_and_requeue_failed(self) -> None:
        self.assertTrue(is_drawer_completion_text("Thank you for your responses."))
        self.assertFalse(is_drawer_completion_text("What is your current CTC?"))
        self.assertTrue(any("chatbot_rightHide" in sel for sel in DRAWER_SELECTORS))

        class OfflinePage:
            def goto(self, _url: str, wait_until: str, timeout: int) -> None:
                raise RuntimeError("Page.goto: net::ERR_INTERNET_DISCONNECTED at https://naukri.com/j1")

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            s = Settings(root=root, data_dir=root / "data", log_dir=root / "logs", db_path=root / "data" / "applier.db")
            with BotStore(s.db_path) as store:
                jid_net = store.upsert_scraped_job("Go Dev", "NetCo", "https://naukri.com/net", "NAUKRI_EASY_APPLY", "JD")
                solver = QuestionSolver(BASE_PROFILE)
                with patch("bot.scraper.time.sleep"):
                    res = process_job_url(
                        OfflinePage(), s, "https://naukri.com/net", solver, store, job_id=jid_net, job_title="Go Dev"
                    )
                self.assertEqual(res, "NETWORK_SKIPPED")
                # Job remains PENDING with 0 attempts and 0 FAILED application rows
                job_row = store.get_job_by_url("https://naukri.com/net")
                self.assertEqual(job_row["apply_status"], "PENDING")
                self.assertEqual(job_row["apply_attempts"], 0)
                self.assertEqual(store.conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0], 0)

                # Test requeue_failed_jobs & current_job_status in applier overview
                jid_fail = store.upsert_scraped_job("FailRole", "FailCo", "https://naukri.com/f", "NAUKRI_EASY_APPLY", "JD")
                app_f = store.create_application("https://naukri.com/f", "FailRole", "FailCo", job_id=jid_fail)
                store.finish_application(app_f, jid_fail, "FAILED", "DRAWER_NOT_DETECTED", "no drawer")

                app_sup = store.create_application("https://naukri.com/net", "Go Dev", "NetCo", job_id=jid_net)
                store.finish_application(app_sup, jid_net, "FAILED", "EXCEPTION", "offline earlier")
                app_ok = store.create_application("https://naukri.com/net", "Go Dev", "NetCo", job_id=jid_net)
                store.finish_application(app_ok, jid_net, "DIRECT_APPLIED")

                ov = store.get_applier_overview(limit=10)
                by_id = {a["id"]: a for a in ov["applications"]}
                self.assertEqual(by_id[app_sup]["current_job_status"], "DIRECT_APPLIED")
                self.assertEqual(by_id[app_f]["current_job_status"], "FAILED")

                requeued = store.requeue_failed_jobs()
                self.assertEqual(requeued, 1)
                self.assertEqual(store.get_job_by_url("https://naukri.com/f")["apply_status"], "PENDING")
                self.assertEqual(store.get_job_by_url("https://naukri.com/net")["apply_status"], "DIRECT_APPLIED")

    def test_fit_score_ranking_and_daily_quota_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "data").mkdir(parents=True, exist_ok=True)
            (root / "logs").mkdir(parents=True, exist_ok=True)
            profile_path = root / "data" / "profile.json"
            profile_path.write_text(json.dumps(BASE_PROFILE), encoding="utf-8")
            db_path = root / "data" / "rank.db"

            s = Settings(
                root=root,
                data_dir=root / "data",
                log_dir=root / "logs",
                db_path=db_path,
                profile_path=profile_path,
                cloud_api_key="test-key",
                cloud_models=("gemini-3.5-flash-lite",),
                daily_apply_limit=50,
            )
            with BotStore(db_path) as store:
                id_mid = store.upsert_scraped_job("Backend Engineer", "CoA", "https://naukri.com/m", "NAUKRI_EASY_APPLY", "Python APIs")
                id_top = store.upsert_scraped_job("Golang Backend Engineer", "CoB", "https://naukri.com/t", "NAUKRI_EASY_APPLY", "Go microservices AWS Kubernetes")
                id_low = store.upsert_scraped_job("Support Eng", "CoC", "https://naukri.com/l", "NAUKRI_EASY_APPLY", "Ops")

            def fake_score_cloud(_url: str, _key: str, payload: dict, _timeout: int) -> dict:
                items = json.loads(payload["messages"][1]["content"].split("JOBS_TO_SCREEN:\n", 1)[1])
                decisions = []
                for it in items:
                    if it["id"] == id_top:
                        decisions.append({"id": it["id"], "keep": True, "score": 92, "reason": "Core Go match"})
                    elif it["id"] == id_mid:
                        decisions.append({"id": it["id"], "keep": True, "score": 74, "reason": "Partial Python match"})
                    else:
                        decisions.append({"id": it["id"], "keep": True, "score": 55, "reason": "Weak fit"})
                return {"choices": [{"message": {"content": json.dumps({"decisions": decisions})}}]}

            filter_pending_jobs(s, cloud_transport=fake_score_cloud)

            with BotStore(db_path) as store2:
                ranked = store2.list_pending_easy_apply_jobs(limit=0)
                self.assertEqual([j["id"] for j in ranked], [id_top, id_mid, id_low])
                self.assertGreater(ranked[0]["fit_score"], ranked[1]["fit_score"])
                self.assertEqual(store2.count_applied_today(), 0)
                a1 = store2.create_application("https://naukri.com/t", "Golang Backend Engineer", "CoB", job_id=id_top)
                store2.finish_application(a1, id_top, "DIRECT_APPLIED")
                a2 = store2.create_application("https://naukri.com/fail", "Failed Job", "CoX")
                store2.finish_application(a2, None, "FAILED", "EXCEPTION", "err")
                self.assertEqual(store2.count_applied_today(), 1)

    def test_dual_bounded_heaps_and_external_scoring(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "data").mkdir(parents=True, exist_ok=True)
            (root / "logs").mkdir(parents=True, exist_ok=True)
            profile_path = root / "data" / "profile.json"
            profile_path.write_text(json.dumps(BASE_PROFILE), encoding="utf-8")
            db_path = root / "data" / "heaps.db"

            s = Settings(
                root=root,
                data_dir=root / "data",
                log_dir=root / "logs",
                db_path=db_path,
                profile_path=profile_path,
                cloud_api_key="test-key",
                cloud_models=("gemini-3.5-flash-lite",),
                naukri_heap_size=2,
                external_heap_size=2,
            )

            now = datetime.now(timezone.utc)
            with BotStore(db_path) as store:
                e1 = store.upsert_scraped_job("Go Dev 1", "A", "https://naukri.com/e1", "NAUKRI_EASY_APPLY", "Go", scraped_at=now.isoformat())
                e2 = store.upsert_scraped_job("Go Dev 2", "B", "https://naukri.com/e2", "NAUKRI_EASY_APPLY", "Go", scraped_at=now.isoformat())
                e3 = store.upsert_scraped_job("Weak Dev", "C", "https://naukri.com/e3", "NAUKRI_EASY_APPLY", "PHP", scraped_at=(now - timedelta(days=1)).isoformat())
                e_done = store.upsert_scraped_job("Already Applied", "D", "https://naukri.com/ed", "NAUKRI_EASY_APPLY", "Go", scraped_at=now.isoformat())
                store.update_job_apply_status(e_done, "DIRECT_APPLIED")

                x1 = store.upsert_scraped_job("External Go", "X1", "https://naukri.com/x1", "COMPANY_SITE", "Go", scraped_at=now.isoformat())
                x2 = store.upsert_scraped_job("External Python", "X2", "https://naukri.com/x2", "COMPANY_SITE", "Python", scraped_at=now.isoformat())
                x3 = store.upsert_scraped_job("External Weak", "X3", "https://naukri.com/x3", "COMPANY_SITE", "Misc", scraped_at=(now - timedelta(days=2)).isoformat())

            scores = {e1: 92, e2: 85, e3: 55, x1: 90, x2: 80, x3: 52}

            def fake_heap_cloud(_url: str, _key: str, payload: dict, _timeout: int) -> dict:
                items = json.loads(payload["messages"][1]["content"].split("JOBS_TO_SCREEN:\n", 1)[1])
                return {
                    "choices": [{
                        "message": {
                            "content": json.dumps({
                                "decisions": [
                                    {"id": it["id"], "keep": True, "score": scores[it["id"]], "reason": "Scored"}
                                    for it in items
                                ]
                            })
                        }
                    }]
                }

            res = filter_pending_jobs(s, cloud_transport=fake_heap_cloud)
            self.assertEqual(res["pruned_naukri"], 1)
            self.assertEqual(res["pruned_external"], 1)

            with BotStore(db_path) as store2:
                # Top 2 Naukri pending kept; e3 pruned; e_done (DIRECT_APPLIED) preserved
                self.assertIsNotNone(store2.get_job_by_url("https://naukri.com/e1"))
                self.assertIsNotNone(store2.get_job_by_url("https://naukri.com/e2"))
                self.assertIsNone(store2.get_job_by_url("https://naukri.com/e3"))
                self.assertIsNotNone(store2.get_job_by_url("https://naukri.com/ed"))

                # Top 2 External Site jobs kept with SKIPPED_COMPANY_SITE status and fit scores
                self.assertEqual(store2.get_job_by_url("https://naukri.com/x1")["apply_status"], "SKIPPED_COMPANY_SITE")
                self.assertIsNotNone(store2.get_job_by_url("https://naukri.com/x2"))
                self.assertIsNone(store2.get_job_by_url("https://naukri.com/x3"))

                ov = store2.get_scraper_overview()
                self.assertEqual(ov["naukri_heap_count"], 2)
                self.assertEqual(ov["external_heap_count"], 2)

    def test_setting_specs_single_source_and_static_dashboard_files(self) -> None:
        settings_field_names = {f.name for f in dataclass_fields(Settings)}
        for spec in SETTING_SPECS:
            if spec.settings_field:
                self.assertIn(spec.key, settings_field_names)

        schema = get_settings_schema()
        schema_keys = {f["key"] for group in schema for f in group["fields"]}
        ui_keys = {s.key for s in SETTING_SPECS if s.ui_editable}
        self.assertEqual(schema_keys, ui_keys)

        view = get_settings_view()
        for spec in SETTING_SPECS:
            if not spec.ui_editable:
                continue
            if spec.kind in ("secret", "secret_text"):
                self.assertIn(f"{spec.key}_configured", view)
                self.assertIn(f"{spec.key}_masked", view)
            else:
                self.assertIn(spec.key, view)

        static_dir = ROOT / "dashboard" / "static"
        for filename in ("index.html", "style.css", "app.js"):
            self.assertTrue((static_dir / filename).is_file(), f"Missing {filename}")
        app_js = static_dir / "app.js"
        proc = subprocess.run(["node", "--check", str(app_js)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_storage_schema_cache_and_reinit_when_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "cached.db"
            resolved = str(db_path.resolve())
            _INITIALIZED_DBS.discard(resolved)

            with BotStore(db_path) as store1:
                self.assertIn(resolved, _INITIALIZED_DBS)
                store1.upsert_scraped_job("Go Dev", "Acme", "https://naukri.com/c1", "NAUKRI_EASY_APPLY", "Go")

            # Cache hit preserves existing rows cleanly.
            with BotStore(db_path) as store2:
                self.assertIsNotNone(store2.get_job_by_url("https://naukri.com/c1"))

            # Deleting DB externally forces clean schema re-initialization on next open.
            db_path.unlink()
            for suffix in ("-wal", "-shm"):
                p = Path(f"{db_path}{suffix}")
                if p.exists():
                    p.unlink()

            with BotStore(db_path) as store3:
                self.assertIsNone(store3.get_job_by_url("https://naukri.com/c1"))
                new_id = store3.upsert_scraped_job("Go Dev 2", "Beta", "https://naukri.com/c2", "NAUKRI_EASY_APPLY", "Go")
                self.assertGreater(new_id, 0)

    def test_scraper_asset_blocker_and_html_fixtures_via_node(self) -> None:
        class _Req:
            def __init__(self, rtype: str) -> None:
                self.resource_type = rtype

        class _Route:
            def __init__(self, rtype: str) -> None:
                self.request = _Req(rtype)
                self.decision = ""

            def abort(self) -> None:
                self.decision = "abort"

            def continue_(self) -> None:
                self.decision = "continue"

        class _Ctx:
            def __init__(self) -> None:
                self.handler = None

            def route(self, _pat: str, handler) -> None:
                self.handler = handler

        ctx = _Ctx()
        _install_asset_blocker(ctx)
        self.assertIsNotNone(ctx.handler)
        for rtype in BLOCKED_SCRAPER_RESOURCE_TYPES:
            r = _Route(rtype)
            ctx.handler(r)
            self.assertEqual(r.decision, "abort")
        for rtype in ("document", "stylesheet", "script", "xhr", "fetch"):
            r = _Route(rtype)
            ctx.handler(r)
            self.assertEqual(r.decision, "continue")

        fixtures_dir = ROOT / "tests" / "fixtures"
        rec_html = (fixtures_dir / "recommended_cards.html").read_text(encoding="utf-8")
        drawer_html = (fixtures_dir / "chatbot_drawer.html").read_text(encoding="utf-8")

        # Execute EXTRACT_RECOMMENDED_CARDS_JS and INSPECT_DRAWER_JS against saved HTML fixtures in Node.
        harness = r"""
        const fs = require('fs');
        const [recHtml, drawerHtml, recJs, drawerJs] = JSON.parse(fs.readFileSync(0, 'utf8'));
        function parseSimpleHtml(html) {
          const stack = [makeNode('root', {}, null)];
          const re = /<!doctype[^>]*>|<\/?([a-zA-Z0-9]+)([^>]*)>|([^<]+)/gi;
          let m;
          while ((m = re.exec(html)) !== null) {
            if (m[0].toLowerCase().startsWith('<!')) continue;
            if (m[3] !== undefined) {
              const txt = m[3].replace(/\s+/g, ' ');
              if (txt.trim()) stack[stack.length - 1].childNodes.push({ text: txt });
            } else {
              const raw = m[0];
              const tag = m[1].toLowerCase();
              const isClose = raw.startsWith('</');
              const selfClosing = raw.endsWith('/>') || ['input', 'meta', 'link'].includes(tag);
              if (isClose) {
                while (stack.length > 1 && stack[stack.length - 1].tag !== tag) stack.pop();
                if (stack.length > 1) stack.pop();
              } else {
                const attrs = {};
                const attrRe = /([a-zA-Z0-9_-]+)(?:="([^"]*)")?/g;
                let am;
                while ((am = attrRe.exec(m[2] || '')) !== null) attrs[am[1]] = am[2] ?? '';
                const node = makeNode(tag, attrs, stack[stack.length - 1]);
                stack[stack.length - 1].childNodes.push(node);
                if (!selfClosing) stack.push(node);
              }
            }
          }
          return stack[0];
        }
        function makeNode(tag, attrs, parent) {
          const node = {
            tag, attrs, parent, childNodes: [],
            get children() { return this.childNodes.filter(c => c.tag !== undefined); },
            get id() { return this.attrs.id || ''; },
            get value() { return this.attrs.value || ''; },
            get href() { return this.attrs.href || ''; },
            get disabled() { return 'disabled' in this.attrs; },
            get classList() { return (this.attrs.class || '').split(/\s+/).filter(Boolean); },
            get parentElement() { return this.parent; },
            get innerText() {
              return this.childNodes.map(c => c.text !== undefined ? c.text : c.innerText).join(' ').replace(/\s+/g, ' ').trim();
            },
            matches(sel) {
              const parts = sel.split(',').map(s => s.trim()).filter(Boolean);
              return parts.some(part => {
                if (part === tag) return true;
                if (part.startsWith('#')) return this.id === part.slice(1);
                if (part.startsWith('.')) return this.classList.includes(part.slice(1));
                if (part.includes('.')) {
                  const [t, c] = part.split('.');
                  return (!t || t === tag) && this.classList.includes(c);
                }
                const mAttr = part.match(/^([a-zA-Z*]+)?\[([a-zA-Z0-9_-]+)(?:(\*?=)['"]([^'"]*)['"])?\]$/);
                if (mAttr) {
                  const [, t, k, op, v] = mAttr;
                  if (t && t !== '*' && t !== tag) return false;
                  const av = this.attrs[k];
                  if (av === undefined) return false;
                  if (!op) return true;
                  return op === '*=' ? av.includes(v) : av === v;
                }
                return false;
              });
            },
            closest(sel) {
              let cur = this;
              while (cur && cur.tag !== 'root') {
                if (cur.matches(sel)) return cur;
                cur = cur.parent;
              }
              return null;
            },
            querySelectorAll(sel) {
              const selectors = sel.split(',').map(s => s.trim()).filter(Boolean);
              const out = [];
              const walk = (el) => {
                for (const ch of el.children) {
                  if (selectors.some(s => matchesChain(ch, s))) out.push(ch);
                  walk(ch);
                }
              };
              walk(this);
              return out;
            },
            querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
            getBoundingClientRect() { return { width: 200, height: 24 }; }
          };
          return node;
        }
        function matchesChain(el, sel) {
          const clean = sel.replace(/:not\([^)]*\)/g, '');
          const tokens = clean.trim().match(/(?:[^\s"']+|"[^"]*"|'[^']*')+/g) || [];
          if (!tokens.length || !el.matches(tokens[tokens.length - 1])) return false;
          let cur = el.parent;
          for (let i = tokens.length - 2; i >= 0; i--) {
            while (cur && cur.tag !== 'root' && !cur.matches(tokens[i])) cur = cur.parent;
            if (!cur || cur.tag === 'root') return false;
            cur = cur.parent;
          }
          return true;
        }
        global.CSS = { escape: s => String(s).replace(/"/g, '\\"') };
        global.window = { getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }) };
        global.document = parseSimpleHtml(recHtml);
        const recCards = eval('(' + recJs + ')')();
        const drawerDoc = parseSimpleHtml(drawerHtml);
        const qDrawer = drawerDoc.querySelector('#_drawerQuestion') || drawerDoc.querySelector('.chatbot_Drawer');
        const inspectQ = eval('(' + drawerJs + ')')(qDrawer);
        const doneDrawer = drawerDoc.querySelectorAll('.chatbot_Drawer')[1];
        const inspectDone = eval('(' + drawerJs + ')')(doneDrawer);
        console.log(JSON.stringify({ recCards, inspectQ, inspectDone }));
        """
        proc = subprocess.run(
            ["node", "-e", harness],
            input=json.dumps([rec_html, drawer_html, EXTRACT_RECOMMENDED_CARDS_JS, INSPECT_DRAWER_JS]),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        parsed = json.loads(proc.stdout)

        # Fixture recommended cards: 3 articles, 2 unique URLs, 1 within 1d age, 1 skipped (>1d).
        self.assertEqual(len(parsed["recCards"]), 2)
        self.assertEqual(parsed["recCards"][0]["company"], "Acme Corp")
        fresh, skipped_old = filter_listings_by_max_age(parsed["recCards"], max_age_days=1)
        self.assertEqual(len(fresh), 1)
        self.assertEqual(skipped_old, 1)

        # Fixture chatbot drawer: question + radio options + completion detection.
        self.assertEqual(parsed["inspectQ"]["widgetType"], "radio")
        self.assertEqual(parsed["inspectQ"]["questionText"], "What is your Notice Period?")
        self.assertEqual(parsed["inspectQ"]["options"], ["Immediate", "15 days"])
        self.assertTrue(is_drawer_completion_text(parsed["inspectDone"]["questionText"]))


if __name__ == "__main__":
    unittest.main()
