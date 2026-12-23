# Final Naukri Bot

> [!NOTE]
> **Why I built this**
>
> This is probably the only part of this repo that isn't AI slop.
>
> I never really wanted to work for a company or grind for a paycheck. I just wanted to wake up, get a tennis session in, come back, and play video games. Problem is, tennis is expensive, and RAM prices right now won't let me build a gaming rig. So yeah — time to bounce back into the workforce.
>
> And that means dealing with the grueling, soul-crushing pain of applying to jobs, knowing 99% of them get auto-rejected by AI or ATS anyway. Putting myself through that torture manually on Naukri made zero sense, so I automated it. Ironically, I also found out Naukri caps you at 50 applications a day.
>
> So here's what this repo actually does: it logs you in, scrapes jobs posted in the last 24 hours that fit your profile, and runs them through an LLM to score and shortlist the **top 50** jobs that apply directly on Naukri (plus up to **250** external company-site listings). Then a worker goes through those 50 Naukri jobs and applies.
>
> Nothing on Naukri is a true "one-click apply" anymore — half of them pop open a side drawer with non-generic screening questions. For those, it uses deterministic rules first and then a Gemini API key (got mine free with Reliance Jio, plenty of quota for daily runs), with a local Ollama fallback so you can pick whatever model fits your machine. A 4B model (`qwen3.5:4b`) ran smoothly on my laptop, so that's the default.
>
> Technical docs are down below — feel free to run it locally. One heads-up: I'd advise against running this on a random US/EU EC2 box. A VPS *inside India* might work fine, but if your login IP jumps outside India, Naukri will likely block the login and restrict your account. Also, this isn't faking HTTP requests; it runs a real persistent Playwright Chromium session inside Docker (with noVNC when OTP/CAPTCHA pops up).
>
> PRs, suggestions, and fixes are more than welcome — we're all in this struggle together.

---

Unified, modular Dockerized Naukri automation running in a single container (`network_mode: host`) with one persistent Playwright Chromium profile (`auth/browser-profile` serialized by `data/browser.lock`), SQLite WAL storage (`data/naukri.db`), and a localhost-only 5-tab FastAPI dashboard (`http://127.0.0.1:8000`).

## Features & Architecture
- **1. Profile Updater (`09:00 AM` primary, `09:00 PM` fallback, `Asia/Kolkata`):** Exponential backoff (up to 5 retries), resume upload (`#attachCV`), missed-day reconciliation (`logs/runs.jsonl`), and verification detection.
- **2. Job Scraper (`09:00 AM`):** Scrapes paginated search URLs and Recommended Jobs tabs (`Handpicked for you`, `Applies`, `Profile`, `Preferences`, `You might like`) with `<= 1d` freshness filtering, `(title, company)` deduplication, heavy-asset route blocking (`image`/`media`/`font`), JSON-LD / DOM JD extraction, and offline network circuit breakers.
- **3. Two-Stage Relevance Filter & Dual Bounded Heaps:** Deterministic 4-level strictness title guard (`FILTER_STRICTNESS=1..4`, adjustable live via Dashboard dial) + batched LLM fit scoring (`0–100`) ranking top **`50`** Easy Apply jobs and top **`250`** External Site jobs, auto-flushing jobs older than `3` days.
- **4. Three-Band Questionnaire Applier (`12:00 AM`):** Deterministic rules (`faq_overrides`, CTC/notice/experience/constraints) -> local Ollama RAG (`nomic-embed-text`) -> Gemini/Gemma API cascade with local Ollama (`qwen3.5:4b`) fallback, confidence routing (`>= 0.80` auto-submit, `0.45–0.79` submit + flag review, `< 0.45` or sensitive topic pause as `NEEDS_HUMAN`), and daily quota caps (`DAILY_APPLY_LIMIT=50`).
- **5. Dependencies & Settings UI:** Live dependency checks (`Dependencies` tab) and masked `data/settings.json` (`0600`) runtime overrides (`Settings` tab) for rotating API keys and tuning thresholds without rebuilding Docker.

## Security & Tailscale Access
All services bind strictly to `127.0.0.1` (`uvicorn` on `:8000`, `x11vnc` on `:5900`, `noVNC` on `:6080`) with `network_mode: host`. For remote access on a VPS/home server, close all public inbound firewall ports and expose `:8000` / `:6080` privately inside your tailnet via `tailscale serve` (never `tailscale funnel`).

## Quickstart
```bash
cp .env.example .env
cp data/profile.example.json data/profile.json
# Add your resume PDF at data/resume.pdf and update .env (GEMINI_API_KEY, RESUME_PATH)

DOCKER_BUILDKIT=0 COMPOSE_DOCKER_CLI_BUILD=0 docker compose up -d --build
docker compose exec naukri-bot python3 /app/main.py auth
```
Open locally:
- **Dashboard:** `http://127.0.0.1:8000`
- **noVNC (manual login / OTP / CAPTCHA):** `http://127.0.0.1:6080/vnc.html`

## Tests
```bash
python3 -B tests/test_pipeline.py -v
```

## Dashboard Screenshots

### 1. Profile Updater & 30-Day Calendar
![Profile Updater](docs/screenshots/01_updater.png)

### 2. Job Scraper & 4-Stage Filtering Strictness Dial
![Job Scraper](docs/screenshots/02_scraper.png)

### 3. Applier, Uncertain Question Review & Q&A Audit Log
![Applier & Review](docs/screenshots/03_applier.png)

### 4. Runtime & Authentication Dependencies
![Dependencies](docs/screenshots/04_dependencies.png)

### 5. Runtime Settings & Masked Secret Management
![Settings](docs/screenshots/05_settings.png)
