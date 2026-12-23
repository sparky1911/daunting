"""Playwright Naukri job scraper (search pages + Recommended Jobs tabs)."""

from __future__ import annotations

import json
import random
import re
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from bot.config import Settings, browser_session_lock, setup_logger
from bot.job_filter import filter_pending_jobs
from bot.storage import BotStore


BLOCKED_SCRAPER_RESOURCE_TYPES = frozenset({"image", "media", "font"})

NETWORK_ERROR_MARKERS = (
    "ERR_INTERNET_DISCONNECTED",
    "ERR_NAME_NOT_RESOLVED",
    "ERR_NETWORK_CHANGED",
    "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_TIMED_OUT",
    "ERR_ADDRESS_UNREACHABLE",
)


def clean_company_name(raw: str) -> str:
    """Strip multi-line Naukri card metadata (e.g. 'Company rating\\n3.3\\n8 Reviews')."""
    for line in (raw or "").splitlines():
        cleaned = " ".join(line.split()).strip()
        if cleaned:
            return cleaned
    return ""


def is_network_error(exc: Exception) -> bool:
    """Return True when a Playwright/navigation exception indicates an offline or DNS failure."""
    msg = str(exc).upper()
    return any(marker in msg for marker in NETWORK_ERROR_MARKERS)


def _goto_with_retry(
    page: Any,
    url: str,
    timeout_ms: int,
    log: Any,
    network_wait_seconds: int = 15,
) -> None:
    """Navigate with single retry for offline glitches and 'commit' fallback for slow DOM loads."""
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        return
    except Exception as exc:
        if is_network_error(exc):
            log.warning("Network error on %s; waiting %ds and retrying once: %s", url, network_wait_seconds, exc)
            time.sleep(network_wait_seconds)
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            return
        if "timeout" in str(exc).lower():
            log.warning("Navigation timed out on %s; retrying once with wait_until='commit'", url)
            time.sleep(3)
            page.goto(url, wait_until="commit", timeout=timeout_ms)
            return
        raise


EXTRACT_RECOMMENDED_CARDS_JS = """
() => {
  const results = [];
  const seen = new Set();
  const ageRe = /^(just\\s*now|today|yesterday|few\\s+(?:hours?|hrs?|mins?|minutes?)\\s+ago|\\d+\\+?\\s*(?:mins?|minutes?|hrs?|hours?|days?|weeks?|months?)\\s+ago)$/i;
  const links = Array.from(document.querySelectorAll("a[href*='job-listings-']"));
  for (const link of links) {
    const url = link.href || "";
    if (!url || seen.has(url)) continue;
    const title = (link.innerText || "").trim();
    if (!title) continue;
    seen.add(url);
    const card = link.closest("article") || link.closest("li") || link.closest("div.srp-jobtuple-wrapper, div.cust-job-tuple");
    let company = "";
    let postedAge = "";
    if (card) {
      const compEl = card.querySelector("a.comp-name, [class*='comp-name'], a[href*='overview'], span[class*='company']");
      const rawComp = compEl ? (compEl.innerText || "").trim() : "";
      company = (rawComp.split(/\\r?\\n/).find(s => s.trim()) || "").trim();
      for (const el of card.querySelectorAll(".jobTupleFooter span, .jobTupleFooter div, span, div, time")) {
        if (el.children.length > 0) continue;
        const txt = (el.innerText || "").trim();
        if (ageRe.test(txt)) { postedAge = txt; break; }
      }
    }
    results.push({ title, company, url, posted_age: postedAge });
  }
  return results;
}
"""


def normalize_job_identity(title: str, company: str) -> tuple[str, str] | None:
    """Return normalized (title, company) key for cross-listing deduplication."""
    nt = re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()
    nc = re.sub(r"[^a-z0-9]+", " ", clean_company_name(company).lower()).strip()
    if not nt or not nc:
        return None
    return (nt, nc)


def parse_posted_age_days(age_text: str) -> int | None:
    """Parse Naukri card age text ('Today', '1 Day Ago', '30+ Days Ago') into integer days."""
    clean = " ".join((age_text or "").strip().lower().split())
    if not clean:
        return None
    if any(tok in clean for tok in ("just now", "today", "few hour", "few min")):
        return 0
    if "yesterday" in clean:
        return 1
    if re.search(r"\b\d+\s*(?:min|mins|minute|minutes|hr|hrs|hour|hours)\s*ago\b", clean):
        return 0
    m = re.search(r"\b(\d+)\s*(\+)?\s*days?\s*ago\b", clean)
    if m:
        return int(m.group(1)) + (1 if m.group(2) else 0)
    m = re.search(r"\b(\d+)\s*(\+)?\s*weeks?\s*ago\b", clean)
    if m:
        return int(m.group(1)) * 7 + (1 if m.group(2) else 0)
    m = re.search(r"\b(\d+)\s*(\+)?\s*months?\s*ago\b", clean)
    if m:
        return int(m.group(1)) * 30 + (1 if m.group(2) else 0)
    return None


def filter_listings_by_max_age(items: list[dict[str, str]], max_age_days: int) -> tuple[list[dict[str, str]], int]:
    """Filter out listings whose parsed age exceeds max_age_days (<= 0 disables filter)."""
    if max_age_days <= 0:
        return items, 0
    kept: list[dict[str, str]] = []
    skipped = 0
    for item in items:
        age = parse_posted_age_days(item.get("posted_age", ""))
        if age is not None and age > max_age_days:
            skipped += 1
            continue
        kept.append(item)
    return kept, skipped


def get_page_url(search_url: str, page_number: int) -> str:
    """Build paginated Naukri search URL (page 2+ appends -N to URL path)."""
    parts = urlsplit(search_url)
    path = re.sub(r"-\d+$", "", parts.path)
    if page_number > 1:
        path = f"{path}-{page_number}"
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def merge_unique_listings(*batches: list[dict[str, str]]) -> list[dict[str, str]]:
    """Deduplicate collected job listings by URL and normalized (title, company), preserving order."""
    merged: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    seen_identities: set[tuple[str, str]] = set()
    for batch in batches:
        for item in batch:
            url = (item.get("url") or "").strip()
            if not url or url in seen_urls:
                continue
            ident = normalize_job_identity(item.get("title", ""), item.get("company", ""))
            if ident is not None and ident in seen_identities:
                continue
            seen_urls.add(url)
            if ident is not None:
                seen_identities.add(ident)
            merged.append(item)
    return merged


def _detect_application_type(page: Any, title: str = "") -> str:
    """Classify job listing: NAUKRI_EASY_APPLY, COMPANY_SITE, WALK_IN, ALREADY_APPLIED, EXPIRED_OR_CLOSED, or UNKNOWN."""
    for _ in range(16):
        try:
            naukri_btn = page.locator("#apply-button").first
            if naukri_btn.count() > 0 and naukri_btn.is_visible():
                return "NAUKRI_EASY_APPLY"
            company_btn = page.locator("#company-site-button").first
            if company_btn.count() > 0 and company_btn.is_visible():
                return "COMPANY_SITE"
        except Exception:
            pass
        page.wait_for_timeout(500)

    try:
        if page.get_by_role("button", name="Apply on company site").first.is_visible():
            return "COMPANY_SITE"
        if page.get_by_role("button", name="Apply", exact=True).first.is_visible():
            return "NAUKRI_EASY_APPLY"
    except Exception:
        pass

    try:
        applied_badge = page.locator("span, div, button").filter(
            has_text=re.compile(r"^\s*Applied(\s+on\b.*)?$", re.I)
        ).first
        if applied_badge.count() > 0 and applied_badge.is_visible():
            return "ALREADY_APPLIED"
    except Exception:
        pass

    body_lower = ""
    try:
        body_lower = (page.inner_text("body") or "").lower()
    except Exception:
        pass

    if any(
        phrase in body_lower
        for phrase in (
            "no longer accepting applications",
            "this job has expired",
            "job has expired",
            "job is closed",
            "job you are looking for is not available",
        )
    ):
        return "EXPIRED_OR_CLOSED"

    if re.search(r"\bwalk[\s-]*in\b", title or "", re.I) or "walk-in" in (getattr(page, "url", "") or "").lower():
        return "WALK_IN"
    if "walk-in details" in body_lower or "walk in interview" in body_lower or "venue" in body_lower and "walk-in" in body_lower:
        return "WALK_IN"

    return "UNKNOWN"


def _extract_jd_text(page: Any) -> str:
    """Extract clean Job Description via JSON-LD first, then CSS fallbacks."""
    try:
        scripts = page.locator("script[type='application/ld+json']").all_inner_texts()
        for raw in scripts:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            candidates = data if isinstance(data, list) else [data]
            for item in candidates:
                if not isinstance(item, dict):
                    continue
                item_type = item.get("@type", "")
                is_job = "JobPosting" in item_type if isinstance(item_type, list) else item_type == "JobPosting"
                if not is_job:
                    continue
                desc = item.get("description", "")
                clean = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", desc)).strip()
                if len(clean) > 50:
                    return clean
    except Exception:
        pass

    for sel in ("div[class*='dang-inner-html']", "div[class*='job-desc']", "div[class*='styles_JDC']"):
        try:
            loc = page.locator(sel).first
            if loc.count() > 0:
                text = loc.inner_text().strip()
                if len(text) > 50:
                    return text
        except Exception:
            continue
    return "JD_NOT_FOUND"


def _collect_search_listings(
    page: Any, search_url: str, max_pages: int, timeout_ms: int, log: Any
) -> list[dict[str, str]]:
    listings: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    for page_num in range(1, max_pages + 1):
        url = get_page_url(search_url, page_num)
        log.info("Scraper opening search page %d: %s", page_num, url)
        _goto_with_retry(page, url, timeout_ms=timeout_ms, log=log)

        try:
            page.locator("div.srp-jobtuple-wrapper").first.wait_for(state="attached", timeout=20000)
        except Exception:
            log.info("No job cards on page %d; stopping pagination.", page_num)
            break

        time.sleep(random.uniform(2.0, 4.0))
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(1500)

        cards = page.locator("div.srp-jobtuple-wrapper").all()
        new_count = 0
        for card in cards:
            try:
                title_el = card.locator("a.title").first
                comp_el = card.locator("a.comp-name").first
                job_url = title_el.get_attribute("href") or ""
                if not job_url or job_url in seen_urls:
                    continue
                seen_urls.add(job_url)
                listings.append(
                    {
                        "title": title_el.inner_text().strip(),
                        "company": clean_company_name(comp_el.inner_text()) if comp_el.count() else "",
                        "url": job_url,
                    }
                )
                new_count += 1
            except Exception:
                continue

        log.info("Collected %d new job URLs on search page %d", new_count, page_num)
        if new_count == 0:
            break
        time.sleep(random.uniform(2.0, 4.0))

    return listings


def _click_recommended_tab(page: Any, tab_label: str) -> bool:
    """Click a Recommended Jobs tab such as 'Handpicked for you' or 'You might like'."""
    pattern = re.compile(rf"^{re.escape(tab_label)}\b", re.I)
    for base_loc in (
        page.locator("[role='tablist'] [role='tab']").filter(has_text=pattern),
        page.get_by_role("tab", name=pattern),
        page.get_by_role("button", name=pattern),
    ):
        try:
            for item in base_loc.all()[:5]:
                if item.is_visible():
                    item.click()
                    return True
        except Exception:
            continue
    return False


def _collect_recommended_listings(page: Any, settings: Settings, log: Any) -> list[dict[str, str]]:
    """Collect job URLs across all configured Recommended Jobs tabs."""
    log.info("Scraper opening Recommended Jobs: %s", settings.scrape_recommended_url)
    _goto_with_retry(page, settings.scrape_recommended_url, timeout_ms=settings.navigation_timeout_ms, log=log)
    page.wait_for_timeout(3000)

    if "login" in page.url.lower():
        log.warning("Redirected to login when opening Recommended Jobs; skipping recommended tabs.")
        return []

    collected: list[dict[str, str]] = []
    for tab_name in settings.scrape_recommended_tabs:
        if not _click_recommended_tab(page, tab_name):
            log.warning("Recommended tab not found: %s", tab_name)
            continue

        page.wait_for_timeout(2000)
        try:
            page.locator("a[href*='job-listings-']").first.wait_for(state="attached", timeout=10000)
        except Exception:
            log.info("No job cards rendered under recommended tab: %s", tab_name)
            continue

        # Scroll incrementally until all lazy-loaded cards on the tab appear (up to cap).
        tab_items: list[dict[str, str]] = []
        stagnant_scrolls = 0
        for _ in range(12):
            prev_len = len(tab_items)
            tab_items = page.evaluate(EXTRACT_RECOMMENDED_CARDS_JS)
            if len(tab_items) >= settings.scrape_recommended_max_per_tab:
                break
            if len(tab_items) == prev_len and prev_len > 0:
                stagnant_scrolls += 1
                if stagnant_scrolls >= 2:
                    break
            else:
                stagnant_scrolls = 0
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(1200)

        trimmed = tab_items[: settings.scrape_recommended_max_per_tab]
        fresh_items, skipped_old = filter_listings_by_max_age(trimmed, settings.recommended_max_age_days)
        log.info(
            "Collected %d fresh job URLs from recommended tab '%s' (skipped %d older than %dd)",
            len(fresh_items),
            tab_name,
            skipped_old,
            settings.recommended_max_age_days,
        )
        collected.extend(fresh_items)
        time.sleep(random.uniform(1.5, 3.0))

    return collected


def _install_asset_blocker(ctx: Any) -> None:
    """Abort heavy non-layout assets during scraping while keeping stylesheets and scripts intact."""
    def _handle_route(route: Any) -> None:
        if getattr(route.request, "resource_type", "") in BLOCKED_SCRAPER_RESOURCE_TYPES:
            route.abort()
        else:
            route.continue_()

    ctx.route("**/*", _handle_route)


def run_scraper(
    settings: Settings,
    include_search: bool = True,
    include_recommended: bool | None = None,
) -> dict[str, int]:
    """Scrape Naukri search + recommended tabs, classify application type, and store in SQLite."""
    log = setup_logger(settings, "naukri-scraper")
    if not settings.auth_dir.exists():
        raise RuntimeError("Browser profile missing. Run `python main.py auth` first.")

    use_recommended = settings.scrape_recommended_enabled if include_recommended is None else include_recommended

    from playwright.sync_api import sync_playwright

    stats = {
        "flushed_old": 0,
        "discovered": 0,
        "skipped_existing": 0,
        "skipped_duplicate": 0,
        "NAUKRI_EASY_APPLY": 0,
        "COMPANY_SITE": 0,
        "WALK_IN": 0,
        "ALREADY_APPLIED": 0,
        "EXPIRED_OR_CLOSED": 0,
        "UNKNOWN": 0,
        "NETWORK_SKIPPED": 0,
    }
    with BotStore(settings.db_path) as store:
        if settings.job_retention_days > 0:
            flushed = store.flush_old_jobs(settings.job_retention_days)
            stats["flushed_old"] = flushed
            if flushed > 0:
                log.info("Flushed %d jobs older than %d day(s) from database.", flushed, settings.job_retention_days)
        seen_identities: set[tuple[str, str]] = {
            ident
            for t, c in store.list_scraped_title_companies()
            if (ident := normalize_job_identity(t, c)) is not None
        }
        with browser_session_lock(settings):
            with sync_playwright() as p:
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=str(settings.auth_dir),
                    headless=settings.headless,
                    viewport={"width": 1440, "height": 1000},
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
                _install_asset_blocker(ctx)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.set_default_timeout(settings.action_timeout_ms)
                page.set_default_navigation_timeout(settings.navigation_timeout_ms)

                try:
                    search_items: list[dict[str, str]] = []
                    rec_items: list[dict[str, str]] = []
                    source_errors: list[Exception] = []

                    if include_search:
                        try:
                            search_items = _collect_search_listings(
                                page,
                                settings.scrape_search_url,
                                settings.scrape_max_pages,
                                settings.navigation_timeout_ms,
                                log,
                            )
                        except Exception as exc:
                            source_errors.append(exc)
                            log.warning("Search listings collection failed (continuing): %s", exc)

                    if use_recommended:
                        try:
                            rec_items = _collect_recommended_listings(page, settings, log)
                        except Exception as exc:
                            source_errors.append(exc)
                            log.warning("Recommended Jobs collection failed (continuing): %s", exc)

                    listings = merge_unique_listings(rec_items, search_items)
                    if not listings and source_errors:
                        raise source_errors[0]
                    stats["discovered"] = len(listings)
                    consecutive_network_errors = 0

                    for idx, item in enumerate(listings, start=1):
                        url = item["url"]
                        if store.is_job_scraped(url):
                            stats["skipped_existing"] += 1
                            continue

                        company = clean_company_name(item["company"])
                        ident = normalize_job_identity(item["title"], company)
                        if ident is not None and ident in seen_identities:
                            stats["skipped_duplicate"] += 1
                            continue
                        log.info("[%d/%d] Inspecting %s @ %s", idx, len(listings), item["title"], company)
                        try:
                            _goto_with_retry(page, url, timeout_ms=settings.navigation_timeout_ms, log=log)

                            consecutive_network_errors = 0
                            page.wait_for_timeout(1800)
                            app_type = _detect_application_type(page, title=item["title"])
                            jd_text = _extract_jd_text(page)
                            store.upsert_scraped_job(
                                title=item["title"],
                                company=company,
                                url=url,
                                application_type=app_type,
                                job_description=jd_text,
                            )
                            if ident is not None and app_type != "UNKNOWN":
                                seen_identities.add(ident)
                            stats[app_type] = stats.get(app_type, 0) + 1
                        except Exception as exc:
                            if is_network_error(exc):
                                consecutive_network_errors += 1
                                stats["NETWORK_SKIPPED"] += 1
                                log.warning(
                                    "Network error scraping %s (skipping without saving UNKNOWN; consecutive=%d): %s",
                                    url,
                                    consecutive_network_errors,
                                    exc,
                                )
                                if consecutive_network_errors >= 5:
                                    log.error(
                                        "Aborting inspection loop after %d consecutive network failures; remaining URLs preserved for next run.",
                                        consecutive_network_errors,
                                    )
                                    break
                            else:
                                consecutive_network_errors = 0
                                log.warning("Failed scraping %s: %s", url, exc)
                                store.upsert_scraped_job(
                                    title=item["title"],
                                    company=company,
                                    url=url,
                                    application_type="UNKNOWN",
                                    job_description="JD_NOT_FOUND",
                                )
                                stats["UNKNOWN"] += 1
                        time.sleep(random.uniform(2.0, 4.0))
                finally:
                    ctx.close()

    log.info("Scrape finished: %s", stats)
    filter_stats = filter_pending_jobs(settings)
    stats.update({f"filter_{k}": v for k, v in filter_stats.items()})
    return stats
