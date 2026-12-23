"""Two-stage job relevance filter: deterministic title guard + batched LLM fit screener."""

from __future__ import annotations

import json
import re
from typing import Any

from bot.config import Settings, setup_logger
from bot.llm_client import CloudTransport, LLMClient, OllamaTransport
from bot.solver import load_profile
from bot.storage import BotStore


LENIENT_TITLE_REJECT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(qa|sdet|tester|testing|test engineer|automation test\w*|quality engineer|quality analyst)\b", re.I), "QA/Testing role"),
    (re.compile(r"\b(sap\s+abap|sap\s+hana|sap\s+cds|sap\s+basis|sap\s+fi|abap)\b", re.I), "SAP stack"),
    (re.compile(r"\b(php|laravel|wordpress|drupal|magento)\b", re.I), "PHP/CMS stack"),
    (re.compile(r"\b(dba|database administrator|database administration|system administrator|sysadmin)\b", re.I), "DBA/SysAdmin role"),
    (re.compile(r"\b(fresher|intern|internship|trainee)\b", re.I), "Fresher/Intern level"),
    (re.compile(r"\b(physician|technical instructor|content writer|hr|recruiter|sales)\b", re.I), "Non-software engineering role"),
)

TITLE_REJECT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    *LENIENT_TITLE_REJECT_PATTERNS,
    (re.compile(r"(\.net|asp\.net|\bc#\b|dotnet)", re.I), ".NET/C# stack"),
    (re.compile(r"\b(rust|scala|ruby|rails|cobol|mainframe|as400|pega|salesforce|servicenow|workday|peoplesoft)\b", re.I), "Non-target niche/ERP stack"),
)

FOCUSED_EXTRA_TITLE_REJECT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(ios|swift|objective-c|android|kotlin|xamarin|ionic)\b", re.I), "Mobile-only iOS/Android stack"),
    (re.compile(r"\b(angular|sharepoint|powerapps|power\s*bi|tableau|informatica|etl\s+developer)\b", re.I), "Non-core frontend/BI/ETL stack"),
    (re.compile(r"\b(principal|director|vp\s+engineering|head\s+of\s+engineering|enterprise\s+architect)\b", re.I), "Senior leadership level"),
)

TITLE_PATTERNS_BY_STRICTNESS: dict[int, tuple[tuple[re.Pattern[str], str], ...]] = {
    1: LENIENT_TITLE_REJECT_PATTERNS,
    2: TITLE_REJECT_PATTERNS,
    3: (*TITLE_REJECT_PATTERNS, *FOCUSED_EXTRA_TITLE_REJECT_PATTERNS),
    4: (*TITLE_REJECT_PATTERNS, *FOCUSED_EXTRA_TITLE_REJECT_PATTERNS),
}

BATCH_FIT_SCHEMA = {
    "type": "object",
    "properties": {
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "keep": {"type": "boolean"},
                    "score": {"type": "integer"},
                    "reason": {"type": "string"},
                },
                "required": ["id", "keep", "reason"],
            },
        }
    },
    "required": ["decisions"],
}

FIT_SYSTEM_PROMPT = """You screen scraped job listings for a software engineer candidate before auto-applying.
Return keep=false ONLY when a job is clearly irrelevant to the candidate's profile, such as:
- QA / Testing / SDET / Support / DBA / SysAdmin / Non-tech roles
- Core stack requires technologies completely absent from the profile (e.g. Rust, Scala, PHP/Laravel, .NET/C#, SAP, Salesforce, ServiceNow, iOS/Swift-only, Android/Kotlin-only, pure PySpark/Databricks, or strictly senior Java-only 5+ yrs)
- Seniority mismatch: ONLY reject if minimum required experience is >= 5 years (e.g. 5-10 yrs, 6+ yrs), OR role is Principal/Director/Staff/Architect, OR Fresher/Intern. Do NOT reject experience ranges whose minimum is <= 4 years (such as 2-6, 3-7, 3-8, or 4-7 years), because 3.1 years qualifies.

Return keep=true when the role aligns with Backend, Full-Stack, Software Engineer, Platform, DevOps/SRE, or Applied AI/ML/RAG using Go, Python, FastAPI, JS/TS, React, AWS, Docker, Kubernetes, MySQL, Redis, Kafka, or transferable backend engineering skills.
Keep reasons concise (under 15 words)."""

FIT_PROMPTS_BY_STRICTNESS: dict[int, str] = {
    1: """You screen scraped job listings for a software engineer candidate (LENIENT mode — cast a wide net).
Return keep=false ONLY for completely irrelevant roles:
- QA / Testing / SDET / Technical Support / DBA / Non-tech / Fresher / Intern
- Closed/ERP platforms with zero transferable software engineering (SAP ABAP, Salesforce admin, ServiceNow admin, PHP/WordPress, Mainframe/COBOL)
- Senior leadership / 7+ minimum years required.

Return keep=true for general Software Engineer, Backend, Full-Stack, Platform, DevOps/Cloud, Data Engineering, or AI/ML roles even if some stack items differ.
Keep reasons concise (under 15 words).""",
    2: FIT_SYSTEM_PROMPT,
    3: """You screen scraped job listings for a software engineer candidate (FOCUSED mode).
Return keep=false when a role does NOT directly fit the candidate's core stacks or seniority:
- QA / Testing / SDET / Support / DBA / SysAdmin / Non-tech / Fresher / Intern
- Roles primarily centered on Java/Spring-only, C#/.NET, PHP, Ruby, Rust, Scala, SAP, Salesforce, mobile-only (iOS/Android), or pure BI/ETL tools without Go/Python/Cloud/AI overlap
- Seniority mismatch: reject if minimum required experience is >= 5 years OR role is Lead/Staff/Principal/Architect.

Return keep=true ONLY when the role clearly aligns with Go/Golang, Python/FastAPI, TypeScript/React full-stack, AWS/Docker/Kubernetes platform engineering, or Applied AI/ML/RAG (~2-5 yrs).
Keep reasons concise (under 15 words).""",
    4: """You screen scraped job listings for a software engineer candidate (LASER STRICT mode — highest precision only).
Return keep=false UNLESS the job is a strong direct match for the candidate's primary strengths:
- Must explicitly feature Go/Golang backend microservices OR Python/FastAPI systems OR AWS/Docker/Kubernetes platform engineering OR Applied AI/LLM/RAG engineering matching the candidate's 3.1 years of experience.
- Reject generic Java/Fullstack/.NET/Node-only/Frontend-only/DevOps-admin roles without primary Go, Python, or Applied AI overlap.
- Reject if minimum experience > 4 years or role is Lead/Staff/Principal/Architect or Fresher/Intern.

Return keep=true ONLY for high-conviction Go, Python backend, or Applied AI/ML/Cloud roles where the candidate fits >= 75% of core requirements.
Keep reasons concise (under 15 words).""",
}

STRICTNESS_LABELS = {
    1: ("Lenient", "Drops QA/SAP/PHP/DBA/Fresher only; keeps most transferable software roles."),
    2: ("Balanced", "Default two-stage filter (current behavior): keeps Go/Python/Full-Stack/DevOps/AI <=4 min yrs."),
    3: ("Focused", "Drops generic Java/Mobile/BI roles; keeps core Go, Python, Cloud/K8s, Applied AI."),
    4: ("Laser Strict", "High-conviction Go/Golang, Python backend, or Applied AI/Cloud matches only."),
}


def normalize_strictness(strictness: int | None) -> int:
    try:
        val = int(strictness or 2)
    except (TypeError, ValueError):
        return 2
    return max(1, min(4, val))


def check_title_rejection(title: str, strictness: int = 2) -> str | None:
    """Return a rejection reason if the job title is clearly out of scope for the strictness level."""
    clean = " ".join((title or "").split())
    if not clean:
        return None
    level = normalize_strictness(strictness)
    patterns = TITLE_PATTERNS_BY_STRICTNESS[level]
    for pattern, label in patterns:
        if pattern.search(clean):
            return f"Title excluded ({label}): {clean}"
    if level >= 3 and re.search(r"\bjava\b", clean, re.I) and not re.search(r"\b(go|golang|python|ai|ml|genai|cloud)\b", clean, re.I):
        return f"Title excluded (Java-focused role): {clean}"
    return None


def _compact_profile_summary(profile: dict[str, Any]) -> dict[str, Any]:
    return {
        "total_experience_years": profile.get("total_experience_years"),
        "skills_years": profile.get("skills_years", {}),
        "education": profile.get("education", ""),
        "resume_highlights": profile.get("resume_highlights", [])[:5],
        "github_projects": profile.get("github_projects", [])[:4],
    }


def _score_job_fit(job: dict[str, Any], raw_score: Any, keep: bool) -> int:
    """Compute bounded 0-100 fit score using LLM score (or keyword fallback) plus core-skill tiebreaker."""
    text = f"{job.get('title', '')} {job.get('job_description', '')[:500]}".lower()
    tie = 0
    if re.search(r"\b(go|golang)\b", text):
        tie += 6
    if re.search(r"\b(python|fastapi)\b", text):
        tie += 4
    if re.search(r"\b(aws|kubernetes|docker|kafka|redis|rag|llm|genai|ai)\b", text):
        tie += 3

    if raw_score is not None:
        try:
            base = max(0, min(100, int(raw_score)))
            return min(100, base + (min(6, tie) if keep else 0))
        except (TypeError, ValueError):
            pass

    if not keep:
        return 20
    return min(95, 58 + tie * 2)


def _evaluate_batch_llm(
    batch: list[dict[str, Any]],
    profile_summary: dict[str, Any],
    llm: LLMClient,
    log: Any,
    strictness: int = 2,
) -> dict[int, tuple[bool, str, int]]:
    """Evaluate and score (0-100) a batch of jobs in one LLM call. Defaults missing IDs to keep=True."""
    items = [
        {
            "id": j["id"],
            "title": j.get("title", ""),
            "company": j.get("company", ""),
            "jd_snippet": (j.get("job_description") or "")[:450],
        }
        for j in batch
    ]
    prompt = FIT_PROMPTS_BY_STRICTNESS[normalize_strictness(strictness)]
    score_rule = (
        "Also assign integer `score` (0-100) ranking how well the role fits Go, Python/FastAPI, "
        "AWS/Docker/Kubernetes, Applied AI/RAG, and ~3.1 yrs experience (90-100 ideal, 70-89 strong, 50-69 partial, <50 poor)."
    )
    sys_msg = f"{prompt}\n{score_rule}\n\nCANDIDATE_PROFILE:\n{json.dumps(profile_summary, ensure_ascii=False)}"
    user_msg = f"JOBS_TO_SCREEN:\n{json.dumps(items, ensure_ascii=False)}"

    by_id = {j["id"]: j for j in batch}
    try:
        resp = llm.complete_json(sys_msg, user_msg, BATCH_FIT_SCHEMA, schema_name="job_filter_batch")
        raw_parsed = resp.parsed
    except Exception as exc:
        log.warning("Batch relevance LLM failed (%s); keeping batch with deterministic fallback scores.", exc)
        return {
            j["id"]: (True, "Filter fallback kept job", _score_job_fit(j, None, True))
            for j in batch
        }

    result: dict[int, tuple[bool, str, int]] = {}
    for entry in raw_parsed.get("decisions", []):
        try:
            jid = int(entry["id"])
            keep = bool(entry["keep"])
            reason = str(entry.get("reason", "")).strip() or ("Relevant fit" if keep else "Not aligned with profile")
            job_obj = by_id.get(jid, {})
            score = _score_job_fit(job_obj, entry.get("score"), keep)
            result[jid] = (keep, reason, score)
        except Exception:
            continue

    for job in batch:
        result.setdefault(job["id"], (True, "Kept (no explicit decision returned)", _score_job_fit(job, None, True)))
    return result


def filter_pending_jobs(
    settings: Settings,
    llm_client: LLMClient | None = None,
    cloud_transport: CloudTransport | None = None,
    ollama_transport: OllamaTransport | None = None,
) -> dict[str, int]:
    """Screen unfiltered PENDING NAUKRI_EASY_APPLY jobs in one clean pass."""
    log = setup_logger(settings, "naukri-filter")
    if not settings.relevance_filter_enabled:
        return {"checked": 0, "kept": 0, "skipped_title": 0, "skipped_llm": 0}

    llm = llm_client or LLMClient(
        cloud_api_url=settings.cloud_api_url,
        cloud_api_key=settings.cloud_api_key,
        cloud_models=settings.cloud_models,
        cloud_timeout_seconds=settings.cloud_timeout_seconds,
        ollama_url=settings.ollama_url,
        ollama_model=settings.ollama_model,
        cloud_transport=cloud_transport,
        ollama_transport=ollama_transport,
    )

    with BotStore(settings.db_path) as store:
        candidates = store.list_unfiltered_jobs(include_external=True)
        if not candidates:
            pruned = store.prune_job_heaps(settings.naukri_heap_size, settings.external_heap_size)
            log.info("No unfiltered jobs to screen (heap prune: %s).", pruned)
            return {"checked": 0, "kept": 0, "skipped_title": 0, "skipped_llm": 0, **pruned}

        decisions: list[tuple[int, bool, str, int]] = []
        llm_queue: list[dict[str, Any]] = []
        skipped_title = 0

        level = normalize_strictness(settings.filter_strictness)
        for job in candidates:
            title_reason = check_title_rejection(job.get("title", ""), strictness=level)
            if title_reason:
                decisions.append((job["id"], False, title_reason, 0))
                skipped_title += 1
            else:
                llm_queue.append(job)

        profile = load_profile(settings.profile_path)
        profile_summary = _compact_profile_summary(profile)
        batch_size = max(1, settings.relevance_batch_size)
        kept = 0
        skipped_llm = 0

        for start in range(0, len(llm_queue), batch_size):
            batch = llm_queue[start : start + batch_size]
            batch_map = _evaluate_batch_llm(batch, profile_summary, llm, log, strictness=level)
            for job in batch:
                keep, reason, score = batch_map[job["id"]]
                decisions.append((job["id"], keep, reason, score))
                if keep:
                    kept += 1
                else:
                    skipped_llm += 1
                    log.info("Filtered out [%s @ %s] (score=%d): %s", job.get("title"), job.get("company"), score, reason)

        store.apply_relevance_decisions(decisions)
        pruned = store.prune_job_heaps(settings.naukri_heap_size, settings.external_heap_size)
        summary = {
            "checked": len(candidates),
            "kept": kept,
            "skipped_title": skipped_title,
            "skipped_llm": skipped_llm,
            **pruned,
        }
        log.info("Relevance filter finished: %s", summary)
        return summary
