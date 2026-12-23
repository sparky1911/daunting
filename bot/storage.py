"""ACID-compliant SQLite WAL store shared across scraper, filter, applier, and dashboard."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import heapq
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT DEFAULT '',
    company TEXT DEFAULT '',
    url TEXT UNIQUE NOT NULL,
    application_type TEXT NOT NULL DEFAULT 'UNKNOWN',
    job_description TEXT DEFAULT '',
    scraped_at TEXT NOT NULL,
    apply_status TEXT NOT NULL DEFAULT 'PENDING',
    relevance_checked INTEGER NOT NULL DEFAULT 0,
    fit_score INTEGER NOT NULL DEFAULT 50,
    apply_attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER,
    job_url TEXT NOT NULL,
    job_title TEXT DEFAULT '',
    company TEXT DEFAULT '',
    status TEXT NOT NULL,
    failure_category TEXT DEFAULT '',
    error_message TEXT DEFAULT '',
    screenshot_path TEXT DEFAULT '',
    dom_dump_path TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES jobs (id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS qa_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL,
    question_text TEXT NOT NULL,
    widget_type TEXT NOT NULL,
    options_json TEXT NOT NULL,
    source TEXT NOT NULL,
    option_index INTEGER,
    answer_text TEXT NOT NULL,
    confidence REAL NOT NULL,
    needs_human INTEGER NOT NULL,
    flagged_for_review INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (application_id) REFERENCES applications (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS review_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER,
    job_url TEXT DEFAULT '',
    job_title TEXT DEFAULT '',
    question_text TEXT NOT NULL,
    question_norm TEXT NOT NULL,
    widget_type TEXT NOT NULL,
    options_json TEXT NOT NULL,
    suggested_answer TEXT DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'PENDING',
    user_answer TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    resolved_at TEXT DEFAULT '',
    FOREIGN KEY (application_id) REFERENCES applications (id) ON DELETE SET NULL
);
"""

TERMINAL_APPLY_STATUSES = {
    "DIRECT_APPLIED",
    "APPLIED_QA",
    "ALREADY_APPLIED",
    "SKIPPED_COMPANY_SITE",
    "SKIPPED_WALK_IN",
    "SKIPPED_IRRELEVANT",
    "EXPIRED_OR_CLOSED",
}

DEFAULT_STATUS_BY_APPLICATION_TYPE = {
    "NAUKRI_EASY_APPLY": "PENDING",
    "COMPANY_SITE": "SKIPPED_COMPANY_SITE",
    "WALK_IN": "SKIPPED_WALK_IN",
    "ALREADY_APPLIED": "ALREADY_APPLIED",
    "EXPIRED_OR_CLOSED": "EXPIRED_OR_CLOSED",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_iso_timestamp(value: str) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime (None on invalid input)."""
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


_SCHEMA_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: set[str] = set()


class BotStore:
    """Thread/process-safe SQLite WAL store with explicit ACID transactions."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None gives explicit BEGIN IMMEDIATE / COMMIT / ROLLBACK control.
        self.conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout = 10000;")
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self._init_schema()

    def _init_schema(self) -> None:
        db_key = str(self.db_path.resolve())
        with _SCHEMA_INIT_LOCK:
            self.conn.execute("PRAGMA synchronous = NORMAL;")
            if (
                db_key in _INITIALIZED_DBS
                and self.db_path.is_file()
                and self.db_path.stat().st_size > 0
                and self.conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'"
                ).fetchone()
                is not None
            ):
                return
            _INITIALIZED_DBS.discard(db_key)
            mode = self.conn.execute("PRAGMA journal_mode;").fetchone()[0]
            if str(mode).lower() != "wal":
                self.conn.execute("PRAGMA journal_mode = WAL;")
            self.conn.executescript(SCHEMA_SQL)
            with self.transaction():
                cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(jobs)").fetchall()}
                if "relevance_checked" not in cols:
                    self.conn.execute("ALTER TABLE jobs ADD COLUMN relevance_checked INTEGER NOT NULL DEFAULT 0")
                if "fit_score" not in cols:
                    self.conn.execute("ALTER TABLE jobs ADD COLUMN fit_score INTEGER NOT NULL DEFAULT 50")
            _INITIALIZED_DBS.add(db_key)

    def __enter__(self) -> BotStore:
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Acquire an immediate write lock and commit or roll back atomically."""
        if self.conn.in_transaction:
            yield
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        else:
            if self.conn.in_transaction:
                self.conn.execute("COMMIT")

    # ------------------------------------------------------------------
    # Scraped jobs & Relevance Filtering
    # ------------------------------------------------------------------

    def is_job_scraped(self, url: str) -> bool:
        row = self.conn.execute(
            "SELECT application_type FROM jobs WHERE url = ?",
            (url,),
        ).fetchone()
        return row is not None and row["application_type"] != "UNKNOWN"

    def list_scraped_title_companies(self) -> list[tuple[str, str]]:
        """Return (title, company) pairs for already-classified jobs for duplicate suppression."""
        rows = self.conn.execute(
            "SELECT title, company FROM jobs WHERE application_type != 'UNKNOWN'"
        ).fetchall()
        return [(str(r["title"] or ""), str(r["company"] or "")) for r in rows]

    def upsert_scraped_job(
        self,
        title: str,
        company: str,
        url: str,
        application_type: str,
        job_description: str,
        scraped_at: str | None = None,
    ) -> int:
        now = utc_now()
        scraped_ts = scraped_at or datetime.now().astimezone().isoformat(timespec="seconds")
        default_status = DEFAULT_STATUS_BY_APPLICATION_TYPE.get(application_type, "UNKNOWN")

        with self.transaction():
            existing = self.conn.execute(
                "SELECT id, apply_status FROM jobs WHERE url = ?",
                (url,),
            ).fetchone()
            if existing is None:
                cur = self.conn.execute(
                    """
                    INSERT INTO jobs (
                        title, company, url, application_type, job_description,
                        scraped_at, apply_status, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (title, company, url, application_type, job_description, scraped_ts, default_status, now),
                )
                return int(cur.lastrowid)

            keep_status = (
                existing["apply_status"]
                if existing["apply_status"] in TERMINAL_APPLY_STATUSES
                else default_status
            )
            self.conn.execute(
                """
                UPDATE jobs
                SET title = ?, company = ?, application_type = ?, job_description = ?,
                    scraped_at = ?, apply_status = ?, updated_at = ?
                WHERE id = ?
                """,
                (title, company, application_type, job_description, scraped_ts, keep_status, now, existing["id"]),
            )
            return int(existing["id"])

    def list_unfiltered_easy_apply_jobs(self) -> list[dict[str, Any]]:
        """Return newly scraped PENDING NAUKRI_EASY_APPLY jobs awaiting relevance screening."""
        return self.list_unfiltered_jobs(include_external=False)

    def list_unfiltered_jobs(self, include_external: bool = True) -> list[dict[str, Any]]:
        """Return unscreened Naukri Easy-Apply (and optionally External Company-Site) jobs."""
        if include_external:
            where = (
                "(application_type = 'NAUKRI_EASY_APPLY' AND apply_status = 'PENDING' AND relevance_checked = 0) "
                "OR (application_type = 'COMPANY_SITE' AND apply_status = 'SKIPPED_COMPANY_SITE' AND relevance_checked = 0)"
            )
        else:
            where = "application_type = 'NAUKRI_EASY_APPLY' AND apply_status = 'PENDING' AND relevance_checked = 0"
        rows = self.conn.execute(
            f"""
            SELECT id, title, company, url, application_type, job_description, scraped_at
            FROM jobs
            WHERE {where}
            ORDER BY scraped_at DESC, id DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def requeue_unapplied_for_refilter(self) -> int:
        """Reset unapplied Naukri + External jobs so the relevance filter can re-score them."""
        now = utc_now()
        with self.transaction():
            c1 = self.conn.execute(
                """
                UPDATE jobs
                SET apply_status = 'PENDING',
                    relevance_checked = 0,
                    last_error = '',
                    updated_at = ?
                WHERE application_type = 'NAUKRI_EASY_APPLY'
                  AND apply_status IN ('PENDING', 'SKIPPED_IRRELEVANT')
                """,
                (now,),
            )
            c2 = self.conn.execute(
                """
                UPDATE jobs
                SET apply_status = 'SKIPPED_COMPANY_SITE',
                    relevance_checked = 0,
                    last_error = '',
                    updated_at = ?
                WHERE application_type = 'COMPANY_SITE'
                  AND apply_status IN ('SKIPPED_COMPANY_SITE', 'SKIPPED_IRRELEVANT')
                """,
                (now,),
            )
            return int(c1.rowcount) + int(c2.rowcount)

    def apply_relevance_decisions(
        self, decisions: list[tuple[int, bool, str] | tuple[int, bool, str, int]]
    ) -> dict[str, int]:
        """Persist relevance decisions and 0-100 fit scores inside one atomic transaction."""
        now = utc_now()
        counts = {"kept": 0, "skipped": 0}
        with self.transaction():
            for item in decisions:
                if len(item) == 4:
                    job_id, keep, reason, raw_score = item
                    score = max(0, min(100, int(raw_score)))
                else:
                    job_id, keep, reason = item
                    score = 50 if keep else 0
                if keep:
                    self.conn.execute(
                        "UPDATE jobs SET relevance_checked = 1, fit_score = ?, updated_at = ? WHERE id = ?",
                        (score, now, job_id),
                    )
                    counts["kept"] += 1
                else:
                    self.conn.execute(
                        """
                        UPDATE jobs
                        SET apply_status = 'SKIPPED_IRRELEVANT',
                            relevance_checked = 1,
                            fit_score = ?,
                            last_error = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (score, reason[:400], now, job_id),
                    )
                    counts["skipped"] += 1
        return counts

    def count_applied_today(self) -> int:
        """Count applications submitted today (local timezone) for daily Naukri quota enforcement."""
        local_tz = datetime.now().astimezone().tzinfo
        today_local = datetime.now().astimezone().date()
        rows = self.conn.execute(
            "SELECT updated_at FROM applications WHERE status IN ('DIRECT_APPLIED', 'APPLIED_QA')"
        ).fetchall()
        total = 0
        for r in rows:
            dt = parse_iso_timestamp(str(r["updated_at"] or ""))
            if dt is not None and dt.astimezone(local_tz).date() == today_local:
                total += 1
        return total

    def list_pending_easy_apply_jobs(self, limit: int = 0) -> list[dict[str, Any]]:
        """Return unapplied NAUKRI_EASY_APPLY jobs ordered highest fit_score first, then newest."""
        sql = """
            SELECT id, title, company, url, job_description, scraped_at, apply_status, apply_attempts, fit_score
            FROM jobs
            WHERE application_type = 'NAUKRI_EASY_APPLY'
              AND (
                apply_status IN ('PENDING', 'DRY_RUN_READY')
                OR (apply_status = 'FAILED' AND apply_attempts < 3)
              )
            ORDER BY fit_score DESC, scraped_at DESC, id DESC
        """
        rows = (
            self.conn.execute(sql + " LIMIT ?", (limit,)).fetchall()
            if limit > 0
            else self.conn.execute(sql).fetchall()
        )
        return [dict(r) for r in rows]

    def get_job_by_url(self, url: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT id, title, company, url, application_type, job_description, apply_status, apply_attempts FROM jobs WHERE url = ?",
            (url,),
        ).fetchone()
        return dict(row) if row is not None else None

    def get_application(self, app_id: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT id, job_id, job_url, job_title, company, status FROM applications WHERE id = ?",
            (app_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def requeue_job(self, job_id: int | None) -> bool:
        """Reset a job row to PENDING with zero attempts so it can be cleanly re-run."""
        if job_id is None:
            return False
        with self.transaction():
            cur = self.conn.execute(
                """
                UPDATE jobs
                SET apply_status = 'PENDING',
                    apply_attempts = 0,
                    last_error = '',
                    updated_at = ?
                WHERE id = ?
                """,
                (utc_now(), job_id),
            )
            return cur.rowcount > 0

    def requeue_failed_jobs(self) -> int:
        """Reset all FAILED NAUKRI_EASY_APPLY jobs back to PENDING for batch re-run."""
        with self.transaction():
            cur = self.conn.execute(
                """
                UPDATE jobs
                SET apply_status = 'PENDING',
                    apply_attempts = 0,
                    last_error = '',
                    updated_at = ?
                WHERE application_type = 'NAUKRI_EASY_APPLY'
                  AND apply_status = 'FAILED'
                """,
                (utc_now(),),
            )
            return int(cur.rowcount)

    def delete_application(self, app_id: int) -> None:
        """Remove a transient IN_PROGRESS application attempt (e.g. aborted on offline glitch)."""
        with self.transaction():
            self.conn.execute("DELETE FROM applications WHERE id = ?", (app_id,))

    def _delete_jobs_by_ids(self, job_ids: list[int]) -> int:
        """Atomically detach application foreign keys and delete the specified jobs rows."""
        if not job_ids:
            return 0
        with self.transaction():
            for start in range(0, len(job_ids), 200):
                chunk = job_ids[start : start + 200]
                placeholders = ",".join("?" for _ in chunk)
                self.conn.execute(
                    f"UPDATE applications SET job_id = NULL WHERE job_id IN ({placeholders})",
                    chunk,
                )
                self.conn.execute(
                    f"DELETE FROM jobs WHERE id IN ({placeholders})",
                    chunk,
                )
        return len(job_ids)

    def _prune_single_heap(self, where_sql: str, max_size: int) -> int:
        if max_size <= 0:
            return 0
        rows = self.conn.execute(
            f"SELECT id, fit_score, scraped_at FROM jobs WHERE {where_sql}"
        ).fetchall()
        if len(rows) <= max_size:
            return 0

        scored: list[tuple[int, float, int]] = []
        for r in rows:
            ts = parse_iso_timestamp(str(r["scraped_at"] or ""))
            epoch = ts.timestamp() if ts is not None else 0.0
            scored.append((int(r["fit_score"] or 0), epoch, int(r["id"])))

        keep_ids = {item[2] for item in heapq.nlargest(max_size, scored)}
        drop_ids = [item[2] for item in scored if item[2] not in keep_ids]
        return self._delete_jobs_by_ids(drop_ids)

    def prune_job_heaps(self, naukri_max: int = 50, external_max: int = 250) -> dict[str, int]:
        """Cap active Naukri Easy-Apply (50) and External Site (250) heaps to top-ranked jobs."""
        with self.transaction():
            pruned_naukri = self._prune_single_heap(
                "application_type = 'NAUKRI_EASY_APPLY' AND apply_status IN ('PENDING', 'DRY_RUN_READY')",
                naukri_max,
            )
            pruned_external = self._prune_single_heap(
                "application_type = 'COMPANY_SITE' AND apply_status = 'SKIPPED_COMPANY_SITE'",
                external_max,
            )
        return {"pruned_naukri": pruned_naukri, "pruned_external": pruned_external}

    def flush_old_jobs(self, days: int = 3) -> int:
        """Delete scraped jobs older than `days` while preserving applications & Q&A logs."""
        if days <= 0:
            return 0
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        rows = self.conn.execute("SELECT id, scraped_at, updated_at FROM jobs").fetchall()
        old_ids: list[int] = []
        for row in rows:
            ts = parse_iso_timestamp(row["scraped_at"]) or parse_iso_timestamp(row["updated_at"])
            if ts is not None and ts < cutoff:
                old_ids.append(int(row["id"]))
        return self._delete_jobs_by_ids(old_ids)

    def update_job_apply_status(self, job_id: int | None, status: str, last_error: str = "") -> None:
        if job_id is None:
            return
        with self.transaction():
            self.conn.execute(
                """
                UPDATE jobs
                SET apply_status = ?, apply_attempts = apply_attempts + 1, last_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, last_error, utc_now(), job_id),
            )

    # ------------------------------------------------------------------
    # Applications & Q&A logs
    # ------------------------------------------------------------------

    def create_application(
        self,
        job_url: str,
        job_title: str = "",
        company: str = "",
        job_id: int | None = None,
    ) -> int:
        now = utc_now()
        with self.transaction():
            cur = self.conn.execute(
                """
                INSERT INTO applications (job_id, job_url, job_title, company, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'IN_PROGRESS', ?, ?)
                """,
                (job_id, job_url, job_title, company, now, now),
            )
            return int(cur.lastrowid)

    def finish_application(
        self,
        app_id: int,
        job_id: int | None,
        status: str,
        failure_category: str = "",
        error_message: str = "",
        screenshot_path: str = "",
        dom_dump_path: str = "",
        job_title: str | None = None,
        company: str | None = None,
    ) -> str:
        """Atomically update both `applications` and `jobs` status in one transaction."""
        now = utc_now()
        fields = [
            "status = ?",
            "failure_category = ?",
            "error_message = ?",
            "screenshot_path = ?",
            "dom_dump_path = ?",
            "updated_at = ?",
        ]
        params: list[Any] = [status, failure_category, error_message, screenshot_path, dom_dump_path, now]
        if job_title is not None:
            fields.append("job_title = ?")
            params.append(job_title)
        if company is not None:
            fields.append("company = ?")
            params.append(company)
        params.append(app_id)

        with self.transaction():
            self.conn.execute(f"UPDATE applications SET {', '.join(fields)} WHERE id = ?", params)
            if job_id is not None:
                self.conn.execute(
                    """
                    UPDATE jobs
                    SET apply_status = ?, apply_attempts = apply_attempts + 1, last_error = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (status, error_message, now, job_id),
                )
        return status

    def update_application(
        self,
        app_id: int,
        status: str,
        failure_category: str = "",
        error_message: str = "",
        screenshot_path: str = "",
        dom_dump_path: str = "",
        job_title: str | None = None,
        company: str | None = None,
    ) -> None:
        self.finish_application(
            app_id=app_id,
            job_id=None,
            status=status,
            failure_category=failure_category,
            error_message=error_message,
            screenshot_path=screenshot_path,
            dom_dump_path=dom_dump_path,
            job_title=job_title,
            company=company,
        )

    def log_qa(
        self,
        app_id: int,
        question_text: str,
        widget_type: str,
        options: tuple[str, ...],
        source: str,
        option_index: int | None,
        answer_text: str,
        confidence: float,
        needs_human: bool,
        flagged_for_review: bool,
        reason: str,
    ) -> int:
        with self.transaction():
            cur = self.conn.execute(
                """
                INSERT INTO qa_logs (
                    application_id, question_text, widget_type, options_json,
                    source, option_index, answer_text, confidence,
                    needs_human, flagged_for_review, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    app_id,
                    question_text,
                    widget_type,
                    json.dumps(list(options), ensure_ascii=False),
                    source,
                    option_index,
                    answer_text,
                    confidence,
                    1 if needs_human else 0,
                    1 if flagged_for_review else 0,
                    reason,
                    utc_now(),
                ),
            )
            return int(cur.lastrowid)

    # ------------------------------------------------------------------
    # Uncertain / Review Questions Queue
    # ------------------------------------------------------------------

    def add_review_question(
        self,
        app_id: int | None,
        job_url: str,
        job_title: str,
        question_text: str,
        widget_type: str,
        options: tuple[str, ...],
        suggested_answer: str,
        confidence: float,
    ) -> int:
        norm = " ".join(question_text.strip().lower().split())
        now = utc_now()
        with self.transaction():
            existing = self.conn.execute(
                "SELECT id FROM review_questions WHERE question_norm = ? AND status = 'PENDING'",
                (norm,),
            ).fetchone()
            if existing is not None:
                self.conn.execute(
                    """
                    UPDATE review_questions
                    SET application_id = ?, job_url = ?, job_title = ?,
                        suggested_answer = ?, confidence = ?, created_at = ?
                    WHERE id = ?
                    """,
                    (app_id, job_url, job_title, suggested_answer, confidence, now, existing["id"]),
                )
                return int(existing["id"])

            cur = self.conn.execute(
                """
                INSERT INTO review_questions (
                    application_id, job_url, job_title, question_text, question_norm,
                    widget_type, options_json, suggested_answer, confidence, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (
                    app_id,
                    job_url,
                    job_title,
                    question_text,
                    norm,
                    widget_type,
                    json.dumps(list(options), ensure_ascii=False),
                    suggested_answer,
                    confidence,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def list_review_questions(self, status: str = "PENDING") -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT id, application_id, job_url, job_title, question_text, widget_type,
                   options_json, suggested_answer, confidence, status, user_answer, created_at, resolved_at
            FROM review_questions
            WHERE status = ?
            ORDER BY id DESC
            LIMIT 100
            """,
            (status,),
        ).fetchall()
        return [dict(r) for r in rows]

    def resolve_review_question(
        self,
        review_id: int,
        user_answer: str,
        profile_path: Path | None = None,
        dismiss: bool = False,
    ) -> dict[str, Any] | None:
        new_status = "DISMISSED" if dismiss else "RESOLVED"
        now = utc_now()
        with self.transaction():
            row = self.conn.execute(
                "SELECT * FROM review_questions WHERE id = ?",
                (review_id,),
            ).fetchone()
            if row is None:
                return None

            self.conn.execute(
                """
                UPDATE review_questions
                SET status = ?, user_answer = ?, resolved_at = ?
                WHERE id = ?
                """,
                (new_status, user_answer, now, review_id),
            )

            # Write profile.json inside the transaction so DB rolls back if file write fails.
            if not dismiss and profile_path is not None and profile_path.exists() and user_answer.strip():
                profile = json.loads(profile_path.read_text(encoding="utf-8"))
                overrides = profile.setdefault("faq_overrides", {})
                overrides[row["question_norm"]] = user_answer.strip()
                tmp = profile_path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(profile, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                tmp.replace(profile_path)

            return dict(row)

    # ------------------------------------------------------------------
    # Dashboard / Reporting Queries
    # ------------------------------------------------------------------

    def get_scraper_overview(self, limit: int = 100) -> dict[str, Any]:
        counts = {
            r["application_type"]: r["cnt"]
            for r in self.conn.execute(
                "SELECT application_type, COUNT(*) AS cnt FROM jobs GROUP BY application_type"
            ).fetchall()
        }
        status_counts = {
            r["apply_status"]: r["cnt"]
            for r in self.conn.execute(
                "SELECT apply_status, COUNT(*) AS cnt FROM jobs GROUP BY apply_status"
            ).fetchall()
        }
        jobs = [
            dict(r)
            for r in self.conn.execute(
                """
                SELECT id, title, company, url, application_type, apply_status,
                       apply_attempts, fit_score, scraped_at, last_error,
                       SUBSTR(job_description, 1, 240) AS jd_preview
                FROM jobs
                ORDER BY scraped_at DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        ]
        naukri_heap_count = self.conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE application_type = 'NAUKRI_EASY_APPLY' AND apply_status IN ('PENDING', 'DRY_RUN_READY')"
        ).fetchone()[0]
        external_heap_count = self.conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE application_type = 'COMPANY_SITE' AND apply_status = 'SKIPPED_COMPANY_SITE'"
        ).fetchone()[0]
        return {
            "total": sum(counts.values()),
            "by_type": counts,
            "by_apply_status": status_counts,
            "applied_today": self.count_applied_today(),
            "naukri_heap_count": int(naukri_heap_count),
            "external_heap_count": int(external_heap_count),
            "jobs": jobs,
        }

    def get_applier_overview(self, limit: int = 100) -> dict[str, Any]:
        counts = {
            r["status"]: r["cnt"]
            for r in self.conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM applications GROUP BY status"
            ).fetchall()
        }
        applications = [
            dict(r)
            for r in self.conn.execute(
                """
                SELECT a.id, a.job_id, a.job_url, a.job_title, a.company, a.status,
                       a.failure_category, a.error_message, a.screenshot_path, a.dom_dump_path, a.updated_at,
                       COALESCE(j.apply_status, '') AS current_job_status
                FROM applications a
                LEFT JOIN jobs j ON j.id = a.job_id
                ORDER BY a.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        ]
        pending_reviews = self.list_review_questions("PENDING")
        recent_qa = [
            dict(r)
            for r in self.conn.execute(
                """
                SELECT q.id, q.application_id, a.job_title, q.question_text, q.source,
                       q.answer_text, q.confidence, q.needs_human, q.flagged_for_review, q.reason, q.created_at
                FROM qa_logs q
                LEFT JOIN applications a ON a.id = q.application_id
                ORDER BY q.id DESC
                LIMIT 50
                """
            ).fetchall()
        ]
        return {
            "counts": counts,
            "applications": applications,
            "pending_reviews": pending_reviews,
            "recent_qa": recent_qa,
        }
